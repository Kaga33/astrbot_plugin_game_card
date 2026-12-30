"""异环历史面板的展示修复和迁移校验。旧词条只留作记录，不参与新版推荐。"""
from __future__ import annotations

import re
from copy import deepcopy

from ...quality import evaluate_card_quality


def mixed_targets(card: dict) -> bool:
    """旧解析器把不同弧盘的同名面板目标合在一起，且没有保留对应弧盘。"""
    if (card.get("meta") or {}).get("overrides_applied"):
        return False
    values = {}
    for row in (card.get("graduation_stats") or {}).get("items") or []:
        if isinstance(row, dict) and isinstance(row.get("label"), str) and not row.get("sub"):
            if values.setdefault(row["label"], row.get("value")) != row.get("value"):
                return True
    return False


def legacy_threshold(row: dict) -> str:
    """只识别旧版将面板目标与下一行英文计算明细连写的格式。"""
    if not isinstance(row, dict) or row.get("sub") != "毕业参考面板":
        return ""
    hit = re.fullmatch(
        r"(\d+(?:,\d{3})*(?:\.\d+)?%?(?:\s*-\s*\d+(?:\.\d+)?%)?\+)"
        r"\s+\d+(?:\.\d+)?%?\+?\s+(?:Base(?: Attack| Crit)?|Cartridge (?:Sub|Set Bonus))"
        r"(?:\s+\+[ A-Za-z0-9%+.]*)?",
        str(row.get("value") or ""),
    )
    return hit[1] if hit else ""


def retired_stats(old: dict | None, new: dict) -> dict:
    """只迁移同一角色、同一来源明确撤下的旧版词条，不能将抓取失败当成撤下。"""
    if not old:
        return {}
    before, after = old.get("meta") or {}, new.get("meta") or {}
    previous, current = old.get("character") or {}, new.get("character") or {}
    original, fresh = old.get("cartridges") or {}, new.get("cartridges") or {}
    if (not all(isinstance(v, dict) for v in (before, after, previous, current, original, fresh))
            or before.get("overrides_applied") or after.get("overrides_applied")
            or before.get("game_id") != "nte" or after.get("game_id") != "nte"
            or not str(before.get("entry_id")).startswith("prydwen:")
            or before.get("entry_id") != after.get("entry_id")
            or any(not previous.get(k) or previous[k] != current.get(k)
                   for k in ("name", "element", "rarity_grade", "arc_compat"))
            or after.get("profile_name") != current.get("name")):
        return {}
    if before.get("schema_version") == 2 and isinstance(original.get("legacy_stats"), dict):
        return deepcopy(original["legacy_stats"])
    if (before.get("schema_version") != 1 or after.get("schema_version") != 2
            or not after.get("prydwen_stats_empty") or after.get("degraded") or after.get("guide_pending")
            or fresh.get("main_stats") or fresh.get("sub_stats") or not fresh.get("sets")
            or not original.get("main_stats") or not before.get("fetched_at")
            or evaluate_card_quality("nte", old) != ["english_leak:graduation_value"]):
        return {}
    # 旧版可能自动填排序，也可能丢失并列关系。已确认污染的毕业面板必须得到同项修正。
    rows = (old.get("graduation_stats") or {}).get("items") or []
    targets = {r.get("label") for r in rows if isinstance(r, dict) and r.get("value")}
    corrected = {r.get("label") for r in (new.get("graduation_stats") or {}).get("items") or []
                 if isinstance(r, dict) and r.get("value") and "基础面板" not in str(r.get("sub"))}
    if not any(map(legacy_threshold, rows)) or not targets <= corrected:
        return {}
    return {"fetched_at": before["fetched_at"], "main_stats": deepcopy(original["main_stats"]),
            "sub_stats": deepcopy(original.get("sub_stats") or [])}
