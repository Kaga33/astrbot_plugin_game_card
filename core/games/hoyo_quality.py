"""米哈游两款新游戏的结构检查，查卡、攻略投递与旧卡保护共用。"""
from __future__ import annotations

import re

from ..material_steps import incomplete_groups
from ..quality import character_slot, detect_english_leak, valid_team_members
from .hoyo_profile import BASE_KEYS, has_markup, plain

# 档案节点、武器、套装。保持各游戏意图明确，速查和长图沿用相同字段。
SECTIONS = {"genshin": ("constellations", "weapons", "artifacts"),
            "hsr": ("eidolons", "light_cones", "relics")}
_SKILLS = {"genshin": {"普通攻击", "元素战技", "元素爆发"}, "hsr": {"普攻", "战技", "终结技", "天赋"}}
_STATS = {"genshin": {"时之沙", "空之杯", "理之冠"}, "hsr": {"躯干", "脚部", "位面球", "连结绳"}}
_PATH_SKILLS = {"记忆": {"忆灵技", "忆灵天赋"}, "欢愉": {"欢愉技"}}
HSR_VERSION_MARKER = re.compile(r"【(?:加强|强化)(前|后)】\s*[:：]?\s*")
GENSHIN_TEAM_ROLES = {"Main DPS": "主输出", "Sub DPS": "副输出", "Support": "辅助"}


def rows(values) -> list[dict]:
    return [r for r in values if isinstance(r, dict)] if isinstance(values, list) else []


def has_text(value) -> bool:
    return (isinstance(value, str) and value.strip() not in ("", "-", "—", "暂无", "未知", "待补充", "???")
            and not re.fullmatch(r"(?:命之座|星魂)?\s*[1-6]\s*[命魂]?", value.strip()))


def sourced(meta: dict) -> bool:
    return bool(meta.get("overrides_applied") or any(
        has_text(src.get("name")) and str(src.get("url", "")).startswith("https://")
        for src in rows(meta.get("guide_sources"))))


def genshin_build_position(role: str) -> str:
    """只用配装流派中的明确定位筛选队伍，不从档案、武器或名单位置猜测。"""
    if re.fullmatch(r"[\u4e00-\u9fff]{0,6}(?:辅[Cc]|副[Cc]|副输出|后台输出|后台伤害)", role):
        return "副输出"
    if re.fullmatch(r"[\u4e00-\u9fff]{0,6}(?:主[Cc]|主输出|站场输出)", role):
        return "主输出"
    if re.fullmatch(r"[\u4e00-\u9fff]{0,6}辅助(?:配装)?", role) or role in ("盾辅", "冻结挂水"):
        return "辅助"
    return ""


def needs_team_review(game: str, data: dict) -> bool:
    """旧版 Genshin-Builds 只存人名，不能从名单顺序恢复角色定位和示例命座。"""
    if game != "genshin":
        return False
    meta = data.get("meta") or {}
    source = meta.get("team_source")
    builds = source == "Genshin-Builds" if source else any(
        s.get("name") == "Genshin-Builds" or str(s.get("url", "")).startswith("https://genshin-builds.com/")
        for s in rows(meta.get("guide_sources")))
    if not builds:
        return False
    name = (data.get("character") or {}).get("name")
    position = genshin_build_position(str(meta.get("build_role") or ""))
    tags = [f"{name} · {role}" for role in GENSHIN_TEAM_ROLES.values() if not position or role == position]
    for team in rows((data.get("teams") or {}).get("items")):
        if team.get("tag") not in tags:
            return True
        if meta.get("build_role") == "冻结挂水":
            if (team.get("theme") != "冻结" or (data.get("character") or {}).get("element") != "水"
                    or not any(m.get("role") == "冰" for m in rows(team.get("members")))):
                return True
    return False


