"""观测枢档案、天赋及命之座，按同一游戏编号补全透明立绘和缺项。"""
from __future__ import annotations

import re

from ...aliases import normalize_key
from ...models import CatalogEntry
from ..hoyo_profile import (
    GI_ASSETS, append_node, attrs, base_stats, component, components, dossier, first_image, plain,
)

_BADGES = {"雷": "Electric", "冰": "Ice", "水": "Water", "火": "Fire", "风": "Wind", "岩": "Rock", "草": "Grass"}
_WEAPONS = {"单手剑": "Sword", "双手剑": "Claymore", "法器": "Catalyst", "长柄武器": "Pole", "弓": "Bow"}
_SLOTS = ("普通攻击", "元素战技", "元素爆发")


def _asset(token: str) -> str:
    return f"{GI_ASSETS}{token}.png" if token and re.fullmatch(r"[A-Za-z0-9_]+", token) else ""


def _nodes(entry: CatalogEntry, page: dict, profile: dict) -> list:
    nodes = {}
    official = entry.raw.get("talents") or []
    by_name = {normalize_key(v.get("name")): (n, v) for n, v in enumerate(official, 1)}
    if len(official) != 6 or len(by_name) != 6:
        by_name.clear()
    for group in components(page, "multi_table", "命之座"):
        for table in group.get("tables") or []:
            rows = table.get("row") or []
            for n, cells in enumerate(rows, 1):
                if not isinstance(cells, list) or len(cells) != 2:
                    continue
                title = re.sub(r"^【?[1-6]】?[.、\s]+", "", plain(cells[0]))
                idx, record = by_name.get(normalize_key(title), (n if not by_name and len(rows) == 6 else 0, {}))
                append_node(nodes, idx, title, plain(cells[1]), first_image(cells[0]) or record.get("icon"))
    for key, node in (profile.get("constellation") or {}).items():
        if not key.isdigit() or node.get("id") != int(key):
            continue
        title = plain(node.get("name"))
        number = int(key) + 1
        if by_name and by_name.get(normalize_key(title), (None,))[0] != number:
            continue
        append_node(nodes, number, title, plain(node.get("description")), _asset(node.get("icon")))
    return [nodes[idx] for idx in sorted(nodes)]


def _skills(entry: CatalogEntry, page: dict, profile: dict) -> dict:
    # 角色的战斗天赋可能另有冲刺等额外条目。按游戏槽位和实际标题核验。
    active = {}
    extra = []
    known = {r["pos_name"]: r for r in entry.raw.get("skill_list") or [] if r.get("pos_name") in _SLOTS}

    def skill_key(slot, name):
        if slot == "普通攻击":
            name = re.sub(r"^普通攻击[·•：:]", "", name or "")
        return normalize_key(name)

    for item in component(page, "role_talent").get("list") or []:
        tab = plain(item.get("tab_name"))
        slot = re.sub(r"^天赋\d+\s*", "", tab).strip("（）() ")
        name = plain(item.get("title"))
        if not name:
            continue
        row = {"slot": slot, "name": name, "summary": plain(item.get("desc")), "icon_url": item.get("icon")}
        if slot in _SLOTS:
            if slot not in known or skill_key(slot, name) == skill_key(slot, known[slot].get("name")):
                active.setdefault(slot, row)
        elif slot and not re.fullmatch(r"天赋\d+", slot):
            extra.append(row)
    talents = {v.get("skillId"): v for v in (profile.get("talent") or {}).values() if v.get("name")}
    for slot, record in known.items():
        name = plain(record.get("name"))
        if not name:
            continue
        secondary = talents.get(record.get("id"), {})
        if skill_key(slot, secondary.get("name")) != skill_key(slot, name):
            secondary = {}
        row = active.setdefault(slot, {"slot": slot, "name": name})
        row["summary"] = row.get("summary") or plain(secondary.get("description"))
        row["icon_url"] = row.get("icon_url") or record.get("icon") or _asset(secondary.get("icon"))
    return {"priority": [active[s] for s in _SLOTS if s in active], "passives": extra}


def parse_profile(entry: CatalogEntry, page: dict, profile: dict) -> dict:
    info = component(page, "role_base_info")
    tags = attrs(info.get("attr") or [])
    bond = profile.get("fetter") or {}
    ch = dossier(entry, profile)
    element, weapon = _BADGES.get(entry.element), entry.raw.get("weapon_type")
    icon = str(profile.get("icon") or "")
    token = icon.removeprefix("UI_AvatarIcon_") if icon.startswith("UI_AvatarIcon_") else ""
    ch.update(weapon_type=weapon, title=tags.get("称号") or plain(bond.get("title")),
              birthday=tags.get("生日"), constellation=tags.get("命之座") or plain(bond.get("constellation")),
              faction=tags.get("所属") or plain(bond.get("native")), role=tags.get("定位"),
              cv=plain((bond.get("cv") or {}).get("CHS")),
              description=plain(bond.get("detail"), game="genshin", owner=entry.name),
              constellations=_nodes(entry, page, profile),
              portrait_stand_url=_asset(f"UI_Gacha_AvatarImg_{token}") if token else "",
              portrait_fallback_url=info.get("avatar_m"),
              element_icon_url=_asset(f"UI_Buff_Element_{element}") if element else "",
              weapon_type_icon_url=_asset("UI_GachaTypeIcon_" + _WEAPONS[weapon]) if weapon in _WEAPONS else "")
    return {"character": ch, "skills": _skills(entry, page, profile), "base_stats": base_stats(page, 90)}
