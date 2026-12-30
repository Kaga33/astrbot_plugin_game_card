"""米游社开拓者笔记的角色信息、行迹、星魂。补充来源采用相同角色游戏编号。"""
from __future__ import annotations

import re

from ...models import CatalogEntry
from ..hoyo_profile import (
    SR_ASSETS,
    append_node,
    base_stats,
    component,
    dossier,
    first_image,
    plain,
    trace_groups,
)
from ..hoyo_quality import HSR_VERSION_MARKER

_SKILL_SLOTS = {"普攻", "战技", "终结技", "天赋", "秘技", "欢愉技", "忆灵技", "忆灵天赋"}
_PATHS = {"毁灭": "Destruction", "巡猎": "Hunt", "智识": "Erudition", "同谐": "Harmony", "虚无": "Nihility",
          "存护": "Preservation", "丰饶": "Abundance", "记忆": "Remembrance", "欢愉": "Elation"}
_DAMAGE = {"风": "Wind", "冰": "Ice", "雷": "Thunder", "火": "Fire", "量子": "Quantum",
           "虚数": "Imaginary", "物理": "Physical"}


def _icon(icon: str) -> str:
    return f"{SR_ASSETS}skill/{icon}.png" if icon and re.fullmatch(r"SkillIcon_\w+", icon) else ""


def _scaling(source: dict) -> str:
    """只代入星魂给出的独立常数；技能随等级变化的数组不套用。"""
    params = source.get("params") or []

    def replace(match):
        idx = int(match[1]) - 1
        if not isinstance(params, list) or not 0 <= idx < len(params) or type(params[idx]) not in (int, float):
            return match[0]
        return f"{params[idx] * (100 if match[2] else 1):g}{match[2]}"

    return plain(re.sub(r"#(\d+)\[(?:i|f\d*)\](%?)", replace, source.get("description") or ""))


def _trace_version(graph: dict) -> bool | None:
    """普通旧页可不带开关。有强化表却缺明确开关时，不能猜当前版本。"""
    flag = graph.get("isEnhanced")
    if type(flag) is bool:
        return flag
    return None if "isEnhanced" in graph or graph.get("pointsEnhanced") else False


def _effect(text: str, enhanced: bool | None) -> str:
    """未改动的说明沿用原文，分版说明只取唯一匹配的一段。"""
    parts = HSR_VERSION_MARKER.split(text)
    if len(parts) == 1:
        return text
    target = "后" if enhanced else "前"
    values = [value for key, value in zip(parts[1::2], parts[2::2]) if key == target]
    return plain(values[0]) if type(enhanced) is bool and len(values) == 1 else ""


def _nodes(page: dict, profile: dict) -> tuple[list, dict]:
    nodes, special = {}, {}
    graph = component(page, "trace_graph")
    versioned = set()
    html = component(page, "character_rich", "角色星魂").get("richText") or ""
    rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.S)
    for row, following in zip(rows, rows[1:]):
        match = re.fullmatch(r"【([1-6]|奇缘星魂)】\s*(.+)", plain(row))
        if not match or re.search(r"【(?:[1-6]|奇缘星魂)】", plain(following)):
            continue
        text = plain(following)
        desc = _effect(text, graph.get("isEnhanced"))
        if match[1] == "奇缘星魂":
            special = {"title": match[2], "summary": desc, "icon_url": first_image(row)}
        else:
            if HSR_VERSION_MARKER.search(text):
                versioned.add(int(match[1]))
            append_node(nodes, int(match[1]), match[2], desc, first_image(row))
    # 同名同阶不能证明已强化。社区表没有版本信息，不能补有分版的星魂或已强化角色的缺行。
    if _trace_version(graph) is False:
        for node in (profile.get("eidolons") or {}).values():
            rank = node.get("rank")
            if type(rank) is int and rank not in versioned:
                desc = _effect(_scaling(node), None)
                append_node(nodes, rank, plain(node.get("name")), desc, _icon(node.get("icon")))
    return [nodes[key] for key in sorted(nodes)], special


def _skills(page: dict, profile: dict) -> dict:
    active, extra = {}, []
    graph = component(page, "trace_graph")
    enhanced = _trace_version(graph)
    if enhanced is None:
        return {"priority": [], "passives": []}
    points = graph.get("pointsEnhanced" if enhanced else "points") or []
    versioned = set()
    for point in points:
        slot, name = plain(point.get("tag")), plain(point.get("name"))
        parts = point.get("subList") or []
        if not name:
            name = "/".join(dict.fromkeys(filter(None, (plain(s.get("subTitle")) for s in parts))))
        if not name:
            continue
        texts = [plain(s.get("subDesc")) for s in parts]
        if any(HSR_VERSION_MARKER.search(text) for text in texts):
            versioned.add(slot)
        summaries = [_effect(text, graph.get("isEnhanced")) for text in texts]
        item = {"slot": slot, "name": name, "icon_url": point.get("icon"),
                "summary": " ".join(filter(None, summaries))}
        if slot in _SKILL_SLOTS:
            active.setdefault(slot, item)
        elif slot == "额外能力":
            extra.append(item)
    # 已注明强化的角色只展示官方同一版说明，不能拿旧版同名技能填补空白。
    if enhanced:
        return {"priority": list(active.values()), "passives": extra, "enhanced": True}
    for group in trace_groups(profile):
        for node in group.values():
            variants = {}
            for skill in (node.get("skillList") or {}).values():
                name, slot = plain(skill.get("name")), plain(skill.get("type"))
                if slot not in _SKILL_SLOTS or slot in versioned or not name:
                    continue
                variants.setdefault(slot, {})[name] = skill
            for slot, names in variants.items():
                row = active.setdefault(slot, {"slot": slot, "name": "/".join(names)})
                match = [names[n] for n in row["name"].split("/") if n in names]
                if match:
                    row["icon_url"] = row.get("icon_url") or _icon(match[0].get("icon"))
                    row["summary"] = row.get("summary") or " ".join(filter(None, (
                        _effect(plain(skill.get("descriptionSimple")), None) for skill in match)))
    return {"priority": list(active.values()), "passives": extra}


def parse_profile(entry: CatalogEntry, page: dict, profile: dict) -> dict:
    info = ((page.get("rpg_new_tmp_content") or {}).get("base") or {}).get("userInfo") or {}
    tags = {r.get("rightKey"): plain(r.get("rightValue"))
            for r in component(page, "character_info").get("list") or []}
    bond = profile.get("fetter") or {}
    path = entry.raw["path"]
    ch = dossier(entry, profile)
    eidolons, special = _nodes(page, profile)
    ch.update(path=path, faction=tags.get("阵营") or plain(bond.get("faction")),
              role=tags.get("定位"), cv=plain((bond.get("cv") or {}).get("CV_CN")),
              description=plain(bond.get("description") or component(page, "character_story").get("detail"),
                                game="hsr", owner=entry.name),
              eidolons=eidolons, special_eidolon=special, portrait_stand_url=info.get("figurePath"),
              portrait_fallback_url=f"{SR_ASSETS}avatar/large/{entry.raw['avatar_id']}.png",
              element_icon_url=f"{SR_ASSETS}attribute/IconAttribute{_DAMAGE[entry.element]}.png"
              if entry.element in _DAMAGE else "",
              class_icon_url="https://raw.githubusercontent.com/Mar-7th/StarRailRes/master/icon/path/"
                             + _PATHS[path] + ".png" if path in _PATHS else "")
    return {"character": ch, "skills": _skills(page, profile), "base_stats": base_stats(page, 80)}
