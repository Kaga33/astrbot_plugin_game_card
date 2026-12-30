"""只读速查。所有输出共用同一份经适配器检查的单角色快照。"""
from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .aliases import normalize_key
from .games.hoyo_quality import SECTIONS, full_team, has_text, needs_team_review, rows as records, sourced
from .help_card import load_game_icon_data_uri, render_panel
from .lineups import hero_variants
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
    "team_context": "配队定位与示例命座",
    "images": "图片素材", "identity": "角色身份",
    "profile": "角色档案", "base_stats": "基础属性", "constellations": "命之座", "eidolons": "星魂",
    "artifacts": "圣遗物", "light_cones": "光锥", "relics": "隧洞遗器与位面饰品",
    "build_stats": "配装词条", "missing_materials": "材料", "profile_mismatch": "档案身份",
}
BUILDS = {
    "zzz": ("w_engines", "drive_discs"), "nte": ("arcs", "cartridges"),
    "endfield": ("weapons", "gear"), "wuthering_waves": ("weapons", "echoes"),
    **{game: (weapon, gear) for game, (_, weapon, gear) in SECTIONS.items()},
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


def _hoyo_items(items, limit, *, show_kind=False):
    results = []
    for item in records(items):
        name = _text(item.get("name"), 65)
        if not has_text(name):
            continue
        pieces = item.get("pieces")
        if type(pieces) is int and pieces in (2, 4):
            name += f" ×{pieces}"
        note = _text(item.get("kind" if show_kind else "note"), 24)
        results.append(f"{name}（{note}）" if has_text(note) else name)
    return " / ".join(results[:limit])


def _nodes(game, ch):
    key = SECTIONS[game][0]
    names = {}
    for node in records(ch.get(key)):
        n = node.get("node_num")
        if type(n) is int and 1 <= n <= 6:
            # 缺阶保留实际编号，重复编号的内容不作猜测。
            names[n] = "" if n in names else _text(node.get("title"), 40)
    counts = Counter(names.values())
    yield LABELS[key], " / ".join(f"{n}·{name}" for n, name in sorted(names.items())
                                  if has_text(name) and counts[name] == 1)
    if game == "hsr" and isinstance(ch.get("special_eidolon"), dict):
        yield "奇缘星魂", _text(ch["special_eidolon"].get("title"))


def _equipment(game, data, compact=False):
    if game not in BUILDS:
        return
    weapon, equipment = BUILDS[game]
    items = (data.get(weapon) or {}).get("items")
    if game in SECTIONS:
        yield "流派", _text((data.get("meta") or {}).get("build_role"))
        yield LABELS[weapon], _hoyo_items(items, 3 if compact else 6)
    else:
        yield LABELS[weapon], _names(items)
    gear = data.get(equipment) or {}
    if equipment == "drive_discs":
        yield "四件套", _names(gear.get("four_pc"))
        yield "两件套", _names(gear.get("two_pc"))
    elif equipment == "artifacts":
        yield "圣遗物", _hoyo_items(gear.get("sets"), 3, show_kind=True)
    elif equipment == "relics":
        for kind in ("隧洞遗器", "位面饰品"):
            sets = [item for item in records(gear.get("sets")) if item.get("kind") == kind]
            yield kind, _hoyo_items(sets, 2 if compact else 4)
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
                if game in SECTIONS and not (has_text(slot) and has_text(row.get("stat"))):
                    continue
                row = f"{slot} {row['stat']}" if row.get("stat") else ""
            if game in SECTIONS and not has_text(row):
                continue
            if _text(row):
                stats.append(_text(row, 100 if game in SECTIONS else 45))
        divider = " > " if game in SECTIONS and key == "sub_stats" else " / "
        yield label, divider.join(stats)


def _matches_member(name, excluded):
    """未指定性别的主角与同形态全名相匹配，不跨元素、命途或指定性别。"""
    names = {normalize_key(n) for n in (name, *hero_variants(name))}
    return any(normalize_key(n) in names for n in (excluded, *hero_variants(excluded)))


def _available_teams(game, name, data, previews):
    for team in records((data.get("teams") or {}).get("items")):
        members = team.get("members")
        if game in SECTIONS:
            if not full_team(game, name, members):
                continue
        elif not valid_team_members(name, members) or (game == "zzz" and len(members) != 3):
            continue
        if previews and any(normalize_key(n) in previews for m in members
                            for n in (m["name"], *hero_variants(m["name"]))):
            continue
        yield team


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


def summarize(adapter, data, mode, exclude="", *, previews: set[str] | None = None) -> Summary:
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
    team_review = needs_team_review(adapter.game_id, data)
    # 旧队伍丢了定位时，已核实的配装、技能等仍可单独速查。
    source_review = adapter.needs_recommendation_review(data) and not (team_review and sourced(meta))
    review = source_review or (adapter.game_id in SECTIONS and any(
        k.startswith(("english_leak:", "dirty_wiki_markup:", "profile_mismatch")) for k in check.missing_fields
    ))
    result.state = "待复核" if review or team_review else "攻略就绪" if check.ready else "资料待补齐"
    if mode == "状态" or review:
        gaps = dict.fromkeys(LABELS.get(k.split(":", 1)[0], "资料质量") for k in check.missing_fields)
        if source_review:
            gaps["推荐来源"] = None
        if gaps:
            result.rows.extend([("待补齐或复核", "、".join(gaps)), hint])
        return result
    rows = []
    if mode in {"简", "文字", "配装"}:
        rows.extend(_equipment(adapter.game_id, data, mode == "简"))
    if mode in {"简", "文字", "手法"}:
        skills = data.get("skills") or {}
        rows.append(("技能加点", _text(skills.get("priority_text"))))
        if mode != "简":
            rows.append(("输出手法", _text(skills.get("rotation"), 350)))
    if mode in {"简", "文字"} and adapter.game_id in SECTIONS:
        rows.extend(_nodes(adapter.game_id, data["character"]))
    if team_review:
        rows.extend([("配队", "队内定位与示例命座待复核"), hint])
    elif mode in {"简", "文字", "配队"}:
        teams = list(_available_teams(adapter.game_id, name, data, previews))
        if exclude and not any(_matches_member(m["name"], exclude) for t in teams for m in t["members"]):
            result.rows.append(("配队", f"未在已收录队伍中找到「{exclude}」，请核对队员全名。"))
            return result
        for team in teams:
            members = team["members"]
            if exclude and any(_matches_member(m["name"], exclude) for m in members):
                continue
            tag = _text(team.get("tag"), 16)
            roster = _names(members, 4)
            note = _text(team.get("note"), 150)
            if adapter.game_id == "genshin" and mode == "简" and tag.startswith(f"{name} · "):
                # 简卡的左列较窄，避免把“副输出”等定位拆成两行。
                rows.append(("队内定位", tag))
                tag = ""
            # 文字模式最多十二行，说明跟随该队，避免最后一支被截去命座条件。
            if adapter.game_id == "genshin" and mode == "文字" and has_text(note):
                roster += "\n" + note
            rows.append((tag or "配队", roster))
            if mode == "配队" or (adapter.game_id == "genshin" and mode == "简"):
                rows.append(("说明", note))
            if mode == "简":
                break
    result.rows = [(k, v) for k, v in rows if v and (adapter.game_id not in SECTIONS or has_text(v))][:12]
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
