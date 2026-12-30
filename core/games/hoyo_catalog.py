"""国服角色图鉴和养成计算器双重核对。目录 ID 和游戏角色 ID 是两套编号。"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import defaultdict
from urllib.parse import urlsplit

from ..aliases import normalize_key, safe_filename
from ..dict_cache import first_asset_url
from ..models import CatalogEntry, unique_catalog_entries
from .hoyo_api import request_data

_OBC = "https://act-api-takumi-static.mihoyo.com/common/blackboard"
_CALC = "https://api-takumi.mihoyo.com/event"
_CHANNELS = {"genshin": ("ys_obc", 25), "hsr": ("sr_wiki", 18)}
_ELEMENTS = {1: "火", 2: "风", 3: "岩", 4: "草", 5: "雷", 6: "水", 7: "冰"}
_WEAPONS = {1: "单手剑", 10: "法器", 11: "双手剑", 12: "弓", 13: "长柄武器"}
_DAMAGE = {1: "物理", 2: "火", 4: "冰", 8: "雷", 16: "风", 32: "量子", 64: "虚数"}
_PATHS = {1: "毁灭", 2: "巡猎", 3: "智识", 4: "同谐", 5: "虚无", 6: "存护", 7: "丰饶", 8: "记忆", 9: "欢愉"}
_TRAVEL_ELEMENTS = {"风": "anemo", "岩": "geo", "雷": "electro", "草": "dendro",
                    "水": "hydro", "火": "pyro", "冰": "cryo"}
# 观测枢的两份同名条目没有性别字段，按实际头像核对编号和元素，不能按目录顺序猜。
_TRAVELERS = {
    "风": ("505499", "505504"), "岩": ("505501", "505497"), "雷": ("505503", "505496"),
    "草": ("505502", "505498"), "水": ("505500", "505505"), "火": ("4074", "4073"),
    "冰": ("509226", "509225"),
}
# 同名形态的编号经国服计算器和详情核对。不同命途不能根据编号奇偶猜性别。
_TRAILBLAZERS = {
    "毁灭": ("物理", "8001", "8002"), "存护": ("火", "8003", "8004"),
    "同谐": ("虚数", "8005", "8006"), "记忆": ("冰", "8007", "8008"),
    "欢愉": ("雷", "8009", "8010"),
}
_MARCH = {"三月七": ("冰", "存护", "1001"), "仙舟三月七": ("虚数", "巡猎", "1224")}


def clean_name(name: str) -> str:
    return re.sub(r"</?unbreak>", "", str(name or "")).replace("•", "·").strip()


def trailblazer_ids(path: str, element: str) -> tuple[str, ...]:
    """同命途、同属性的开拓者按男、女顺序返回已核实的游戏编号。"""
    forms = _TRAILBLAZERS.get(path)
    return forms[1:] if forms and element == forms[0] else ()


def form_mismatch(game: str, name: str, aid: str, element: str, kind: str, eid: str = "") -> bool:
    """仅拦截证据相悖的形态，旧档缺字段由按需补齐处理。"""
    if not name:
        return False
    if game == "genshin":
        match = re.fullmatch(r"旅行者·(.)（([男女])）", name)
        if match:
            expected, sex = match.groups()
            if expected not in _TRAVEL_ELEMENTS:
                return True
            code = ("10000005-" if sex == "男" else "10000007-") + _TRAVEL_ELEMENTS[expected]
            return bool((aid and aid != code) or (element and element != expected)
                        or (kind and kind != "单手剑") or (eid and eid != _TRAVELERS[expected][sex == "女"]))
        return aid.startswith(("10000005-", "10000007-"))
    if name in _MARCH:
        attr, path, code = _MARCH[name]
        return bool((aid and aid != code) or (element and element != attr) or (kind and kind != path))
    match = re.fullmatch(r"开拓者·(.+)（([男女])）", name)
    if match:
        expected, sex = match.groups()
        if expected not in _TRAILBLAZERS:
            return bool(aid)
        attr, male, female = _TRAILBLAZERS[expected]
        return bool((aid and aid != (male if sex == "男" else female)) or (element and element != attr)
                    or (kind and kind != expected))
    return aid in {"1001", "1224"} or any(aid in ids[1:] for ids in _TRAILBLAZERS.values())


def _identity(game: str, row: dict, element: str, path: str) -> tuple[str, str]:
    """返回含形态的规范名和可提前锁定的游戏角色 ID。"""
    name = clean_name(row.get("title"))
    eid = str(row.get("content_id") or "")
    if game == "genshin" and name.startswith("旅行者·"):
        if name != f"旅行者·{element}" or eid not in _TRAVELERS.get(element, ()):
            return "", ""
        male = eid == _TRAVELERS[element][0]
        suffix = "男" if male else "女"
        return f"{name}（{suffix}）", ("10000005" if male else "10000007") + "-" + _TRAVEL_ELEMENTS[element]
    if game == "hsr" and name.startswith("开拓者·"):
        summary = clean_name(row.get("summary"))
        if name != f"开拓者·{path}" or summary not in (f"角色-{name}（男）", f"角色-{name}（女）"):
            return "", ""
        return summary.removeprefix("角色-"), ""
    return name, ""


def _calc_name(game: str, row: dict) -> tuple[str, str, str, str]:
    if game == "genshin":
        name = clean_name(row.get("name"))
        aid = str(row.get("id") or "")
        element = _ELEMENTS.get(row.get("element_attr_id"), "")
        kind = _WEAPONS.get(row.get("weapon_cat_id"), "")
        if name == "旅行者" and aid in ("10000005", "10000007") and element:
            name = f"旅行者·{element}（{'男' if aid == '10000005' else '女'}）"
            aid += "-" + _TRAVEL_ELEMENTS[element]
        elif name in {"奇偶·男性", "奇偶·女性"}:
            # 千星奇域的通用档案在计算器按七个元素重复出现，不给这个条目指定元素。
            element = ""
        return name, aid, element, kind
    name = clean_name(row.get("item_name"))
    aid = str(row.get("item_id") or "")
    element = _DAMAGE.get(int(row.get("damage_type") or 0), "")
    kind = _PATHS.get(int(row.get("avatar_base_type") or 0), "")
    if name == "开拓者":
        ids = trailblazer_ids(kind, element)
        if aid not in ids:
            return "", "", "", ""
        name = f"开拓者·{kind}（{'男' if aid == ids[0] else '女'}）"
    elif name == "三月七" and aid == "1224" and kind == "巡猎" and element == "虚数":
        name = "仙舟三月七"
    return name, aid, element, kind


def _filter_values(row: dict, channel: int) -> dict[str, str]:
    props = json.loads(row.get("ext") or "{}").get(f"c_{channel}") or {}
    values = json.loads((props.get("filter") or {}).get("text") or "[]")
    return dict(item.split("/", 1) for item in values if isinstance(item, str) and "/" in item)


def _verified(game: str, record: dict, eid: str, stars: int) -> bool:
    if record.get("is_forward") or record.get("is_preview"):
        return False
    if game == "hsr":
        return (record.get("is_forward") is False and stars in (4, 5) and str(record.get("rarity")) == str(stars)
                and record.get("max_level") == 80)
    url = urlsplit(record.get("wiki_url") or "")
    if record.get("name") != "旅行者" and (url.netloc != "baike.mihoyo.com"
                                          or url.path.rstrip("/") != f"/ys/obc/content/{eid}/detail"):
        return False
    if record.get("name") in {"奇偶·男性", "奇偶·女性"}:
        return True
    return (stars in (4, 5) and record.get("avatar_level") == stars and record.get("max_level") == 90
            and bool(record.get("skill_list")) and bool(record.get("talents")))


def parse_catalog(game: str, wiki: dict, calculator: list[dict]) -> list[CatalogEntry]:
    """图鉴决定可见范围，计算器核对同服可养成记录。只存在于图鉴的条目继续等待复核。"""
    _, channel = _CHANNELS[game]
    channels = [node for node in wiki.get("list") or [] if node.get("id") == channel and node.get("name") == "角色"]
    if len(channels) != 1 or not channels[0].get("list") or not calculator:
        raise RuntimeError("国服角色目录或养成计算器返回为空，中止本轮探测")
    index = defaultdict(dict)
    for row in calculator:
        name, aid, element, kind = _calc_name(game, row)
        if name and kind and re.fullmatch(r"\d{1,10}(?:-[a-z]{3,8})?", aid):
            key = (normalize_key(name), element, kind)
            if aid in index[key] and row != index[key][aid] and name not in {"奇偶·男性", "奇偶·女性"}:
                raise ValueError(f"国服计算器中同一角色存在冲突：{name}")
            index[key][aid] = row
    if not index:
        raise RuntimeError("国服养成计算器没有有效角色")
    result = []
    by_avatar = {}
    for row in channels[0]["list"]:
        props = _filter_values(row, channel)
        element = props.get("元素" if game == "genshin" else "属性", "")
        kind = props.get("武器" if game == "genshin" else "命途", "")
        stars = {"五星": 5, "四星": 4}.get(props.get("星级"), 0)
        eid = str(row.get("content_id") or "")
        name, expected = _identity(game, row, element, kind)
        if not name or name != safe_filename(name) or not eid.isdecimal() or len(name) > 64:
            continue
        matches = index.get((normalize_key(name), element, kind), {})
        aid, active = next(iter(matches.items())) if len(matches) == 1 else ("", {})
        if (expected and aid != expected) or (aid and form_mismatch(game, name, aid, element, kind, eid)):
            aid, active = "", {}
        if aid:
            if by_avatar.setdefault(aid, eid) != eid:
                raise ValueError(f"国服图鉴中同一角色编号对应多个条目：{name}")
        opened = bool(row.get("corner_mark") == "None" and active and _verified(game, active, eid, stars))
        icon = first_asset_url(row.get("icon"))
        raw = {"name": name, "title": clean_name(row["title"]), "rarity": stars, "element": element,
               "avatar_id": aid, "region": props.get("地区", ""), "content_id": eid}
        if game == "genshin":
            raw.update(weapon_type=kind, skill_list=active.get("skill_list", []), talents=active.get("talents", []))
        else:
            raw["path"] = kind
        # 时间和预告状态不进入指纹，避免角标消失引发无关角色静默同步。
        digest = json.dumps([raw, icon, row.get("summary")], sort_keys=True, ensure_ascii=False)
        revision = hashlib.sha256(digest.encode()).hexdigest()[:16]
        result.append(CatalogEntry(eid, name, revision, stars, element, icon, raw, is_preview=not opened))
    if not result:
        raise RuntimeError("国服图鉴没有有效角色，中止本轮探测")
    if not any(e.raw["avatar_id"] for e in result):
        raise RuntimeError("国服图鉴与养成计算器没有可交叉核对的角色")
    return unique_catalog_entries(result)


def fetch_catalog(game: str, *, proxy: str | None = None, timeout: float = 15) -> list[CatalogEntry]:
    app, channel = _CHANNELS[game]
    deadline = time.monotonic() + timeout
    wiki = request_data(f"{_OBC}/{app}/v1/home/content/list?app_sn={app}&channel_id={channel}",
                        headers={"Referer": "https://baike.mihoyo.com/"}, section="list",
                        proxy=proxy, timeout=timeout)
    records = []
    page, size = 1, 200
    while True:
        if game == "genshin":
            url = f"{_CALC}/e20200928calculate/v1/avatar/list"
            body = {"page": page, "size": size, "is_all": True, "lang": "zh-cn"}
        else:
            url = f"{_CALC}/rpgcalc/avatar/list?lang=zh-cn&page={page}&size={size}"
            body = None
        data = request_data(url, headers={"Referer": "https://act.mihoyo.com/"}, payload=body,
                            timeout=deadline - time.monotonic(), proxy=proxy)
        batch = data.get("list")
        if not isinstance(batch, list) or (batch and batch == records[-len(batch):]):
            raise RuntimeError("养成计算器返回无效或重复分页")
        records.extend(batch)
        if game == "genshin":
            if len(records) == data.get("total"):
                break
            if not batch or len(records) > int(data.get("total") or 0):
                raise RuntimeError("养成计算器角色数与总数不一致")
        elif len(batch) < size:
            break
        page += 1
    return parse_catalog(game, wiki, records)
