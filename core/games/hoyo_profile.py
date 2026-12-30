"""两套国服详情的共同校验和档案字段。化名只参与查询，不作为跨站绑定依据。"""
from __future__ import annotations

import json
import re
from html import unescape
from pathlib import Path

from ..aliases import normalize_key
from ..models import CatalogEntry
from ..quality import detect_english_leak
from .hoyo_api import fetch_profile, request_data, yatta_items
from .hoyo_catalog import _filter_values, clean_name, form_mismatch

GI_ASSETS = "https://gi.yatta.moe/assets/UI/"
SR_ASSETS = "https://sr.yatta.moe/hsr/assets/UI/"
_ELEMENTS = {"冰": "Ice", "雷": "Electric", "火": "Fire", "水": "Water", "风": "Wind", "岩": "Rock", "草": "Grass"}
_WEAPONS = {"弓": "BOW", "法器": "CATALYST", "长柄武器": "POLE", "单手剑": "SWORD_ONE_HAND", "双手剑": "CLAYMORE"}
_SR_PATHS = {"毁灭": "destruction", "巡猎": "hunt", "智识": "erudition", "同谐": "harmony",
             "虚无": "nihility", "存护": "preservation", "丰饶": "abundance", "记忆": "memory", "欢愉": "elation"}
_SR_ELEMENTS = {"雷": "lightning", "火": "fire", "冰": "ice", "风": "wind",
                "虚数": "imaginary", "量子": "quantum", "物理": "physical"}


_LINK = re.compile(r"\{LINK#[A-Za-z0-9_]+\}([^{}]+)\{/LINK\}")
_GENDER = re.compile(r"\{([FM])#([^{}]+)\}\s*\{([FM])#([^{}]+)\}")
_TOKEN = re.compile(r"\{\{|\{/?[A-Za-z_][^{}]*\}|\{/?(?:LINK|[FM]#|NICKNAME)|\$undefined|#\d+\[")
BASE_KEYS = ("生命值", "防御力", "攻击力")


def has_markup(text: str) -> bool:
    return bool(_TOKEN.search(text) or re.search(r"<[/a-zA-Z][^>]*>", text))


def plain(raw: str, *, game: str = "", owner: str = "") -> str:
    """清理富文本标签。不能显示未代入的倍率、日文假名和模板占位。"""
    text = re.sub(r"</(?:p|li|tr|h\d)>|<br\s*/?>", "\n", str(raw or ""), flags=re.I)
    text = unescape(re.sub(r"<[^>]*>", "", text)).replace("\\n", "\n")
    # 成对链接仅保留原文。性别槽指向玩家，不能从其他角色的性别推断。
    text = _LINK.sub(r"\1", text)
    protagonist = {"genshin": "旅行者", "hsr": "开拓者"}.get(game)
    if protagonist:
        text = text.replace("{NICKNAME}", protagonist)
        if owner.startswith(protagonist + "·") and owner.endswith(("（女）", "（男）")):
            gender = "F" if owner.endswith("（女）") else "M"

            def choose(pair):
                if pair[1] == pair[3]:
                    return pair[0]
                return pair[2] if pair[1] == gender else pair[4]

            text = _GENDER.sub(choose, text)
    text = re.sub(r"\s+", " ", text).strip()
    if (not text or text in {"—", "——", "-", "暂无", "待补充", "???", "None", "null"}
            or has_markup(text) or re.search(r"[\u3040-\u30ff]", text)
            or detect_english_leak(text)):
        return ""
    return text


def attrs(rows: list) -> dict[str, str]:
    return {v["key"]: plain(v["value"][0]) for v in rows if v.get("key") and v.get("value")}


def components(page: dict, kind: str, name: str = ""):
    root = page.get("rpg_new_tmp_content") or page
    for mod in root.get("modules") or []:
        if mod.get("switch") or (name and mod.get("name") != name):
            continue
        for c in mod.get("components") or []:
            if (c.get("component_id") or c.get("componentId")) != kind:
                continue
            try:
                data = json.loads(c.get("data") or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict):
                yield data