def unrelated_team_icons(old: dict, new: dict) -> int:
    """只有队伍、没有配装的旧档补齐后，排除明确属于其他定位的队伍。"""
    before, after = old.get("meta") or {}, new.get("meta") or {}
    name = (old.get("character") or {}).get("name")
    role = genshin_build_position(str(after.get("build_role") or ""))
    if (not role or not name or name != (new.get("character") or {}).get("name")
            or not before.get("guide_pending") or before.get("build_role")
            or before.get("overrides_applied") or after.get("overrides_applied")
            or before.get("team_source") != "Genshin-Builds" or not sourced(after)
            or (old.get("skills") or {}).get("priority_text") or (old.get("weapons") or {}).get("items")
            or (old.get("artifacts") or {}).get("sets")):
        return 0
    teams = rows((new.get("teams") or {}).get("items"))
    if not teams or any(t.get("tag") != f"{name} · {role}" for t in teams):
        return 0
    other = {f"{name} · {r}" for r in GENSHIN_TEAM_ROLES.values() if r != role}
    return sum(1 for t in rows((old.get("teams") or {}).get("items"))
               if t.get("tag") in other and full_team("genshin", name, t.get("members"))
               and all(m.get("avatar_local") or not m.get("avatar_url") for m in t["members"]))


def lost_team_context(old: dict, new: dict) -> bool:
    """同一队伍换序不应丢失定位或个别队员的示例命座。新阵容不继承旧队的要求。"""
    def contexts(card):
        result = {}
        for team in rows((card.get("teams") or {}).get("items")):
            members = frozenset(str(m.get("name")) for m in rows(team.get("members")))
            details = {"定位"} if has_text(team.get("tag")) else set()
            note = str(team.get("note") or "")
            if note.startswith("示例命座"):
                details.update(m for m in members if re.search(re.escape(m) + r"\s+[0-6]\s*命", note))
            result[members] = details
        return result

    previous, current = contexts(old), contexts(new)
    return any(previous[key] - current[key] for key in previous.keys() & current.keys())


def missing_images(game: str, data: dict) -> bool:
    """有对应来源但下载失败时重试。中性主角、无图节点等没有专属图的项目不反复联网。"""
    ch, skills = data.get("character") or {}, data.get("skills") or {}
    nodes, weapon, gear = SECTIONS[game]
    for key in ("element_icon", "class_icon", "weapon_type_icon"):
        if ch.get(key + "_url") and not ch.get(key + "_local"):
            return True
    for team in rows((data.get("teams") or {}).get("items")):
        if any(m.get("avatar_url") and not m.get("avatar_local") for m in rows(team.get("members"))):
            return True
    groups = [ch.get(nodes), [ch.get("special_eidolon")], skills.get("priority"), skills.get("passives"),
              (data.get(weapon) or {}).get("items"), (data.get(gear) or {}).get("sets")]
    groups.extend((data.get("materials") or {}).values())
    return any((r.get("icon_url") or r.get("icon_fallback_url")) and not r.get("icon_local")
               for group in groups for r in rows(group))


def full_team(game: str, name: str, members: list) -> bool:
    return (valid_team_members(name, members) and len(members) == 4
            and all(m["name"].strip() == m["name"] and m["name"] not in {"旅行者", "开拓者"} for m in members)
            and len({character_slot(game, m["name"]) for m in members}) == 4)


def _valid_flat_stat(row: dict) -> bool:
    return bool(re.fullmatch(r"[1-9]\d*(?:\.\d+)?", str(row.get("value") or "")))


def missing_base_stats(game: str, data: dict) -> bool:
    """只复查已提供的 90 级属性表。无该表的来源仍可单独提供档案。"""
    stats = data.get("base_stats") or {}
    if game != "genshin" or stats.get("level") != 90:
        return False
    items = rows(stats.get("items"))
    for key in BASE_KEYS:
        matches = [r for r in items if r.get("label") == key]
        if len(matches) != 1 or not _valid_flat_stat(matches[0]):
            return True
    return False


def clean_cached_profile(game: str, ctx: dict) -> None:
    """仅修复展示副本。源 JSON 保留缺口，便于下次按目录恢复缺失的白值。"""
    ch, skills = ctx.get("character") or {}, ctx.get("skills") or {}
    records = [ch, *rows(ch.get(SECTIONS[game][0])), *rows([ch.get("special_eidolon")]),
               *rows(skills.get("priority")), *rows(skills.get("passives"))]
    for record in records:
        for key in ("description", "summary", "title"):
            value = record.get(key)
            if isinstance(value, str) and has_markup(value):
                record[key] = plain(value, game=game, owner=ch.get("name", ""))
    if missing_base_stats(game, ctx):
        # 同名覆盖后已无法从加成还原白值。整栏收起，不能把百分比当作基础属性。
        ctx["base_stats"] = {}


