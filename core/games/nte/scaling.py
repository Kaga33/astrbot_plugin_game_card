"""异环信息站的觉醒专属倍率列。只读静态表格，不执行站点脚本。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class ScalingRule:
    widget: str
    column: str
    phrase: str
    at_level_10: str
    without_table: str


# 按角色 ID、节点 ID、简中键共同识别。安魂曲的 star6 文案实际属于 Effect1。
# 此处不能用普通技能的伤害倍率代填觉醒后、额外攻击或共鸣的倍率。
RULES = {
    ("1004", "Effect1", "Lacrimosa_SkillDes.GA_Lacrimosa_star6_des"): ScalingRule(
        "RequiemMelee", "觉醒1对「噩梦」的伤害提升", "当前技能等级下提升至{0}%",
        "普通攻击10级时提升至{}%", "提升后的倍率随技能等级变化，具体数值以游戏内为准",
    ),
    ("1010", "Effect3", "Nanally_SkillDes.GA_Nanally_star3_des"): ScalingRule(
        "NanallyMelee", "觉醒3追加攻击倍率", "造成{0}%*攻击力的",
        "普通攻击10级时造成相当于攻击力{}%的", "造成基于攻击力的",
    ),
    ("1072", "Effect4", "Linko_Skilldes.GA_Linko_star4_des"): ScalingRule(
        "LinkoUltraSkill", "觉醒4造成的额外范围伤害倍率", "当前「极轨终结：超负荷共鸣」技能等级下的倍率为{0}%",
        "「极轨终结：超负荷共鸣」10级时倍率为{}%", "倍率随「极轨终结：超负荷共鸣」等级变化，具体数值以游戏内为准",
    ),
    ("1074", "Effect5", "Exe_SkillDes.GA_Exe_star5_des"): ScalingRule(
        "ExeMelee", "觉醒5「数字残像」的额外伤害倍率", "造成等同于{0}%*攻击力的",
        "普通攻击10级时造成相当于攻击力{}%的", "造成基于攻击力的",
    ),
    ("1090", "resonance_6", "Elyms_SkillDes.GA_Elyms_starExtra2_des"): ScalingRule(
        "ElymsSkill", "六次觉醒后变轨技能：对你说再见单层提升倍率",
        "当前「变轨技能：沉入电子梦」技能等级下的倍率为{0}%*「错视幻觉」消耗层数",
        "「变轨技能：沉入电子梦」10级时倍率为{}% ×「错视幻觉」消耗层数",
        "倍率为每层倍率 ×「错视幻觉」消耗层数。每层倍率随「变轨技能：沉入电子梦」等级变化，具体数值以游戏内为准",
    ),
}


def station_rate(html: str, name: str, node: str, title: str, rule: ScalingRule) -> str:
    """只认同一角色、同名同阶且明确标注的技能表。返回 10 级百分数数值。"""
    if not name or not title or not re.fullmatch(r"Effect[1-6]|resonance_[36]", node):
        return ""
    level = int(node[-1])
    label = f"{level}次觉醒后额外获得：<br />" if node.startswith("resonance") else f"觉醒{level}："
    if (f"<title>{name} - 异环信息站</title>" not in html
            or f'"wgPageName":"{name}"' not in html
            or f"<td>{label}{title}</td>" not in html):
        return ""
    scripts = [s for s in re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S)
               if f"var widgetId = '{rule.widget}';" in s]
    if len(scripts) != 1:
        return ""
    tables = re.findall(
        r"var HEADERS\s*=\s*(\[[^\]]+\]);\s*var ROWS\s*=\s*(\[[\d.,\[\]\s]+\]);"
        r"\s*var LEVELS\s*=\s*(\[[\d,\s]+\]);", scripts[0],
    )
    if len(tables) != 1:
        return ""
    headers, values, levels = tables[0]
    try:
        columns = json.loads(headers.replace("'", '"'))
        rows = json.loads(values)
        ranks = json.loads(levels)
        if (columns.count(rule.column) != 1 or ranks != list(range(1, 12)) or len(rows) != len(ranks)
                or any(not isinstance(row, list) or len(row) != len(columns) for row in rows)):
            return ""
        column = columns.index(rule.column)
        rates = [row[column] for row in rows]
        if any(type(r) not in (int, float) or not isfinite(r) or r <= 0 for r in rates) or rates != sorted(rates):
            return ""
        pct = rates[ranks.index(10)] * 100
        if not 0.001 <= pct < 1_000_000:
            return ""
        return f"{pct:.3f}".rstrip("0").rstrip(".")
    except (ValueError, OverflowError, RecursionError):
        return ""