def component(page: dict, kind: str, name: str = "") -> dict:
    return next(components(page, kind, name), {})


def wiki_url(game: str, eid: str) -> str:
    prefix = "baike.mihoyo.com/ys/obc" if game == "genshin" else "bbs.mihoyo.com/sr/wiki"
    return f"https://{prefix}/content/{eid}/detail"


def _wiki(game: str, entry: CatalogEntry, proxy: str | None) -> dict:
    if not entry.entry_id.isdecimal():
        raise ValueError("无效的米游社条目号")
    host = "https://act-api-takumi-static.mihoyo.com"
    if game == "genshin":
        url = f"{host}/hoyowiki/genshin/wapi/entry_page?entry_page_id={entry.entry_id}"
        return request_data(url, proxy=proxy, section="page", headers={
            "x-rpc-wiki_app": "genshin", "x-rpc-language": "zh-cn", "Referer": "https://baike.mihoyo.com/",
        })["page"]
    url = f"{host}/common/blackboard/sr_wiki/v1/content/info?app_sn=sr_wiki&content_id={entry.entry_id}"
    return request_data(url, proxy=proxy, section="content", headers={"Referer": "https://bbs.mihoyo.com/"})["content"]


def valid_wiki(game: str, entry: CatalogEntry, page: dict) -> bool:
    if not isinstance(page, dict) or str(page.get("id")) != entry.entry_id:
        return False
    title = entry.raw.get("title") or re.sub(r"（[男女]）$", "", entry.name)
    aid = entry.raw.get("avatar_id", "")
    kind = entry.raw.get("weapon_type" if game == "genshin" else "path")
    if not aid or form_mismatch(game, entry.name, aid, entry.element, kind, entry.entry_id):
        return False
    if game == "genshin":
        if (page.get("beta") or page.get("status") != "Online" or clean_name(page.get("name")) != title
                or page.get("lang") not in (None, "", "zh-cn", "zh_CN")
                or (page.get("ext") or {}).get("corner_mark") not in ("None", None)
                or not any(str(m.get("id")) == "25" and m.get("name") == "角色" for m in page.get("menus") or [])):
            return False
        info = component(page, "role_base_info")
        expected = title
        if title.startswith("旅行者·"):
            expected = "旅行者（空）" if entry.name.endswith("（男）") else "旅行者（荧）"
        props = _filter_values({"ext": (page.get("ext") or {}).get("fe_ext")}, 25)
        weapon = attrs(info.get("attr") or []).get("武器类型")
        return (normalize_key(info.get("name")) == normalize_key(expected)
                and (not entry.rarity or info.get("star") == entry.rarity)
                and (not weapon or weapon == kind) and props.get("武器", kind) == kind
                and props.get("元素", entry.element) == entry.element)
    root = page.get("rpg_new_tmp_content") or {}
    info = (root.get("base") or {}).get("userInfo") or {}
    names = {normalize_key(entry.name)}
    if title.startswith("开拓者·"):
        # 部分详情的抬头不带性别，摘要、形态和实际角色 ID 仍须逐一相符。
        if clean_name(page.get("summary")) != "角色-" + entry.name:
            return False
        names.add(normalize_key(title))
    path = _SR_PATHS.get(kind, "")
    base = str(info.get("baseType") or "").lower().removeprefix("the")
    if base and base != path:
        return False
    graphs = list(components(page, "trace_graph"))
    for graph in graphs:
        if (graph.get("roleId") and str(graph["roleId"]) != aid) or (graph.get("path") and graph["path"] != path):
            return False
    props = _filter_values(page, 18)
    avatar = str(info.get("avatarId"))
    if avatar == "0":
        # 白露等旧页抬头的编号为零。须由唯一行迹图和明确的国服筛选项共同确认，
        # 不能把缺号、冲突的非零编号或尚未核实开放的记录当成同一角色。
        if (entry.is_preview is not False or not re.fullmatch(r"[1-9]\d*", aid)
                or entry.element not in _SR_ELEMENTS or entry.rarity not in (4, 5)
                or (page.get("summary") and clean_name(page["summary"]) != "角色-" + entry.name)
                or len(graphs) != 1 or str(graphs[0].get("roleId")) != aid
                or not path or graphs[0].get("path") != path
                or props.get("命途") != kind or props.get("属性") != entry.element
                or {"五星": 5, "四星": 4}.get(props.get("星级")) != entry.rarity):
            return False
    elif avatar != aid:
        return False
    return (root.get("type") == "role" and clean_name(page.get("title")) == title
            and normalize_key(info.get("name")) in names
            and info.get("rarity") == entry.rarity
            and (not info.get("elementId") or info["elementId"] == _SR_ELEMENTS.get(entry.element))
            and props.get("命途", kind) == kind and props.get("属性", entry.element) == entry.element)


