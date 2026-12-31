"""原神、星穹铁道的升级用量。只合计已逐级核实的组，不摊分总量。"""
from __future__ import annotations

import re
from collections import Counter
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from ..dict_cache import first_asset_url, load_cached_dict, save_cached_dict
from ..material_steps import (GENSHIN_SKILLS, GROUPS, HSR_SKILLS, Group, Steps, checked_steps,
                              comparison_fingerprint, confirmed_source, valid_count, valid_label)
from ..models import CatalogEntry
from ..quality import detect_english_leak, has_cjk
from .hoyo_api import request_data
from .hoyo_profile import GI_ASSETS, SR_ASSETS, components

# 观测枢的逐阶、逐级材料通常省略摩拉。以 BWIKI 的 Data:roleCompute/data2
# 及角色天赋表核对标准档位，只有行内数量逐项吻合时才补该档的费用。
_ASCENSION = ((1, 3, 3), (2, 3, 10, 15), (4, 6, 12, 20), (3, 8, 18, 30),
              (6, 12, 12, 45), (6, 20, 24, 60))
_TALENTS = ((3, 6), (2, 3), (4, 4), (6, 6), (9, 9), (1, 4, 4), (1, 6, 6),
            (2, 9, 12), (1, 2, 12, 16))
_TALENT_MORA = (12500, 17500, 25000, 30000, 37500, 120000, 260000, 450000, 700000)
_MORA_URL = GI_ASSETS + "UI_ItemIcon_202.png"
_BAD_ROW = (KeyError, ValueError, TypeError, AttributeError, IndexError)
_UNAVAILABLE = (OSError, ValueError, RuntimeError, HTTPException)
_CHECK_ERRORS = _BAD_ROW + _UNAVAILABLE


def _add(row: dict, name, count, icons: dict, icon: str) -> None:
    if (not valid_label(name) or not has_cjk(name) or detect_english_leak(name)
            or re.search(r"[\u3040-\u30ff]", name) or name in row or not valid_count(count)):
        raise ValueError("材料缺名、重复或数量无效")
    row[name] = count
    if icon:
        icons.setdefault(name, icon)


def _genshin_cost(row: dict, index: int, *, talent: bool, traveler: bool = False) -> dict:
    expected = list((_TALENTS if talent else _ASCENSION)[index])
    if not talent and traveler and index:
        # 旅行者无需首领素材，其他项仍须逐级核对。
        expected.remove((0, 2, 4, 8, 12, 20)[index])
    if talent and traveler and index >= 7 and row.get("星与火的基石") == 1:
        # 火旅行者的 9、10 级各消耗一份基石，不能套用其他角色的两份周本材料。
        expected[expected.index(2)] = 1
    mora = _TALENT_MORA[index] if talent else (index + 1) * 20000
    if sorted(n for name, n in row.items() if name != "摩拉") != expected or row.get("摩拉", mora) != mora:
        raise ValueError("材料或费用与升级档位不符")
    row["摩拉"] = mora
    return row


def _official_item(row: dict, item: dict, icons: dict) -> None:
    if (item.get("status") not in ("Online", "ContentStatusOnline")
            or not re.fullmatch(r"[1-9]\d*", str(item.get("ep_id") or item.get("id")))
            or not re.fullmatch(r"[1-9]\d{0,11}", str(item.get("amount")))):
        raise ValueError("未核实的材料条目")
    url = first_asset_url(item.get("img"), item.get("icon"))
    if not (urlsplit(url).hostname or "").endswith(".mihoyo.com"):
        url = ""
    _add(row, item.get("nickname") or item.get("title"), int(item["amount"]), icons, url)


