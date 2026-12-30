"""跨游戏统一卡片质量门控与英文泄漏检测（零 AstrBot 依赖）。"""

from __future__ import annotations

import re
from typing import Any

from .aliases import normalize_key, safe_filename

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 合法出现在中文一图流中的缩写/代号/游戏专有名词（忽略大小写或按精确边界剔除）
_SAFE_TOKEN_RE = re.compile(
    r"(?:"
    r"O\.B\.J\.|J\.E\.T\.|M\.I\."
    r"|\bExe\b"
    r"|\bQTE\b"
    r"|\bLv\.?\s*\d+(?:\s*[~-]\s*\d+)?"
    r"|\b[PMCTA]\d+\b|\bR[36]\b"
    r"|\bv\d+(?:\.\d+)*\b"
    r"|\b(?:SP|NPC|COST|DPS|CD|AOE|DoT)\b|\b(?:HP|ATK|DEF)%(?![A-Za-z])"
    r")",
    re.I,
)

# 明确未翻译的属性/条件词（即便夹在中文中也判定为英文泄漏）
_UNTRANSLATED_STAT_WORD_RE = re.compile(
    r"\b(?:"
    r"Attack|Defense|Health|Impact|Crit\s*Rate|Crit\s*DMG|Crit\s*Damage|CRIT\s*RATE|CRIT\s*DMG|CRIT\s*Damage"
    r"|Anomaly\s*Proficiency|Anomaly\s*Profiency|Anomaly\s*Mastery|Energy\s*Regen|PEN\s*Ratio|Sheer\s*Force"
    r"|Physical\s*DMG|Fire\s*DMG|Ice\s*DMG|Frost\s*DMG|Electric\s*DMG|Ether\s*DMG"
    r"|Wind\s*DMG|Lumen\s*DMG|Auric\s*Ink\s*DMG|Honed\s*Edge\s*DMG|Blazing\s*Source\s*DMG"
    r"|Until|in\s+stat\s*screen|in\s+combat|before\s+combat|out\s+of\s+combat"
    r")\b",
    re.I,
)

_MULTI_EN_WORDS_RE = re.compile(r"\b[A-Za-z]{2,}(?:\s+[A-Za-z]{2,}){1,}\b")
_SINGLE_EN_WORD_RE = re.compile(r"\b[A-Za-z]{3,}\b")
_STAT_PREFIX_RE = re.compile(r"(?<![a-z])(?:Initial|Flat)(?![a-z])", re.I)


def has_cjk(text: str) -> bool:
    """判断字符串是否包含中文汉字。"""
    return bool(_CJK_RE.search(str(text or "")))


