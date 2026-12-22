"""识别旧版终末地、异环自动填充的推荐。仅改变展示和核验，不改写原资料。"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from .quality import has_invalid_team_members, valid_team_members


# 旧下载器在没有来源排序时仍会依次补入这四项，并按排名写死等级。
_DEFAULTS = {
    "endfield": (3, ("终结技", "战技", "连携技", "普通攻击"), ("专精三", "Lv.9 / 专精", "Lv.8", "Lv.7")),
    "nte": (1, ("变轨技能", "极轨终结", "普通攻击", "援护技"), ("Lv.10", "Lv.9", "Lv.8", "Lv.7")),
}
_NTE_FALLBACK_SUMMARY = re.compile(
    r"解锁后可在配队中按需自选切换该觉醒效果。|(?:团队|单人)增益 \+\d+\.\d%|团队 \+\d+\.\d% · 单人 \+\d+\.\d%"
)


def unverified_recommendations(game_id: str, data: dict[str, Any]) -> bool:
    meta = data.get("meta") or {}
    return (game_id in _DEFAULTS and meta.get("schema_version") == _DEFAULTS[game_id][0]
            and not meta.get("overrides_applied"))


def replaces_default_order(game_id: str, old: dict, new: dict) -> bool:
    """只允许完整新技能资料移除能精确识别的旧默认顺序，保留其他排序的降级保护。"""
    if not unverified_recommendations(game_id, old):
        return False
    version, slots, levels = _DEFAULTS[game_id]
    meta = new.get("meta") or {}
    skills = old.get("skills") or {}
    rows = skills.get("priority") or []
    if (meta.get("schema_version") != version + 1 or meta.get("degraded") or meta.get("guide_pending")
            or skills.get("priority_text") != " > ".join(slots) or len(rows) != len(slots)):
        return False
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or (row.get("slot"), row.get("level_target"), row.get("rank")) != (
            slots[i], levels[i], i + 1
        ):
            return False
    current = (new.get("skills") or {}).get("priority") or []
    return len(current) == 4 and {
        row.get("slot") for row in current if isinstance(row, dict)
        and row.get("name") and row["name"] != row.get("slot")
    } == set(slots)


def verified_guide_view(game_id: str, data: dict[str, Any]) -> dict[str, Any]:
    """保留技能原名与节点正文，隐藏无法区分真实来源和旧版默认值的排名、等级与收益。"""
    legacy = unverified_recommendations(game_id, data)
    if not legacy and not has_invalid_team_members(data):
        return data
    view = deepcopy(data)
    view.setdefault("meta", {})["guide_pending"] = True
    ch = view.get("character") or {}
    teams = view.get("teams") or {}
    if teams.get("items"):
        teams["items"] = [
            t for t in teams["items"] if isinstance(t, dict)
            and ("members" not in t or valid_team_members(ch.get("name"), t["members"]))
        ]
    if not legacy:
        return view
    skills = view.get("skills") or {}
    skills["priority_text"] = ""
    for row in skills.get("priority") or []:
        if isinstance(row, dict):
            row.update(rank=None, level_target="")
    nodes, summary = (("awakenings", "awakening_summary") if game_id == "nte"
                      else ("potentials", "potential_summary"))
    ch[summary] = ""
    for node in ch.get(nodes) or []:
        if isinstance(node, dict):
            node.update(recommended=False, gain_badge="", gain_text="")
    if game_id == "nte":
        ch["awakenings"] = [
            n for n in ch.get("awakenings") or [] if isinstance(n, dict)
            and not _NTE_FALLBACK_SUMMARY.fullmatch(str(n.get("summary") or "").strip())
        ]
    return view