def _official_ascension(gid: str, page: dict, icons: dict) -> Steps:
    gi = gid == "genshin"
    slot = "突破" if gi else "晋阶"
    levels = (20, 40, 50, 60, 70, 80) if gi else (20, 30, 40, 50, 60, 70)
    table, = components(page, "role_ascension")
    tabs = table["list"]
    rows = []
    for index, level in enumerate(levels):
        # 略过含角色经验费用的 1 级总表，以及 90 级以上的命星。
        tab, = (t for t in tabs if (t.get("tab_name") or t.get("tabName")) == f"{level}级{slot}")
        row = {}
        for item in tab["materials"]:
            _official_item(row, item, icons)
        if gi:
            _genshin_cost(row, index, talent=False, traveler=page["name"].startswith("旅行者"))
        elif "信用点" not in row or len(row) != (2 if index < 2 else 3):
            return {}
        rows.append(row)
    return {slot: rows}


class _CostCell(HTMLParser):
    """观测枢只读材料标签，忽略重复的图标、名称和视觉乘数。"""

    def __init__(self, icons: dict):
        super().__init__()
        self.icons = icons
        self.row: dict[str, int] = {}

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "span" and "data-entry-id" in fields:
            item = {k.removeprefix("data-entry-"): v for k, v in attrs if k.startswith("data-entry-")}
            _official_item(self.row, {**item, "title": item.get("name")}, self.icons)


def _official_talents(page: dict, icons: dict) -> Steps:
    result = {}
    talents, = components(page, "role_talent")
    for slot in GENSHIN_SKILLS:
        talent, = (t for t in talents["list"] if re.search(f"[（(]{slot}[）)]", t["tab_name"]))
        table = talent["attr"]
        columns = [s.strip().upper() for s in table["header"]]
        costs, = (r for r in table["row"] if re.sub(r"<[^>]+>", "", r[0]).strip() == "升级材料")
        result[slot] = []
        for level in range(2, 11):
            idx, = (i for i, heading in enumerate(columns) if heading == f"LV{level}")
            cell = _CostCell(icons)
            cell.feed(costs[idx])
            cell.close()
            result[slot].append(_genshin_cost(cell.row, level - 2, talent=True,
                                               traveler=page.get("name") == "旅行者·火"))
    return result


def _yatta_row(costs: dict, items: dict, icons: dict, *, gi: bool) -> dict:
    """只用与物品 ID 对应的简中名和图标，任何未知 ID 使本组待补。"""
    row = {}
    for key, n in costs.items():
        item = items[key]
        if not re.fullmatch(r"[1-9]\d*", key) or str(item.get("id", key if gi else "")) != key:
            raise ValueError("材料编号不符")
        if gi:
            token = f"UI_ItemIcon_{key}"
            url = f"{GI_ASSETS}{token}.png"
        else:
            token = key
            url = f"{SR_ASSETS}item/{token}.png"
        if item.get("icon") != token:
            url = first_asset_url(item.get("calc_icon"))
            if urlsplit(url).hostname != "act-webstatic.mihoyo.com":
                url = ""
        _add(row, item["name"], n, icons, url)
    if not gi and ("信用点" not in row or costs.get("2") != row["信用点"]):
        raise ValueError("缺少信用点")
    return row


def _gi_cost(step: dict, items: dict, icons: dict, index: int, *, talent: bool, traveler: bool = False) -> dict:
    row = _yatta_row(step["costItems"], items, icons, gi=True)
    _add(row, "摩拉", step["coinCost"], icons, _MORA_URL)
    return _genshin_cost(row, index, talent=talent, traveler=traveler)


def _gi_ascension(profile: dict, icons: dict) -> Steps:
    rows = []
    for i, level in enumerate((40, 50, 60, 70, 80, 90)):
        step, = (s for s in profile["upgrade"]["promote"] if s["promoteLevel"] == i + 1)
        if step["unlockMaxLevel"] != level:
            return {}
        rows.append(_gi_cost(step, profile["items"], icons, i, talent=False, traveler=profile["name"] == "旅行者"))
    return {"突破": rows}


def _gi_talents(profile: dict, icons: dict) -> Steps:
    result = {}
    seen = set()
    # 槽 2 是特殊冲刺，不能当作第三项升级技能。
    for slot, key in zip(GENSHIN_SKILLS, ("0", "1", "3"), strict=True):
        talent = profile["talent"][key]
        if talent["skillId"] in seen or talent["type"] != int(key == "3") or not talent.get("name"):
            return {}
        seen.add(talent["skillId"])
        rows = []
        for level in range(2, 11):
            step = talent["promote"][str(level)]
            if step["level"] != level:
                return {}
            rows.append(_gi_cost(step, profile["items"], icons, level - 2, talent=True,
                                 traveler=profile.get("id") in ("10000005-pyro", "10000007-pyro")))
        result[slot] = rows
    return result