def guide_gaps(game: str, data: dict) -> list[str]:
    ch, meta = data.get("character") or {}, data.get("meta") or {}
    node_key, weapon_key, set_key = SECTIONS[game]
    missing = []
    if (meta.get("game_id") != game or meta.get("profile_name") != ch.get("name")
            or not all(meta.get(key) and str(meta[key]) == str(ch.get(key)) for key in ("entry_id", "avatar_id"))):
        missing.append("identity")
    if not (ch.get("name") and ch.get("rarity") in (4, 5) and ch.get("element")
            and ch.get("weapon_type" if game == "genshin" else "path")
            and ch.get("avatar_local") and ch.get("portrait_stand_local")):
        missing.append("profile")
    if missing_base_stats(game, data):
        missing.append("base_stats")
    nodes = rows(ch.get(node_key))
    if (len(nodes) != 6 or len({str(n.get("title")) for n in nodes}) != 6
            or {n.get("node_num") for n in nodes if has_text(n.get("title")) and has_text(n.get("summary"))
                and type(n.get("node_num")) is int}
            != set(range(1, 7))):
        missing.append(node_key)
    skills = data.get("skills") or {}
    options = rows(skills.get("priority"))
    slots = {s["slot"] for s in options if has_text(s.get("name")) and has_text(s.get("slot"))}
    required = _SKILLS[game] | (_PATH_SKILLS.get(ch.get("path"), set()) if game == "hsr" else set())
    documented = {s.get("slot") for s in options if has_text(s.get("summary"))}
    if not required.issubset(slots & documented) or len(slots) != len(options):
        missing.append("skills")
    if not has_text(skills.get("priority_text")):
        missing.append("skill_priority")
    if not any(has_text(w.get("name")) for w in rows((data.get(weapon_key) or {}).get("items"))):
        missing.append(weapon_key)
    gear = data.get(set_key) or {}
    sets = [s for s in rows(gear.get("sets")) if has_text(s.get("name"))]
    if not sets or (game == "hsr" and not {"隧洞遗器", "位面饰品"} <= {s.get("kind") for s in sets}):
        missing.append(set_key)
    stats = {r.get("slot") for r in rows(gear.get("main_stats")) if has_text(r.get("stat"))}
    if not _STATS[game].issubset(stats) or not any(has_text(s) for s in gear.get("sub_stats") or []):
        missing.append("build_stats")
    if not any(full_team(game, ch.get("name"), t.get("members")) for t in rows((data.get("teams") or {}).get("items"))):
        missing.append("full_team")
    if needs_team_review(game, data):
        missing.append("team_context")
    if not sourced(meta):
        missing.append("unverified_recommendations")
    if missing_images(game, data):
        missing.append("images")
    if incomplete_groups(game, data):
        missing.append("materials")
    return missing


