"""国服攻略补充。只消费已经审核的结构化记录，不执行网页脚本，不用讨论帖判断实装。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import date, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote

from ...aliases import safe_filename
from ...dict_cache import load_cached_dict, save_cached_dict
from ...paths import BUNDLED_DATA_DIR
from ...quality import detect_english_leak
from . import everness
from .domestic import CN_TIME, _NAME, _NOTICE, historical_release
from .station import STATION, _SLOTS

GUIDES = BUNDLED_DATA_DIR / "guides" / "nte"
# 只查询项目自己维护的同名数据文件。未随插件打包的新角色也可在下次补查时使用。
_PUBLIC = "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_card/main/data/guides/nte/"
_CALCULATOR = "https://www.ntetools.com/dps/"
_MAX_SIZE = 32768
_BAD_DATA = (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError)
_SET_ALIASES = {"恶魔之血：诅咒": "恶魔之血：魂伤"}


def _bundled(name: str) -> bytes:
    if not re.fullmatch(_NAME, name or ""):
        return b""
    try:
        path = GUIDES / (safe_filename(name) + ".json")
        if path.is_file() and path.stat().st_size <= _MAX_SIZE:
            return path.read_bytes()
    except OSError:
        pass
    return b""


def revision(name: str) -> str:
    """只对查询命中的国服档案检查内置攻略版本，不按插件版本重抓其他角色。"""
    source = _bundled(name)
    return hashlib.sha256(source.replace(b"\r\n", b"\n")).hexdigest()[:16] if source else ""


def changed(card: dict) -> bool:
    meta = card.get("meta") or {}
    name = (card.get("character") or {}).get("name")
    # 老版本新装时公告可能已经离开窗口。只有独立确认过开放的同名角色才补查随包攻略。
    if not meta.get("cn_notice") and not historical_release(name):
        return False
    installed = revision(name)
    return bool(installed and installed != meta.get("cn_guide_revision"))


def _text(value: str, limit: int = 100) -> bool:
    return bool(isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value
                and not re.search(r"[\x00-\x1f<>*{}\[\]\\|$]|://|^#|待补|占位", value)
                and not detect_english_leak(value))


def _number(value: float) -> bool:
    return type(value) in (float, int) and 0.001 <= value < 1_000_000_000


def _strings(values: list, size: int, limit: int) -> bool:
    return isinstance(values, list) and len(values) == size and all(_text(v, limit) for v in values)


def _validate(plan: dict, entry: dict, profile: dict, catalog: dict) -> None:
    """整组校验后才合并。只读白名单字段，来源文件不得指定本地路径或网络请求地址。"""
    name = entry["name"]
    notice = _NOTICE.fullmatch(entry.get("cn_notice") or "")
    if (type(plan["format"]) is not int or plan["format"] != 1
            or plan["name"] != name or name != profile["name"] or not notice
            or plan["notice"] != entry["cn_notice"] or not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}", plan["version"])
            or (profile.get("version") and plan["version"] != profile["version"])
            or not plan["element"] or plan["element"] != profile["element"]
            or plan["grade"] not in ("S", "A") or plan["grade"] != profile["rarity_grade"]
            or (entry.get("rarity_grade") and plan["grade"] != entry["rarity_grade"])
            or (profile.get("arc_compat") and plan["arc_class"] != profile["arc_compat"])
            or plan["arc_class"] not in ("固态", "液态", "气态", "等离子", "聚合")
            or not re.fullmatch(r"[1-9][0-9]{2,7}", plan["everness_id"])
            or any(profile.get(k) and plan["everness_id"] != profile[k] for k in ("everness_id", "id"))):
        raise ValueError("国服公告或角色身份不符")
    checked = date.fromisoformat(plan["checked"])
    if (checked.isoformat() != plan["checked"] or checked.strftime("%Y%m%d") < notice[1]
            or checked > datetime.now(CN_TIME).date()):
        raise ValueError("复核日期无效")
    actual = {label: profile["skills"][slot]["name"] for label, slot in _SLOTS.items()}
    order = plan["priority"]
    if (actual != plan["skill_names"] or not all(_text(v, 50) for v in actual.values())
            or not isinstance(order, list) or not 1 <= len(order) <= 4
            or len(order) != len(set(order)) or not set(order) <= actual.keys()):
        raise ValueError("技能名称或优先级不符")
    if not (1 <= len(plan["tags"]) <= 3 and _strings(plan["tags"], len(plan["tags"]), 12)):
        raise ValueError("角色标签无效")

    teams = plan["teams"]
    if not isinstance(teams, list) or not 1 <= len(teams) <= 4:
        raise ValueError("编队数不符")
    for team in teams:
        members = team["members"]
        if (not _strings(members, 4, 20) or members[0] != name or not _strings(team["roles"], 4, 8)
                or len(set(members)) != 4 or not set(members) <= catalog.keys()
                or not _text(team["tag"], 14) or not _text(team["note"])):
            raise ValueError("编队须包含本人和三位已入目录的队友")
    bench = plan["benchmark"]
    if (bench["team"] != teams[0]["members"] or not _strings(bench["arcs"], 4, 26)
            or not _text(bench["main_stat"], 20)
            or not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?", bench["version"])
            or type(bench["level"]) is not int or bench["level"] != 80
            or type(bench["arc_rank"]) is not int or not 1 <= bench["arc_rank"] <= 5
            or not isinstance(bench["include_collapse"], bool)
            or not _number(bench["cycle"]) or not _number(bench["baseline"])):
        raise ValueError("缺少同一队伍的测算基准")
    titles = {r["node_num"]: r["title"] for r in profile["awakenings"]}
    nodes = bench["nodes"]
    if (not isinstance(nodes, list) or len(nodes) != 6 or len(profile["awakenings"]) != 6
            or set(titles) != set(range(1, 7)) or not all(_text(t, 50) for t in titles.values())
            or any(type(row["number"]) is not int or not _number(row["dps"])
                   or not _text(row["brief"], 14) for row in nodes)
            or {row["number"]: row["title"] for row in nodes} != titles):
        raise ValueError("觉醒节点身份或逐项测算不完整")
    arcs = plan["arcs"]
    if (not isinstance(arcs, list) or not 1 <= len(arcs) <= 7 or len({a["name"] for a in arcs}) != len(arcs)
            or arcs[0]["name"] != bench["arcs"][0] or arcs[0]["percent"] != 100):
        raise ValueError("首推弧盘和测算基准不符")
    if any(b["percent"] > a["percent"] for a, b in zip(arcs, arcs[1:])):
        raise ValueError("弧盘排名与相对输出不一致")
    for arc in arcs:
        if (not _text(arc["name"], 26) or arc["grade"] not in ("S", "A", "B")
                or not _number(arc["percent"]) or arc["percent"] > 100
                or type(arc["attack"]) is not int or not 0 < arc["attack"] < 10000
                or not _text(arc["stat"], 20) or not _text(arc["note"])
                or ("image" in arc and not re.fullmatch(r"Fork_[a-zA-Z0-9_]+\.png", arc["image"]))
                or ("station" in arc and (not _text(arc["station"], 28)
                                         or "/" in arc["station"] or arc["station"] in {".", ".."}))):
            raise ValueError("弧盘数据无效")
    video = plan["arc_video"]
    if (not re.fullmatch(r"BV[A-Za-z0-9]{10}", video["id"]) or not _text(video["author"], 24)
            or type(video["second"]) is not int or not 0 <= video["second"] < 86400):
        raise ValueError("弧盘测算出处无效")
    if (not isinstance(plan["articles"], list) or not 1 <= len(plan["articles"]) <= 8
            or len({s["id"] for s in plan["articles"]}) != len(plan["articles"])):
        raise ValueError("缺少攻略出处")
    for source in plan["articles"]:
        if (not re.fullmatch(r"[0-9]{15,22}", source["id"]) or not re.fullmatch(r"[0-9]{1,20}", source["user"])
                or not re.fullmatch(r"[a-f0-9]{64}", source["text_sha256"]) or not _text(source["author"], 24)
                or not _text(source["usage"], 32)):
            raise ValueError("攻略出处无效")
    sets = plan["sets"]
    if (not isinstance(sets, list) or not 1 <= len(sets) <= 2
            or bench["set"] not in {s["name"] for s in sets}
            or len({s["name"] for s in sets}) != len(sets) or len({s["icon"] for s in sets}) != len(sets)):
        raise ValueError("缺少测算套装")
    for item in sets:
        if (not _text(item["name"], 24) or not _text(item["tag"], 20)
                or type(item["icon"]) is not int or not 1 <= item["icon"] <= 9999):
            raise ValueError("卡带数据无效")
    for field in ("main_stats", "sub_stats"):
        if (not isinstance(plan[field], list) or not 1 <= len(plan[field]) <= 8
                or not all(_text(v, 24) for v in plan[field])):
            raise ValueError("词条无效")
    if not all(_text(plan[k]) for k in ("skill_note", "rotation", "set_note")):
        raise ValueError("技能或词条说明无效")


def load_guide(
    entry: dict, profile: dict, catalog: dict, *, cache_dir: Path, get_text: Callable,
    proxy: str | None,
) -> dict:
    name = entry.get("name") or ""
    if (not _NOTICE.fullmatch(entry.get("cn_notice") or "") or not re.fullmatch(_NAME, name)
            or not profile or profile.get("name") != name):
        return {}
    raw = _bundled(name)
    path = cache_dir / "guides" / f"{safe_filename(name)}.json"
    try:
        if raw:
            plan = json.loads(raw)
            _validate(plan, entry, profile, catalog)
            return plan
        raw = get_text(_PUBLIC + quote(name, safe="") + ".json", proxy=proxy, timeout=5, max_bytes=_MAX_SIZE)
        if len(raw.encode("utf-8")) > _MAX_SIZE:
            raise ValueError("公开数据超过长度限制")
        plan = json.loads(raw)
        _validate(plan, entry, profile, catalog)
        try:
            save_cached_dict(path, plan)
        except OSError as exc:
            print(f"[WARN] {name} 的国服攻略缓存写入失败 ({exc})")
        return plan
    except (OSError, HTTPException, *_BAD_DATA) as exc:
        if raw:
            print(f"[WARN] {name} 的国服攻略未通过核验 ({exc})")
    cached = load_cached_dict(path)
    if cached:
        try:
            _validate(cached, entry, profile, catalog)
            return cached
        except _BAD_DATA:
            pass
    return {}


def _awakenings(plan: dict, nodes: list[dict]) -> str:
    bench = plan["benchmark"]
    baseline = bench["baseline"]
    # 只有单独激活一个节点的队伍秒伤可进入这里，不叠加共鸣或其他节点的收益。
    gains = {row["number"]: round((row["dps"] / baseline - 1) * 100, 2) for row in bench["nodes"]}
    brief = {row["number"]: row["brief"] for row in bench["nodes"]}
    rank = sorted((i for i in gains if gains[i] > 0), key=gains.get, reverse=True)
    preferred = [i for i in rank if len(rank) <= 3 or gains[i] >= gains[rank[2]]]
    for node in nodes:
        i = node["node_num"]
        node["brief"] = brief[i]
        node["gain_badge"] = f"{gains[i]:+.2f}%" if gains[i] else "持平"
        node["recommended"] = i in preferred
    order = "、".join(f"{n}觉" for n in preferred)
    return ("输出优先 " + order + "。" if order else "") + "战力云按零觉队伍模拟，每次只开一个节点，比较队伍秒伤。"


def _arc_icon(arc: dict, dicts: dict, lookup_arc: Callable | None) -> tuple[str, str]:
    name = arc["name"]
    # MediaWiki 将 # 解释为锚点。弧盘图标按已核实的文件名定位，不按显示名猜 URL。
    if "image" in arc:
        file = arc["image"]
        digest = hashlib.md5(file.encode()).hexdigest()
        return f"{STATION}/images/{digest[0]}/{digest[:2]}/{file}", ""
    bw_url = (dicts["arc_by_name"].get(name) or {}).get("icon_url", "")
    try:
        info = lookup_arc(name, "") if lookup_arc else {}
    except Exception as exc:
        print(f"[WARN] {name} 的弧盘图标暂不可用 ({exc})")
        info = {}
    return info.get("icon_url", ""), bw_url


def _references(plan: dict) -> list[dict]:
    video = plan["arc_video"]
    refs = [
        {"label": f"异环官网 · 国服 {plan['version']} 开放公告", "url": plan["notice"]},
        {"label": f"异环战力云 V{plan['benchmark']['version']} · 单项觉醒模拟", "url": _CALCULATOR},
        {"label": f"{video['author']} · 弧盘对比",
         "url": f"https://www.bilibili.com/video/{video['id']}/?t={video['second']}"},
        {"label": "异环信息站 · 角色档案", "url": f"{STATION}/{quote(plan['name'], safe='')}"},
        {"label": "Everness · 角色图鉴", "url": f"{everness.SITE}/zh-Hans/espers/{plan['everness_id']}"},
        {"label": "Everness · 空幕卡带", "url": f"{everness.SITE}/zh-Hans/modules"},
    ]
    for arc in plan["arcs"]:
        if arc.get("station"):
            refs.append({"label": f"异环信息站 · {arc['name']}", "url": f"{STATION}/{quote(arc['station'], safe='')}"})
    for article in plan["articles"]:
        refs.append({"label": f"TapTap {article['author']} · {article['usage']}",
                     "url": "https://www.taptap.cn/moment/" + article["id"]})
    return refs


def build_sections(
    plan: dict, dicts: dict, terms: dict, *, nodes: list[dict], skills: list[dict], avatar_url: str,
    lookup_arc: Callable | None, bind: Callable,
) -> dict:
    """输出原生卡片字段。素材沿用同步器的 URL 指纹和临时文件，不接受攻略文件里的 HTML。"""
    ranks = {slot: i for i, slot in enumerate(plan["priority"], 1)}
    for sk in skills:
        sk["rank"] = ranks.get(sk["slot"])
    skills.sort(key=lambda sk: sk["rank"] or 99)

    arcs = []
    for source in plan["arcs"]:
        name, grade = source["name"], source["grade"]
        tier = f"首推弧盘 · {grade}级" if not arcs else f"{grade}级 · {source['percent']:.2f}%"
        item = {
            "name": name, "rarity": {"S": 5, "A": 4, "B": 3}[grade], "rarity_grade": grade,
            "tier": tier, "arc_class": plan["arc_class"], "atk_max": str(source["attack"]),
            "main_stat": source["stat"], "note": source["note"],
        }
        if arcs:
            item["comparison_pct"] = source["percent"]
        url, fallback = _arc_icon(source, dicts, lookup_arc)
        key = hashlib.md5(name.encode()).hexdigest()[:8]
        bind(item, "icon_local", url, f"assets/shared/arc_{key}.png", fallback_url=fallback)
        arcs.append(item)

    sets = []
    for source in plan["sets"]:
        name = source["name"]
        key = _SET_ALIASES.get(name, name)
        bw = dicts["cartridges_by_name"].get(key) or {}
        fallback = terms["cartridge_effects_fallback"].get(key) or {}
        item = {"name": name, "tag": source["tag"],
                "two_pc": bw.get("two_pc") or fallback.get("two_pc", ""),
                "four_pc": bw.get("four_pc") or fallback.get("four_pc", "")}
        url = f"{everness.ASSETS}UI_Icon/kongmu/256/UI_YH_kongmuicon__{source['icon']}.webp"
        bind(item, "icon_local", url, f"assets/shared/everness_set_{source['icon']}.png")
        sets.append(item)

    data = plan["benchmark"]
    bench = {key: data[key] for key in ("team", "arcs", "baseline", "cycle", "version", "level", "arc_rank",
                                        "include_collapse", "set", "main_stat")}
    bench["nodes"] = [{"number": row["number"], "dps": row["dps"]} for row in data["nodes"]]
    bench["roles"] = plan["teams"][0]["roles"]
    teams = []
    for team in plan["teams"]:
        members = []
        for name, role in zip(team["members"], team["roles"]):
            profile = dicts["char_by_name"][name]
            member = {"name": name, "role": role}
            url = avatar_url if name == plan["name"] else profile.get("icon_url") or ""
            bind(member, "avatar_local", url, f"assets/chars/{safe_filename(name)}/avatar.png",
                 fallback_url=profile.get("team_icon") or "")
            members.append(member)
        teams.append({"name": " · ".join(team["members"]), "tag": team["tag"], "note": team["note"],
                      "members": members})

    return {
        "meta": {"cn_guide": {"version": plan["version"], "checked": plan["checked"],
                              "authors": [a["author"] for a in plan["articles"]],
                              "references": _references(plan), "benchmark": bench}},
        "character": {"awakening_summary": _awakenings(plan, nodes), "role_tags": plan["tags"]},
        "arcs": {"items": arcs, "order_text": " > ".join(a["name"] for a in arcs[:3]),
                 "note": f"弧盘对比取自「{plan['arc_video']['author']}」，以混频 1 的 {arcs[0]['name']} 队伍秒伤为 100%。"
                         "该组配置与觉醒模拟不同。"},
        "skills": {"priority_text": " > ".join(plan["priority"]), "advice": plan["skill_note"],
                   "rotation": plan["rotation"]},
        "cartridges": {"sets": sets, "main_stats": plan["main_stats"], "sub_stats": plan["sub_stats"],
                       "note": plan["set_note"]},
        "teams": {"items": teams},
    }