def _sr_ascension(profile: dict, items: dict, icons: dict) -> Steps:
    rows = []
    # 星铁的 costItems 在当前阶，末行 80 级无花费。
    for i in range(6):
        step, = (s for s in profile["upgrade"] if s["level"] == i)
        row = _yatta_row(step["costItems"], items, icons, gi=False)
        if step["maxLevel"] != (i + 2) * 10 or len(row) != (2 if i < 2 else 3):
            return {}
        rows.append(row)
    return {"晋阶": rows}


def _calculator_items(profile: dict, cache_dir: Path, proxy: str | None) -> dict:
    """星铁物品词典滞后时，仅用一次国服计算补物品名。合计绝不反推分组或等级。"""
    aid = profile["id"]
    if not valid_count(aid):
        return {}
    traces = profile["traces"]
    nodes = [*traces["mainSkills"].values(), *traces["subSkills"].values()]
    for branch in (traces.get("servantSkills") or {}).values():
        nodes.extend(branch.values())
    costs: Counter[str] = Counter()
    skills = []
    for n in nodes:
        if n["id"] // 1000 != aid or n["maxLevel"] not in (1, 6, 10):
            return {}
        if n["pointType"] == "Unknown":
            continue
        skills.append({"item_id": str(n["id"]), "cur_level": 1, "target_level": n["maxLevel"]})
        for step in n["promote"].values():
            costs.update(step["costItems"] or {})
    target = cache_dir / f"rpgcalc_items_{aid}.json"
    try:
        result = request_data(
            "https://api-takumi.mihoyo.com/event/rpgcalc/compute?game=hkrpg",
            headers={"Referer": "https://act.mihoyo.com/"}, proxy=proxy, timeout=8, section="skill_consume",
            payload={"game": "hkrpg", "lang": "zh-cn", "skill_list": skills,
                     "avatar": {"item_id": str(aid), "cur_level": 1, "target_level": 80}},
        )
        # 角色升级的汇总包含经验和额外信用点，只有行迹合计能直接逐项对照。
        trace = result["skill_consume"]
        if len(trace) != len(costs) or {r["item_id"]: r["num"] for r in trace} != dict(costs):
            return {}
        found = {}
        for item in [*trace, *result["avatar_consume"]]:
            key = item["item_id"]
            if key not in profile["ascension"]:
                continue
            name = item["item_name"]
            if (not valid_label(name) or not has_cjk(name) or detect_english_leak(name)
                    or key in found and found[key]["name"] != name):
                return {}
            found.setdefault(key, {"id": key, "name": name, "calc_icon": item.get("item_url")})
        if found.keys() != profile["ascension"].keys():
            return {}
        save_cached_dict(target, found)
        return found
    except _UNAVAILABLE:
        return load_cached_dict(target) or {}


def _sr_items(profile: dict, cache_dir: Path, proxy: str | None) -> dict:
    from .hoyo_api import yatta_items

    try:
        items = yatta_items("hsr", "item", cache_dir=cache_dir, proxy=proxy)
    except _UNAVAILABLE:
        items = {}
    ids = profile.get("ascension")
    if isinstance(ids, dict) and not ids.keys() <= items.keys():
        try:
            extra = _calculator_items(profile, cache_dir, proxy)
            if extra.keys() == ids.keys() and all(
                    extra[k]["name"] == items[k]["name"] for k in extra.keys() & items.keys()):
                items = extra | items
        except _BAD_ROW:
            pass
    return items


def _sr_point(profile: dict, nodes: dict, position: int) -> dict:
    key, = (k for k, n in nodes.items() if n["pointPosition"] == f"Point{position:02}")
    node = nodes[key]
    if str(node["id"]) != key or node["id"] // 1000 != profile["id"]:
        raise ValueError("行迹与角色不符")
    return node