def trace_groups(profile: dict):
    """本体与忆灵不是同一层级。只解析可升级的技能与天赋。"""
    traces = profile.get("traces") or {}
    yield traces.get("mainSkills") or {}
    spirit = traces.get("servantSkills") or {}
    for kind in ("skills", "talents"):
        yield spirit.get(kind) or {}


def valid_profile(game: str, entry: CatalogEntry, data: dict) -> bool:
    if (not isinstance(data, dict) or str(data.get("id")) != entry.raw.get("avatar_id") or not data.get("name")
            or (entry.rarity and data.get("rank") != entry.rarity)):
        return False
    name = clean_name(data["name"])
    aid = str(data["id"])
    kind = entry.raw.get("weapon_type" if game == "genshin" else "path")
    if form_mismatch(game, entry.name, aid, entry.element, kind, entry.entry_id):
        return False
    if game == "genshin":
        if entry.name.startswith("旅行者·"):
            male = entry.name.endswith("（男）")
            icon = "UI_AvatarIcon_PlayerBoy" if male else "UI_AvatarIcon_PlayerGirl"
            if (name != "旅行者" or data.get("bodyType") != ("BOY" if male else "GIRL")
                    or data.get("icon", icon) != icon):
                return False
        elif name != entry.name:
            return False
        return (data.get("element") == _ELEMENTS.get(entry.element)
                and data.get("weaponType") == "WEAPON_" + _WEAPONS.get(entry.raw.get("weapon_type"), ""))
    types = data.get("types") or {}
    expected = "开拓者" if entry.name.startswith("开拓者·") else "三月七" if entry.name == "仙舟三月七" else entry.name
    if not aid.isdecimal() or str(data.get("icon", aid)) != aid:
        return False
    for factor, group in [(100, data.get("eidolons") or {}), *((1000, g) for g in trace_groups(data))]:
        for key, row in group.items():
            if not str(key).isdecimal() or str(row.get("id")) != key or int(key) // factor != int(aid):
                return False
            if factor == 100 and row.get("rank") != int(key) % 100:
                return False
    return (name == expected and (types.get("pathType") or {}).get("name") == kind
            and (types.get("combatType") or {}).get("name") == entry.element)


def _verified_portrait(profile: dict, avatars: dict) -> bool:
    """原神立绘 URL 从 icon 派生。详情的名字和编号相符时仍可能出现别人的素材名。"""
    aid = str(profile["id"])
    row = avatars.get(aid) or {}
    return bool(str(row.get("id")) == aid and re.fullmatch(r"UI_AvatarIcon_[A-Za-z0-9_]+", str(profile.get("icon")))
                and all(row.get(k) == profile.get(k) for k in ("icon", "element", "weaponType", "rank"))
                and all(clean_name(row.get(k)) == clean_name(profile.get(k)) for k in ("name", "route")))