def detect_english_leak(text: Any) -> bool:
    """检测本应为中文的展示字段是否发生英文原文或未译属性泄漏。"""
    raw = str(text or "").strip()
    if not raw:
        return False

    cleaned = _SAFE_TOKEN_RE.sub(" ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return False

    if _UNTRANSLATED_STAT_WORD_RE.search(cleaned) or _STAT_PREFIX_RE.search(cleaned):
        return True

    if not has_cjk(cleaned):
        return bool(_SINGLE_EN_WORD_RE.search(cleaned))

    # 含中文的文本中如果夹杂 2 个及以上连续英文词（如 "(达4000 in statscreen)"），判定为泄漏
    if _MULTI_EN_WORDS_RE.search(cleaned):
        return True

    return False


def is_name_index(data: dict[str, Any]) -> bool:
    """旧版用姓名和别名做索引，模板指纹与空字段不能把它变成可绘制的档案。"""
    ch = data.get("character") or {}
    if not isinstance(ch, dict) or not ch.get("name"):
        return False

    def populated(value: Any) -> bool:
        if isinstance(value, dict):
            return any(populated(v) for v in value.values())
        if isinstance(value, list):
            return any(populated(v) for v in value)
        return bool(value.strip()) if isinstance(value, str) else bool(value)

    identity = {"name", "en_name", "aliases", "id", "entry_id", "game_id", "slug", "prydwen_slug"}
    return not (any(populated(v) for k, v in ch.items() if k not in identity)
                or any(populated(v) for k, v in data.items()
                       if k not in {"character", "meta", "version", "schema_version", "entry_id", "game_id"}))


def has_profile_mismatch(game_id: str, data: dict[str, Any], *, file_stem: str = "") -> bool:
    """只拦截有明确证据的异角色资料，兼容未记录来源身份的历史卡。"""
    if not isinstance(data, dict):
        return True
    meta = data.get("meta") or {}
    ch = data.get("character") or {}
    if not isinstance(meta, dict) or not isinstance(ch, dict):
        return True
    name = str(ch.get("name") or "").strip()
    if game_id and meta.get("game_id") and meta["game_id"] != game_id:
        return True
    if file_stem and name and safe_filename(name).casefold() != file_stem.casefold():
        return True
    if meta.get("profile_name") and normalize_key(meta["profile_name"]) != normalize_key(name):
        return True
    if game_id in ("genshin", "hsr"):
        from .games.hoyo_catalog import form_mismatch
        for key in ("entry_id", "avatar_id"):
            if meta.get(key) and ch.get(key) and str(meta[key]) != str(ch[key]):
                return True
        aid = str(meta.get("avatar_id") or ch.get("avatar_id") or "")
        eid = str(meta.get("entry_id") or ch.get("entry_id") or "")
        form = ch.get("weapon_type" if game_id == "genshin" else "path")
        if form_mismatch(game_id, name, aid, ch.get("element"), form, eid):
            return True
        if ((meta.get("profile_element") and ch.get("element") and meta["profile_element"] != ch["element"])
                or (meta.get("profile_kind") and form and meta["profile_kind"] != form)):
            return True

    # 已流入旧缓存的 GameKee 未完成页。只查角色自身的招式和共鸣，队友名不作证据。
    if game_id == "nte" and name and name != "哈尼娅":
        note = " ".join([str(ch.get("resonance_note") or ""), *(
            str(node.get("summary") or "")
            for key in ("awakenings", "resonances")
            for node in ch.get(key) or [] if isinstance(node, dict)
        )])
        if "哈尼娅』的旋律" in note or "超异科王牌" in note:
            return True
        skills = data.get("skills") or {}
        if isinstance(skills, dict) and any(
            "超异科登场" in str(s.get("name") or "")
            for s in skills.get("priority") or [] if isinstance(s, dict)
        ):
            return True
    return False


def _scan_fields_for_leaks(
    items: list[tuple[str, Any]],
    issues: list[str],
    seen: set[str],
) -> None:
    for label, val in items:
        if detect_english_leak(val):
            key = f"english_leak:{label}"
            if key not in seen:
                seen.add(key)
                issues.append(key)


def character_slot(game_id: str, name: str) -> str:
    """共享同一角色的形态不能同时占队伍名额。独立获取的同名衍生角色分别计算。"""
    if game_id == "wuthering_waves" and name.startswith(("漂泊者-女-", "漂泊者-男-")):
        return "漂泊者"
    if game_id == "genshin" and name.startswith("旅行者·"):
        return "旅行者"
    if game_id == "hsr":
        if name.startswith("开拓者·"):
            return "开拓者"
        if name == "仙舟三月七":
            return "三月七"
    return normalize_key(name)


def valid_team_members(character_name: str, members: Any) -> bool:
    """终末地与异环的配队含本人，支持双人协同，但不能靠空名或重复成员凑数。"""
    if not isinstance(members, list) or not 2 <= len(members) <= 4:
        return False
    names = {
        normalize_key(m["name"]) for m in members
        if isinstance(m, dict) and isinstance(m.get("name"), str)
    }
    return "" not in names and len(names) == len(members) and normalize_key(character_name) in names


def has_invalid_team_members(data: dict[str, Any]) -> bool:
    """逐队复核已有成员表。历史卡只写配队名称时，没有成员可供核对。"""
    name = (data.get("character") or {}).get("name")
    return any(
        not valid_team_members(name, team["members"])
        for team in (data.get("teams") or {}).get("items") or []
        if isinstance(team, dict) and "members" in team
    )


def nte_guide_gaps(data: dict[str, Any]) -> list[str]:
    """国服先行档案转正与旧卡保护使用同一份检查，不依赖新目录是否还带有公告。"""
    gaps = []
    ch = data.get("character") or {}
    if not (data.get("skills") or {}).get("priority_text"):
        gaps.append("skill_priority")
    arcs = [a for a in (data.get("arcs") or {}).get("items") or [] if isinstance(a, dict) and a.get("name")]
    if not arcs:
        gaps.append("arc_recommendation")
    sets = (data.get("cartridges") or {}).get("sets") or []
    if not any(isinstance(item, dict) and item.get("name") for item in sets):
        gaps.append("cartridge_set")
    # 首推自身的 100%、属性中的百分数、纯文字标签不能充当对比测算。
    measured = any(
        re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?%", str(node.get("gain_badge") or ""))
        for node in ch.get("awakenings") or [] if isinstance(node, dict)
    )
    if not measured and not any(
        a["name"] != arcs[0]["name"] and type(a.get("comparison_pct")) in (float, int)
        and 0 < a["comparison_pct"] < float("inf") for a in arcs[1:]
    ):
        gaps.append("comparison")
    for team in (data.get("teams") or {}).get("items") or []:
        rows = team.get("members") if isinstance(team, dict) else None
        if valid_team_members(ch.get("name"), rows) and len(rows) == 4:
            break
    else:
        gaps.append("full_team")
    return gaps


def evaluate_card_quality(game_id: str, char_json: dict[str, Any]) -> list[str]:
    """校验角色卡片结构化数据是否存在降级、英文泄漏或关键详情缺失，返回问题列表。"""
    if not isinstance(char_json, dict) or not char_json:
        return []

    issues: list[str] = []
    seen: set[str] = set()
    meta = char_json.get("meta") or {}
    if not isinstance(meta, dict) or not isinstance(char_json.get("character") or {}, dict):
        return ["profile_mismatch"]
    if meta.get("degraded"):
        issues.append("degraded_sync")
        seen.add("degraded_sync")

    gid = (game_id or meta.get("game_id") or "").strip().lower()
    checks: list[tuple[str, Any]] = []
    if has_profile_mismatch(gid, char_json):
        issues.append("profile_mismatch")
    if gid in ("endfield", "nte") and has_invalid_team_members(char_json):
        issues.append("invalid_team_members")
    for item in (char_json.get("graduation_stats") or {}).get("items") or []:
        if isinstance(item, dict):
            for key in ("label", "value"):
                checks.append((f"graduation_{key}", item.get(key)))
    if gid in ("endfield", "nte", "zzz"):
        ch = char_json.get("character") or {}
        for skill in (char_json.get("skills") or {}).get("priority") or []:
            if isinstance(skill, dict):
                checks.append(("skill_name", skill.get("name")))
        for kind in ("potentials", "resonances", "mindscapes"):
            for node in ch.get(kind) or []:
                if isinstance(node, dict):
                    checks.append((f"{kind}_title", node.get("title")))
                    checks.append((f"{kind}_summary", node.get("summary")))
        for group in (char_json.get("materials") or {}).values():
            if not isinstance(group, list):
                continue
            for mat in group:
                if isinstance(mat, dict):
                    checks.append(("material_name", mat.get("name")))

    if gid in ("genshin", "hsr"):
        from .games.hoyo_quality import quality_issues
        issues.extend(quality_issues(gid, char_json))
    elif gid == "zzz":
        for w in (char_json.get("w_engines") or {}).get("items") or []:
            if not isinstance(w, dict):
                continue
            checks.append(("w_engine_name", w.get("name")))
            checks.append(("w_engine_main_stat", w.get("main_stat")))
            checks.append(("w_engine_note", w.get("note")))

        dd = char_json.get("drive_discs") or {}
        if isinstance(dd, dict):
            for d in dd.get("four_pc") or []:
                if not isinstance(d, dict):
                    continue
                checks.append(("drive_disc_4pc_name", d.get("name")))
                checks.append(("drive_disc_2pc_desc", d.get("two_pc")))
                checks.append(("drive_disc_4pc_desc", d.get("four_pc")))
            for d in dd.get("two_pc") or []:
                if not isinstance(d, dict):
                    continue
                checks.append(("drive_disc_2pc_name", d.get("name")))
            for ms in dd.get("main_stats") or []:
                if not isinstance(ms, dict):
                    continue
                checks.append(("drive_disc_main_stat", ms.get("stat")))
            for sub in dd.get("sub_stats") or []:
                checks.append(("drive_disc_sub_stat", sub))
        else:
            dd = {}

        for b in (char_json.get("bangboos") or {}).get("items") or []:
            if not isinstance(b, dict):
                continue
            checks.append(("bangboo_name", b.get("name")))

        for t in (char_json.get("teams") or {}).get("items") or []:
            if not isinstance(t, dict):
                continue
            checks.append(("team_name", t.get("name")))
            checks.append(("team_note", t.get("note")))
            for m in t.get("members") or []:
                if not isinstance(m, dict):
                    continue
                checks.append(("team_member_name", m.get("name")))
            if isinstance(t.get("bangboo"), dict):
                checks.append(("team_bangboo_name", t["bangboo"].get("name")))

        # 若已有攻略框架但 HoYoWiki 详情完全缺失（无 ID、无材料、全占位影画且无简评），标记残缺
        has_core_guide = bool(
            (char_json.get("w_engines") or {}).get("items")
            or dd.get("four_pc")
            or dd.get("main_stats")
        )
        mats = char_json.get("materials") or {}
        has_mats = isinstance(mats, dict) and bool(mats.get("ascension_60") or mats.get("skill_upgrade"))
        ch = char_json.get("character") or {}
        mindscapes = (ch.get("mindscapes") or []) if isinstance(ch, dict) else []
        all_placeholder_ms = bool(mindscapes) and all(
            isinstance(m, dict)
            and str(m.get("title") or "").startswith("意象影画 ")
            and not str(m.get("summary") or "").strip()
            for m in mindscapes
        )
        if has_core_guide and not has_mats:
            if str(meta.get("hoyowiki_id") or "").strip():
                if not meta.get("hoyowiki_materials_pending") and "missing_materials" not in seen:
                    seen.add("missing_materials")
                    issues.append("missing_materials")
            elif all_placeholder_ms and not str((ch.get("role_comment") if isinstance(ch, dict) else "") or "").strip():
                if "missing_hoyowiki_detail" not in seen:
                    seen.add("missing_hoyowiki_detail")
                    issues.append("missing_hoyowiki_detail")

        all_mats = [
            m
            for m in (
                (mats.get("ascension_60") if isinstance(mats, dict) else []) or []
            ) + (
                (mats.get("skill_upgrade") if isinstance(mats, dict) else []) or []
            )
            if isinstance(m, dict)
        ]
        has_localized_assets = bool(
            isinstance(ch, dict) and (ch.get("portrait_local") or ch.get("portrait_stand_local"))
        ) or any(bool(m.get("icon_local")) for m in all_mats)
        if has_localized_assets and any(not str(m.get("icon_local") or "").strip() for m in all_mats):
            if "missing_material_icon" not in seen:
                seen.add("missing_material_icon")
                issues.append("missing_material_icon")

    elif gid == "endfield":
        for w in (char_json.get("weapons") or {}).get("items") or []:
            if not isinstance(w, dict):
                continue
            checks.append(("weapon_name", w.get("name")))
            checks.append(("weapon_main_stat", w.get("main_stat")))

        gear = char_json.get("gear") or {}
        if isinstance(gear, dict):
            for gs in gear.get("sets") or []:
                if not isinstance(gs, dict):
                    continue
                checks.append(("gear_set_name", gs.get("name")))
                checks.append(("gear_set_desc", gs.get("three_pc")))
            for gp in gear.get("pieces") or []:
                if not isinstance(gp, dict):
                    continue
                gp_name = str(gp.get("name") or "")
                if "文件:" in gp_name or re.search(r"\.(?:png|jpg|jpeg|webp)\b", gp_name, re.I):
                    dirty_key = "dirty_wiki_markup:gear_piece_name"
                    if dirty_key not in seen:
                        seen.add(dirty_key)
                        issues.append(dirty_key)
                checks.append(("gear_piece_name", gp_name))
            for sf in gear.get("stat_focus") or []:
                checks.append(("gear_stat_focus", sf))

        for t in (char_json.get("teams") or {}).get("items") or []:
            if not isinstance(t, dict):
                continue
            checks.append(("team_name", t.get("name")))
            checks.append(("team_tag", t.get("tag")))
            checks.append(("team_note", t.get("note")))
            if not isinstance(t.get("members"), list):
                continue
            for m in t.get("members") or []:
                if not isinstance(m, dict):
                    continue
                checks.append(("team_member_name", m.get("name")))
                if m.get("weapon"):
                    checks.append(("team_member_weapon", m.get("weapon")))

    elif gid == "nte":
        ch = char_json.get("character") or {}
        sk = char_json.get("skills") or {}
        checks.append(("skill_advice", sk.get("advice")))
        checks.append(("skill_rotation", sk.get("rotation")))
        if isinstance(ch, dict):
            for aw in ch.get("awakenings") or []:
                if not isinstance(aw, dict):
                    continue
                checks.append(("awakening_title", aw.get("title")))
                checks.append(("awakening_summary", aw.get("summary")))
                checks.append(("awakening_brief", aw.get("brief")))
            if ch.get("resonance_note"):
                checks.append(("resonance_note", ch.get("resonance_note")))

        for a in (char_json.get("arcs") or {}).get("items") or []:
            if not isinstance(a, dict):
                continue
            a_name = str(a.get("name") or "")
            if "文件:" in a_name or re.search(r"\.(?:png|jpg|jpeg|webp)\b", a_name, re.I):
                dirty_key = "dirty_wiki_markup:arc_name"
                if dirty_key not in seen:
                    seen.add(dirty_key)
                    issues.append(dirty_key)
            checks.append(("arc_name", a_name))
            checks.append(("arc_main_stat", a.get("main_stat")))
            checks.append(("arc_tier", a.get("tier")))
            checks.append(("arc_note", a.get("note")))

        carts = char_json.get("cartridges") or {}
        if isinstance(carts, dict):
            checks.append(("cartridge_note", carts.get("note")))
            for cs in carts.get("sets") or []:
                if not isinstance(cs, dict):
                    continue
                checks.append(("cartridge_set_name", cs.get("name")))
                checks.append(("cartridge_2pc", cs.get("two_pc")))
                checks.append(("cartridge_4pc", cs.get("four_pc")))
            for ms in carts.get("main_stats") or []:
                checks.append(("cartridge_main_stat", ms))
            for sub in carts.get("sub_stats") or []:
                checks.append(("cartridge_sub_stat", sub))
            cspec = carts.get("console_spec") or {}
            if isinstance(cspec, dict):
                checks.append(("console_spec_title", cspec.get("title")))
                checks.append(("console_spec_effect", cspec.get("effect")))

        for t in (char_json.get("teams") or {}).get("items") or []:
            if not isinstance(t, dict):
                continue
            checks.append(("team_name", t.get("name")))
            checks.append(("team_tag", t.get("tag")))
            checks.append(("team_note", t.get("note")))
            if not isinstance(t.get("members"), list):
                continue
            for m in t.get("members") or []:
                if not isinstance(m, dict):
                    continue
                checks.append(("team_member_name", m.get("name")))

    else:
        for w in (char_json.get("weapons") or {}).get("items") or []:
            if not isinstance(w, dict):
                continue
            checks.append(("weapon_name", w.get("name")))
        for t in (char_json.get("teams") or {}).get("items") or []:
            if not isinstance(t, dict):
                continue
            checks.append(("team_name", t.get("name")))
            for m in t.get("members") or []:
                if not isinstance(m, dict):
                    continue
                checks.append(("team_member_name", m.get("name")))

    _scan_fields_for_leaks(checks, issues, seen)
    return issues