def _same_servant_effect(node: dict) -> bool:
    """部分忆灵天赋附有同名、同图标的攻击说明，只有天赋节点本身有升级消耗。"""
    skills = node["skillList"].values()
    extra = [s for s in skills if s["type"] == "忆灵技"]
    if (node.get("pointType") != "Servant" or len(extra) != 1 or any(s.get("promote") for s in skills)
            or extra[0].get("attackType") != "Servant" or not extra[0].get("name") or not extra[0].get("icon")):
        return False
    return sum(s["type"] == "忆灵天赋" and s.get("name") == extra[0]["name"] and s.get("icon") == extra[0]["icon"]
               for s in skills) == 1


def _sr_skills(profile: dict, items: dict, positions: dict[int, str], end: int, icons: dict) -> Steps:
    result = {}
    traces = profile["traces"]
    for position, slot in positions.items():
        if position in (19, 20):
            nodes = traces["servantSkills"]["skills" if position == 19 else "talents"]
        else:
            nodes = traces["mainSkills"]
        node = _sr_point(profile, nodes, position)
        skills = node["skillList"].values()
        labels = {s["type"] for s in skills}
        expected = "普攻" if slot == "普通攻击" else slot
        # 姬子·启行的天赋带有多条助战技说明，只按本节点唯一的逐级费用计算一次。
        if (position == 4 and slot == "天赋" and labels == {"天赋", "助战技"}
                and node.get("pointType", "Skill") == "Skill" and not any(s.get("promote") for s in skills)):
            labels.remove("助战技")
        if (position == 20 and slot == "忆灵天赋" and labels == {"忆灵技", "忆灵天赋"}
                and _same_servant_effect(node)):
            labels.remove("忆灵技")
        if node["maxLevel"] != end or labels != {expected}:
            return {}
        rows = []
        for level in range(2, end + 1):
            row = _yatta_row(node["promote"][str(level)]["costItems"], items, icons, gi=False)
            count = 2 if level == 2 and end == 10 else 3
            if end == 10 and position != 22 and level >= 8:
                # 四星和开拓者的 9 级不额外消耗命运的足迹。欢愉技不套主技能规则。
                reduced = profile["rank"] == 4 or profile["name"] == "开拓者"
                count = 3 if level == 9 and reduced else 4
            if len(row) != count:
                return {}
            rows.append(row)
        result[slot] = rows
    return result


def _sr_nodes(profile: dict, items: dict, icons: dict) -> Steps:
    result = {}
    for label, kind, positions in (("额外能力", "Special", range(6, 9)), ("属性加成", "Attribute", range(9, 19))):
        total: Counter[str] = Counter()
        for position in positions:
            node = _sr_point(profile, profile["traces"]["subSkills"], position)
            row = _yatta_row(node["promote"]["1"]["costItems"], items, icons, gi=False)
            count = {7: 4, 8: 4, 9: 2}.get(position, 3)
            if node["pointType"] != kind or node["maxLevel"] != 1 or len(row) != count:
                return {}
            total.update(row)
        result[label] = [dict(total)]
    return result


def _parse(icons: dict, parser, *args) -> Steps:
    """源结构变化时只放弃当前组，其余来源和用途仍可独立核对。"""
    try:
        found = {}
        rows = parser(*args, found)
        if rows:
            icons.update(found)
        return rows
    except _BAD_ROW:
        return {}


def _resolve(entry: CatalogEntry, group: Group, profile: dict, differences: list[dict],
             cache_dir: Path, proxy: str | None, verification: dict, items: dict) -> str:
    """只在两份完整逐级表相互矛盾时，针对已开放的当前角色请求额外证据。"""
    method = "calculator"
    try:
        if group.key == "ascension_80" and any(
                d["wiki"]["信用点"] != d["yatta"]["信用点"] for d in differences):
            from .hsr.promotions import verify_credits
            method = "StarRailRes"
            costs = verify_credits(entry, profile, differences, cache_dir=cache_dir, proxy=proxy)
        elif group.key == "ascension_80":
            from .hsr.calculator import verify_costs
            costs = verify_costs(entry, profile, differences, items=items, proxy=proxy)
        else:
            from .genshin.calculator import verify_costs
            costs = verify_costs(entry, profile, differences, proxy=proxy)
        winner = confirmed_source(group, differences, method, costs)
        if winner:
            verification[group.key] = {"entry_id": entry.entry_id, "avatar_id": entry.raw["avatar_id"],
                                       "method": method, "costs": costs}
        return winner
    except _CHECK_ERRORS as exc:
        print(f"[WARN] {entry.name}的{group.title}来源复核失败，暂缓本组：{type(exc).__name__}")
        return ""


