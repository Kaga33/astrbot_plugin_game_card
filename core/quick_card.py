"""只读速查。所有输出共用同一份经适配器检查的单角色快照。"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from .aliases import normalize_key
from .help_card import load_game_icon_data_uri, render_panel
from .quality import is_name_index, valid_team_members
from .renderer import create_jinja_env

MODES = {"状态", "文字", "简", "配装", "配队", "手法"}
LABELS = {
    "weapons": "武器", "w_engines": "音擎", "arcs": "弧盘", "arc_recommendation": "弧盘",
    "echoes": "声骸", "main_echoes": "主声骸", "drive_discs": "驱动盘", "gear": "装备",
    "cartridges": "卡带", "cartridge_set": "卡带套装", "teams": "配队", "full_team": "完整配队",
    "skills": "技能加点", "skill_priority": "技能加点", "materials": "材料", "mindscapes": "影画",
    "resonance_chains": "共鸣链", "comparison": "对比测算", "invalid_team_members": "队员身份",
    "unverified_recommendations": "推荐来源", "guide_pending": "攻略核验",
}
BUILDS = {
    "zzz": ("w_engines", "drive_discs"), "nte": ("arcs", "cartridges"),
    "endfield": ("weapons", "gear"), "wuthering_waves": ("weapons", "echoes"),
}


def parse_mode(query: str) -> tuple[str, str]:
    parts = query.split(None, 1)
    if parts and parts[0].lower() in {"status", "状态"}:
        return "状态", parts[1] if len(parts) == 2 else ""
    if parts and parts[0] == "配队":
        return "配队", parts[1] if len(parts) == 2 else ""
    tail = query.rsplit(None, 1)
    if len(tail) == 2 and tail[1] in MODES:
        return tail[1], tail[0]
    return "", query


def _text(value, limit=120):
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _names(items, count=3):
    return " / ".join([_text(i.get("name"), 36) for i in items or []
                       if isinstance(i, dict) and _text(i.get("name"))][:count])


def _equipment(game, data):
    if game not in BUILDS:
        return
    weapon, equipment = BUILDS[game]
    yield LABELS[weapon], _names((data.get(weapon) or {}).get("items"))
    gear = data.get(equipment) or {}
    if equipment == "drive_discs":
        yield "四件套", _names(gear.get("four_pc"))
        yield "两件套", _names(gear.get("two_pc"))
    else:
        yield LABELS[equipment], _names(gear.get("sets"))
    if equipment == "echoes":
        yield "COST", _text(gear.get("cost_plan"))
    for label, key in (("主词条", "main_stats"), ("副词条", "sub_stats"), ("属性", "stat_focus")):
        values = gear.get(key) or []
        if isinstance(values, str):
            values = [values]
        stats = []
        for row in values[:6]:
            if isinstance(row, dict):
                slot = row.get("cost") or row.get("slot") or ""
                row = f"{slot} {row['stat']}" if row.get("stat") else ""
            if _text(row):
                stats.append(_text(row, 45))
        yield label, " / ".join(stats)


@dataclass
class Summary:
    game: str
    name: str
    state: str
    stamp: str
    rows: list[tuple[str, str]]

    def text(self):
        return "\n".join([f"{self.game} · {self.name}｜{self.state}",
                          *(f"{k}　{v}" for k, v in self.rows), self.stamp]).strip()


def summarize(adapter, data, mode, exclude="") -> Summary:
    name = data["character"]["name"]
    meta = data.get("meta") or {}
    guide = meta.get("cn_guide") or {}
    stamp = []
    if guide.get("version"):
        stamp.append("国服 " + _text(guide["version"]))
    if guide.get("checked"):
        stamp.append("核验 " + _text(guide["checked"])[:10])
    elif meta.get("fetched_at"):
        stamp.append("采集 " + _text(meta["fetched_at"])[:10])
    result = Summary(adapter.display_name, name, "仅有姓名索引", " · ".join(stamp), [])
    hint = ("补齐资料", f"/card {adapter.display_name} {name}")
    if is_name_index(data):
        result.rows.append(hint)
        return result
    check = adapter.check_guide_readiness(data)
    review = adapter.needs_recommendation_review(data)
    result.state = "待复核" if review else "攻略就绪" if check.ready else "资料待补齐"
    if mode == "状态" or review:
        gaps = dict.fromkeys(LABELS.get(k, "资料质量") for k in check.missing_fields)
        if review:
            gaps["推荐来源"] = None
        if gaps:
            result.rows.extend([("待补齐或复核", "、".join(gaps)), hint])
        return result
    rows = []
    if mode in {"简", "文字", "配装"}:
        rows.extend(_equipment(adapter.game_id, data))
    if mode in {"简", "文字", "手法"}:
        skills = data.get("skills") or {}
        rows.append(("技能加点", _text(skills.get("priority_text"))))
        if mode != "简":
            rows.append(("输出手法", _text(skills.get("rotation"), 350)))
    if mode in {"简", "文字", "配队"}:
        teams = (data.get("teams") or {}).get("items") or []
        if exclude and not any(
            normalize_key(m["name"]) == normalize_key(exclude)
            for t in teams if valid_team_members(name, t.get("members")) for m in t["members"]
        ):
            result.rows.append(("配队", f"未在已收录队伍中找到「{exclude}」，请核对队员全名。"))
            return result
        for team in teams:
            members = team.get("members")
            if not valid_team_members(name, members) or (adapter.game_id == "zzz" and len(members) != 3):
                continue
            if exclude and any(normalize_key(m["name"]) == normalize_key(exclude) for m in members):
                continue
            rows.append((_text(team.get("tag"), 16) or "配队", _names(members, 4)))
            if mode == "配队":
                rows.append(("说明", _text(team.get("note"), 150)))
            if mode == "简":
                break
    result.rows = [(k, v) for k, v in rows if v][:12]
    if not result.rows:
        result.rows.append(("配队", "暂无符合条件的已收录队伍") if exclude else ("提示", "本地暂无此项推荐"))
    return result


def quick_html(summary: Summary, game_id: str) -> str:
    encoded = load_game_icon_data_uri(game_id, summary.game, icon_filename=f"{game_id}.png")
    return create_jinja_env().get_template("quick.html").render(card=summary, icon=encoded)


def render_quick(html: str, cache: Path) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / (hashlib.sha256(html.encode()).hexdigest() + ".png")
    if target.is_file() and not target.is_symlink() and target.stat().st_size:
        return target
    render_panel(html, target)
    try:
        older = (p for p in cache.glob("*.png") if p != target)
        for stale in sorted(older, key=lambda p: p.stat().st_mtime, reverse=True)[63:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass
    return target