def quality_issues(game: str, data: dict) -> list[str]:
    """不因某类推荐暂缺抹去有效档案。错配、未翻译、部分清单等单独标记。"""
    ch, skills = data.get("character") or {}, data.get("skills") or {}
    nodes, weapon, equipment = SECTIONS[game]
    gear = data.get(equipment) or {}
    issues = []

    def check(label, values, fields):
        for record in rows(values):
            for field in fields:
                text = str(record.get(field) or "")
                # 联动角色在国服目录中使用英文原名。
                value = text.replace("Saber", "").replace("Archer", "") if game == "hsr" else text
                if detect_english_leak(value) or re.search(r"[\u3040-\u30ff]", value):
                    issues.append(f"english_leak:{label}_{field}")
                if (has_markup(text)
                        or (game == "hsr" and field == "summary" and HSR_VERSION_MARKER.search(text))):
                    issues.append(f"dirty_wiki_markup:{label}_{field}")

    check("profile", [ch], ("title", "faction", "description", "role", "element", "weapon_type", "path",
                            "constellation", "birthday", "cv"))
    check("base", (data.get("base_stats") or {}).get("items"), ("label", "value"))
    check("build", [data.get("meta")], ("build_role",))
    check(nodes, ch.get(nodes), ("title", "summary"))
    check("special", [ch.get("special_eidolon")], ("title", "summary"))
    if game == "hsr" and (special := ch.get("special_eidolon")) and not has_text(special.get("summary")):
        issues.append("missing_special_eidolon_summary")
    check("skill", [skills], ("priority_text", "rotation"))
    for kind in ("priority", "passives"):
        check("skill", skills.get(kind), ("slot", "name", "summary"))
    check(weapon, (data.get(weapon) or {}).get("items"), ("name", "note"))
    check(equipment, gear.get("sets"), ("name", "kind"))
    check(equipment, gear.get("main_stats"), ("slot", "stat"))
    check(equipment, [{"stat": v} for v in gear.get("sub_stats") or []], ("stat",))
    for team in rows((data.get("teams") or {}).get("items")):
        if not full_team(game, ch.get("name"), team.get("members")):
            issues.append("invalid_team_members")
        check("team", [team], ("tag", "note"))
        check("member", team.get("members"), ("name", "role"))
    for group, values in (data.get("materials") or {}).items():
        check(group, values, ("name",))
    for key in sorted(incomplete_groups(game, data)):
        issues.append(f"missing_materials:{key}")
    return list(dict.fromkeys(issues))


def coverage(game: str, data: dict) -> dict[str, int]:
    """逐阶保护名称、正文与图标，保护各自独立的配装条件和材料组。"""
    ch, meta = data.get("character") or {}, data.get("meta") or {}
    node_key, weapon, equipment = SECTIONS[game]
    result = {}
    if not meta.get("guide_pending") and not guide_gaps(game, data):
        result["guide"] = 1
    for key in ("title", "faction", "role", "description", "avatar_local", "rarity", "birthday", "constellation",
                "element", "weapon_type", "path", "cv", "en_name"):
        if ch.get(key):
            result["profile:" + key] = 1
    for item in rows(ch.get(node_key)):
        for field in ("title", "summary", "icon_local"):
            if item.get(field):
                result[f"{node_key}:{item.get('node_num')}:{field}"] = 1
    for field in ("title", "summary", "icon_local"):
        if (ch.get("special_eidolon") or {}).get(field):
            result[f"special_eidolon:{field}"] = 1
    for row in rows((data.get("base_stats") or {}).get("items")):
        if row.get("value"):
            label = str(row.get("label"))
            if game == "genshin":
                label = label.removeprefix("突破后")
            result[f"base:{label}"] = 1
    for team in rows((data.get("teams") or {}).get("items")):
        members = rows(team.get("members"))
        if members and all(m.get("avatar_local") or not m.get("avatar_url") for m in members):
            result["team:icons"] = result.get("team:icons", 0) + 1
    for key in ("priority", "passives"):
        for item in rows((data.get("skills") or {}).get(key)):
            slot = item.get("slot") if key == "priority" else item.get("name")
            for field in ("name", "summary", "icon_local"):
                if item.get(field):
                    result[f"{key}:{slot}:{field}"] = 1
    gear = data.get(equipment) or {}
    for row in rows(gear.get("main_stats")):
        if row.get("stat"):
            result[f"stats:{row.get('slot')}"] = 1
    if gear.get("sub_stats"):
        result["sub_stats"] = 1
    for key, items in ((weapon, (data.get(weapon) or {}).get("items")), (equipment, gear.get("sets"))):
        group = rows(items)
        for field in ("icon_local", "rarity", "note", "pieces"):
            if group and all(i.get(field) for i in group):
                result[key + ":" + field] = 1
    if game == "hsr":
        if (data.get("skills") or {}).get("enhanced") is True:
            result["skills:enhanced"] = 1
        for item in rows(gear.get("sets")):
            result[f"sets:{item.get('kind')}"] = 1
    return result