def build_materials(game_id: str, profile: dict, page: dict, *, cache_dir: Path, proxy: str | None = None,
                    checks: dict | None = None, entry: CatalogEntry | None = None,
                    verification: dict | None = None) -> dict:
    """输入为适配器已按目录核验身份和形态的 Yatta 与国服角色详情。"""
    gi = game_id == "genshin"
    ascension = "ascension_90" if gi else "ascension_80"
    official_icons, icons = {}, {}
    domestic = {ascension: _parse(official_icons, _official_ascension, game_id, page)}
    groups, items = {}, {}
    if gi:
        domestic["skill_upgrade"] = _parse(official_icons, _official_talents, page)
        groups[ascension] = _parse(icons, _gi_ascension, profile)
        groups["skill_upgrade"] = _parse(icons, _gi_talents, profile)
        official_icons.setdefault("摩拉", _MORA_URL)
    elif game_id == "hsr" and profile:
        items = _sr_items(profile, cache_dir, proxy)
        if not items and not domestic[ascension]:
            raise ValueError("星铁材料词典和国服晋阶资料均不可用")
        groups[ascension] = _parse(icons, _sr_ascension, profile, items)
        groups["basic_upgrade"] = _parse(icons, _sr_skills, profile, items, {1: "普通攻击"}, 6)
        groups["skill_upgrade"] = _parse(icons, _sr_skills, profile, items, dict(enumerate(HSR_SKILLS, 2)), 10)
        groups["trace_nodes"] = _parse(icons, _sr_nodes, profile, items)
        path = ((profile.get("types") or {}).get("pathType") or {}).get("name")
        if path == "记忆":
            groups["memosprite_upgrade"] = _parse(icons, _sr_skills, profile, items, {19: "忆灵技", 20: "忆灵天赋"}, 6)
        if path == "欢愉":
            groups["elation_upgrade"] = _parse(icons, _sr_skills, profile, items, {22: "欢愉技"}, 10)

    materials = {}
    for group in GROUPS[game_id]:
        key = group.key
        local, source = domestic.get(key), groups.get(key)
        if local and source and checks is not None:
            # 仅双源完整时记录对照。空列表表示每一级相符，缺键表示本次无法双源核对。
            checks[key] = [
                {"slot": slot, "target": target, "wiki": wiki, "yatta": other}
                for slot in local
                for target, (wiki, other) in enumerate(zip(local[slot], source[slot], strict=True), group.start + 1)
                if wiki != other
            ]
        rows = local or source
        if local and source and local != source:
            if (entry is None or entry.is_preview is not False or checks is None or verification is None):
                continue
            winner = _resolve(entry, group, profile, checks[key], cache_dir, proxy, verification, items)
            if not winner:
                continue
            rows = source if winner == "yatta" else local
            proof = verification[key]
            proof["fingerprint"] = comparison_fingerprint(group, checks[key], rows, proof)
        if not rows:
            continue
        totals: Counter[str] = Counter()
        for steps in rows.values():
            for row in steps:
                totals.update(row)
        summary = []
        for name, count in totals.items():
            main, backup = official_icons.get(name, ""), icons.get(name, "")
            item = {"name": name, "count": count, "icon_url": main or backup}
            if main and backup and main != backup:
                item["icon_fallback_url"] = backup
            summary.append(item)
        if checked_steps(group, summary, rows):
            materials[key] = summary
            materials.setdefault("steps", {})[key] = rows
    return materials