def load_sources(game: str, entry: CatalogEntry, proxy: str | None, *, cache_dir: Path | None = None) -> tuple[dict, dict]:
    """只对已解禁目标读取详情。国服明确错页时不以社区数据推断开放或拼装该卡。"""
    if entry.is_preview is not False or not entry.raw.get("avatar_id"):
        raise ValueError("尚未核实可养成角色")
    try:
        page = _wiki(game, entry, proxy)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[WARN] 国服详情暂不可用 {entry.name}：{exc}")
        page = {}
    else:
        if not valid_wiki(game, entry, page):
            raise ValueError("米游社详情的角色、编号、形态或开放状态与目录不符")
    try:
        profile = fetch_profile(game, entry.raw["avatar_id"], proxy=proxy)
        if not valid_profile(game, entry, profile):
            raise ValueError("角色、编号或形态不匹配")
        if game == "genshin" and profile.get("icon"):
            if cache_dir is None or not _verified_portrait(
                    profile, yatta_items(game, "avatar", cache_dir=cache_dir, proxy=proxy)):
                raise ValueError("角色目录与详情的立绘标识不匹配")
    except (OSError, ValueError, RuntimeError) as exc:
        if not page:
            raise
        print(f"[WARN] 不使用 Yatta 的 {entry.name} 资料：{exc}")
        profile = {}
    return page, profile


def _unarmed_attack(value: str) -> str:
    # 253（无武器230）、232（209无武器）、带武器 360 无武器 337、208（无武器）。
    compact = re.sub(r"\s+", "", value).replace("（", "(").replace("）", ")")
    for pattern in (r"(?:带武器\d+)?无武器[:：]?(\d+)", r"(\d+)\(无武器\)",
                    r"(?:\d+)?\(无武器[:：]?(\d+)\)", r"(?:\d+)?\((\d+)无武器\)",
                    r"(\d+)无武器", r"(\d+)"):
        if match := re.fullmatch(pattern, compact):
            return match[1]
    return ""


def base_stats(page: dict, level: int) -> dict:
    for tab in component(page, "role_ascension").get("list") or []:
        if (tab.get("tabName") or tab.get("tab_name")) != f"{level}级属性":
            continue
        # 必须在合并同名键之前区分白值和突破加成。两个不同白值不能按顺序猜。
        values: dict[str, set[str]] = {}
        for row in tab.get("attr") or []:
            if not isinstance(row, dict) or not isinstance(row.get("value"), list) or not row["value"]:
                continue
            label, value = plain(row.get("key")), plain(row["value"][0])
            if level == 90:
                label = label.removeprefix("突破后")
                if label in BASE_KEYS:
                    if value.endswith("%"):
                        label += "加成"
                    elif label == "攻击力":
                        value = _unarmed_attack(value)
            if label and re.fullmatch(r"\d+(?:\.\d+)?%?", value):
                values.setdefault(label, set()).add(value)
        items = [{"label": key, "value": next(iter(group))} for key, group in values.items() if len(group) == 1]
        return {"level": level, "items": items}
    return {}


def first_image(html: str) -> str:
    img = re.search(r'<img\b[^>]*?\bsrc="([^"]+)"', html, re.I)
    return unescape(img[1]) if img else ""


def append_node(nodes: dict, idx: int, title: str, desc: str, icon: str) -> None:
    """两处同阶真名相符时才可互补正文和图标，缺行不得令其他阶前移。"""
    if not 1 <= idx <= 6 or not title or not re.search(r"[\u4e00-\u9fff]", title):
        return
    node = nodes.setdefault(idx, {"node_num": idx, "title": title})
    if normalize_key(node["title"]) == normalize_key(title):
        if desc:
            node.setdefault("summary", desc)
        if icon:
            node.setdefault("icon_url", icon)


def dossier(entry: CatalogEntry, profile: dict) -> dict:
    return {"name": entry.name, "entry_id": entry.entry_id, "avatar_id": entry.raw["avatar_id"],
            "element": entry.element, "rarity": entry.rarity, "avatar_url": entry.icon_url,
            "show_bg_splash": False, "en_name": clean_name(profile.get("route"))}
