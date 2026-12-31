"""合并已核实的档案、攻略和材料，将与本角色有关的图片按来源指纹本地化。"""
from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from ..aliases import safe_filename
from ..dict_cache import AssetLocalizer, compute_url_hash, first_asset_url
from ..material_steps import (active_groups, incomplete_groups, inspect_groups, material_conflicts,
                              source_checks, verified_comparison)
from ..models import CatalogEntry, apply_char_overrides
from ..paths import GameRuntimePaths
from ..quality import evaluate_card_quality, has_profile_mismatch
from .hoyo_api import yatta_url
from .hoyo_materials import build_materials
from .hoyo_profile import load_sources, wiki_url
from .hoyo_quality import SECTIONS, full_team, guide_gaps, missing_base_stats, needs_team_review, rows
from .zzz.sources import _download_image_png

# 仅用于判断旧版未补齐资料的复查冷却，不使资料完整的卡片失效。
PROFILE_CHECK_REVISION = 3

_ASSET_HOSTS = {
    "act-upload.mihoyo.com", "uploadstatic.mihoyo.com", "upload-bbs.mihoyo.com", "act-webstatic.mihoyo.com",
    "upload-static.mihoyo.com", "gi.yatta.moe", "sr.yatta.moe", "cdn.prydwen.gg", "patchwiki.biligame.com",
}


def _safe_asset(value: str) -> str:
    url = first_asset_url(value)
    parts = urlsplit(url)
    if parts.scheme != "https":
        return ""
    if parts.netloc in _ASSET_HOSTS:
        return url
    if parts.netloc == "fastcdn.mihoyo.com" and parts.path.startswith("/static-resource-v2/"):
        return url
    if parts.netloc == "raw.githubusercontent.com" and re.fullmatch(
        r"/Mar-7th/StarRailRes/master/icon/path/[A-Za-z]+\.png", parts.path,
    ):
        return url
    return ""


def _download(url: str, path: Path, *, force: bool, proxy: str | None) -> bool:
    ref = {"patchwiki.biligame.com": "https://wiki.biligame.com/ys/",
           "cdn.prydwen.gg": "https://www.prydwen.gg/", "sr.yatta.moe": "https://sr.yatta.moe/",
           "gi.yatta.moe": "https://gi.yatta.moe/"}.get(urlsplit(url).hostname, "https://baike.mihoyo.com/")
    return _download_image_png(url, path, referer=ref, proxy=proxy, force=force,
                               trim_alpha=path.name == "stand.png")


def _digest(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest()[:8]


def localize(card: dict, gp: GameRuntimePaths, *, proxy: str | None = None, failed_urls=None) -> None:
    ch = card["character"]
    node_key, weapon_key, set_key = SECTIONS[gp.game_id]
    folder = f"assets/chars/{safe_filename(ch['name'])}"
    localizer = AssetLocalizer(gp, failed_urls=failed_urls,
                               download_fn=lambda url, path, force: _download(url, path, force=force, proxy=proxy))
    jobs = []

    def bind(record: dict, field: str, rel: str, primary: str = "", fallback: str = ""):
        urls = [_safe_asset(record.get(k)) for k in (primary or field + "_url", fallback or field + "_fallback_url")]
        urls = list(dict.fromkeys(u for u in urls if u))
        if urls:
            jobs.append((record, field + "_local", rel, urls))

    def avatar(record: dict):
        bind(record, "avatar", f"assets/chars/{safe_filename(record['name'])}/avatar.png")

    avatar(ch)
    bind(ch, "portrait_stand", f"{folder}/stand.png", fallback="portrait_fallback_url")
    for label, key in (("element", "element"), ("weapon_type", "weapon_type"), ("class", "path")):
        if ch.get(key):
            bind(ch, label + "_icon", f"assets/shared/{label}_{_digest(ch[key])}.png")
    for node in ch[node_key]:
        bind(node, "icon", f"{folder}/node_{node['node_num']}.png")
    if ch.get("special_eidolon"):
        bind(ch["special_eidolon"], "icon", f"{folder}/special.png")
    for row in card["skills"]["priority"] + card["skills"]["passives"]:
        bind(row, "icon", f"{folder}/skill_{_digest(row['slot'] + row['name'])}.png")
    for group, prefix in ((card[weapon_key]["items"], "weapon"), (card[set_key]["sets"], "set")):
        for item in group:
            bind(item, "icon", f"assets/shared/{prefix}_{_digest(item['name'])}.png")
    for team in card["teams"]["items"]:
        for member in team["members"]:
            avatar(member)
    for group in active_groups(gp.game_id, card):
        for item in card["materials"].get(group.key, []):
            bind(item, "icon", f"assets/shared/mat_{_digest(item['name'])}.png")

    # 仅当指纹属于本次已核实的来源时复用。备用图成功后保留其真实指纹，下次可重试主图。
    pending = jobs
    for index in (0, 1):
        if not pending:
            break
        for item, field, path, urls in pending:
            localizer.bind(item, field, urls[index], path, verify_source=True)
        localizer.flush(save_manifest=True)
        retry = []
        for item, field, path, urls in pending:
            actual = localizer.url_manifest.get("@verified/" + path)
            if not item.get(field) or actual not in {compute_url_hash(u) for u in urls}:
                item[field] = ""
                if len(urls) > index + 1:
                    retry.append((item, field, path, urls))
        pending = retry


def _teams(game: str, entry: CatalogEntry, catalog: list[CatalogEntry], guide: dict) -> list:
    available = {e.name: e for e in catalog if e.is_preview is False}
    shared = {re.sub(r"（[男女]）$", "", name) for name in available
              if name.startswith(("开拓者·", "旅行者·"))}
    teams = []
    for team in rows(guide.get("teams")):
        members = team.get("members")
        if not full_team(game, entry.name, members):
            continue
        people = []
        for member in members:
            name = member["name"]
            if name in available:
                person = available[name]
                people.append({"name": name, "avatar_url": person.icon_url, "role": person.element})
            elif name in shared:
                # 同一命途未指定男女时不代选头像。登记后可按对应形态匹配。
                people.append({"name": name})
        if len(people) == 4:
            teams.append({"members": people, "tag": team.get("tag", ""), "note": team.get("note", "")})
            if game == "genshin" and team.get("theme") == "冻结":
                teams[-1]["theme"] = "冻结"
    return teams


def _guide_sources(guide: dict) -> list[dict]:
    if guide.get("sources"):
        return guide["sources"]
    sources = []
    for prefix in ("", "team_"):
        url, name = guide.get(prefix + "url"), guide.get(prefix + "source")
        if name and url and not any(s["url"] == url for s in sources):
            sources.append({"name": name, "url": url, "fields": ["配队"] if prefix else []})
    return sources


def merge_guide(game: str, entry: CatalogEntry, catalog: list[CatalogEntry], card: dict, guide: dict) -> None:
    _, weapon, equipment = SECTIONS[game]
    card[weapon] = {"items": rows(guide.get("weapons"))}
    card[equipment] = {k: guide.get(k) or [] for k in ("sets", "main_stats", "sub_stats")}
    card["teams"] = {"items": _teams(game, entry, catalog, guide)}
    card["meta"].update(guide_sources=_guide_sources(guide), build_role=guide.get("role") or "",
                        team_source=guide.get("team_source") or guide.get("source") or "")
    if not card["character"].get("en_name") and guide.get("en_name"):
        card["character"]["en_name"] = guide["en_name"]
    skills = card["skills"]
    ranks = guide.get("priority") or []
    flat = [slot for group in ranks for slot in group]
    if len(flat) != len(set(flat)) or not set(flat) <= {s["slot"] for s in skills["priority"]}:
        return
    # 原文可能包含“≥”“可选升级”“不升级”等限定，不能用数字排名替代这些信息。
    skills["priority_text"] = guide.get("priority_text") or " > ".join(" = ".join(group) for group in ranks)
    if ranks and not re.search(r"≥|>=", skills["priority_text"]):
        by_slot = {s: rank for rank, group in enumerate(ranks, 1) for s in group}
        for skill in skills["priority"]:
            if skill["slot"] in by_slot:
                skill["rank"] = by_slot[skill["slot"]]
        skills["priority"].sort(key=lambda sk: sk.get("rank", len(ranks) + 1))


def refresh_status(game: str, card: dict) -> None:
    meta = card["meta"]
    for key in ("degraded", "quality_issues", "guide_pending"):
        meta.pop(key, None)
    issues = evaluate_card_quality(game, card)
    meta["quality_issues"] = issues
    meta["degraded"] = bool(issues)
    if guide_gaps(game, card) or issues:
        meta["guide_pending"] = True


def assemble(adapter, entry: CatalogEntry, catalog: list[CatalogEntry], gp: GameRuntimePaths,
             template_hash: str, *, proxy: str | None, failed_urls: set[str]) -> dict:
    game, cache = gp.game_id, gp.data_dir / "cache"
    page, profile = load_sources(game, entry, proxy, cache_dir=cache)
    card = adapter.parse_profile(entry, page, profile)
    ch = card["character"]
    if not card["skills"]["priority"] and not ch.get("description") and not ch.get("role"):
        raise ValueError("没有可核实的角色资料，跳过空白页")
    entry = replace(entry, raw={**entry.raw, "en_name": ch["en_name"]})
    sources = []
    if page:
        sources.append({"name": "观测枢" if game == "genshin" else "开拓者笔记", "url": wiki_url(game, entry.entry_id)})
    if profile:
        sources.append({"name": "Yatta", "url": yatta_url(game, "avatar/" + entry.raw["avatar_id"])})
    kind = "weapon_type" if game == "genshin" else "path"
    ids = {"entry_id": entry.entry_id, "avatar_id": entry.raw["avatar_id"]}
    identity = {**ids, "game_id": game, "profile_name": entry.name,
                "profile_element": entry.element, "profile_kind": entry.raw.get(kind)}
    card["meta"] = {
        **identity, "schema_version": adapter.schema_version, "profile_sources": sources,
        "profile_check_revision": PROFILE_CHECK_REVISION,
        "catalog_update_at": entry.update_at, "template_hash": template_hash,
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    checks, verification = {}, {}
    card["materials"] = build_materials(game, profile, page, cache_dir=cache, proxy=proxy, checks=checks,
                                        entry=entry, verification=verification)
    try:
        guide = adapter.fetch_guide(entry, catalog, page=page, proxy=proxy, cache_dir=cache)
    except Exception as exc:
        print(f"[WARN] {entry.name} 的推荐来源暂不可用：{exc}")
        guide = {}
    merge_guide(game, entry, catalog, card, guide)
    localize(card, gp, proxy=proxy, failed_urls=failed_urls)
    patch = {}
    card = apply_char_overrides(card, game, entry.name, runtime_overrides_dir=gp.overrides_dir, applied_patch=patch)
    card["meta"].pop("material_checks", None)
    card["meta"].pop("material_verification", None)
    card["meta"].pop("material_overrides", None)
    # 只有实际补入该缺组的手工明细才可解决冲突。修改无关字段不能解除门禁。
    if card["meta"].get("overrides_applied") and isinstance(patch.get("materials"), dict):
        missing = incomplete_groups(game, card)
        supplied = patch["materials"].get("steps")
        card["meta"]["material_overrides"] = [
            g.key for g in active_groups(game, card) if g.key not in missing
            and isinstance(supplied, dict) and supplied.get(g.key) == card["materials"]["steps"][g.key]
        ]
    if checks:
        card["meta"]["material_checks"] = checks
        if verification:
            card["meta"]["material_verification"] = verification
        for key in material_conflicts(game, card):
            card["materials"].pop(key, None)
            if isinstance(card["materials"].get("steps"), dict):
                card["materials"]["steps"].pop(key, None)
    # 覆盖可同时修改 meta 和 character，必须再与本次国服目录核对。
    expected = {**ids, "name": entry.name, "element": entry.element, kind: entry.raw.get(kind)}
    if (has_profile_mismatch(game, card, file_stem=safe_filename(entry.name))
            or any(card["meta"].get(k) != v for k, v in identity.items())
            or any(card["character"].get(k) != v for k, v in expected.items())):
        raise ValueError("覆盖后角色身份不符")
    refresh_status(game, card)
    return card


def knowledge_base(game: str, card: dict) -> str:
    """保留档案、攻略出处与计量范围，避免把基础属性当成毕业面板。"""
    ch, meta, sk = card["character"], card["meta"], card["skills"]
    gi = game == "genshin"
    nodes, weapon, gear = SECTIONS[game]
    state = "攻略待补" if meta.get("guide_pending") else "攻略就绪"
    out = [f"# {ch['name']} · {'原神' if gi else '崩坏：星穹铁道'}", "",
           " · ".join(filter(None, [state, f"{ch['rarity']}星" if ch.get("rarity") else "",
                                   ch.get("element"), ch.get("weapon_type") or ch.get("path"), ch.get("title"),
                                   ch.get("faction"), ch.get("role"), ch.get("constellation"), ch.get("birthday")])),
           ch.get("description") or ""]
    stats = card.get("base_stats") or {}
    if stats.get("items") and not missing_base_stats(game, card):
        out.append(f"\n{stats['level']} 级基础属性　" + "、".join(f"{r['label']} {r['value']}" for r in stats["items"]))
    if meta.get("build_role"):
        out.append("\n配装定位　" + meta["build_role"])
    if sk.get("priority") or sk.get("passives"):
        out.extend(["", "## 天赋" if gi else "## 行迹（强化后）" if sk.get("enhanced") else "## 行迹", ""])
    if sk.get("priority_text"):
        out.append("加点　" + sk["priority_text"])
    for row in sk.get("priority", []) + sk.get("passives", []):
        out.append(f"- {row['slot']} · {row['name']}　{row.get('summary') or ''}")
    if ch.get(nodes) or ch.get("special_eidolon"):
        out.extend(["", "## 命之座" if gi else "## 星魂", ""])
        out.extend(f"- {r['node_num']} · {r['title']}　{r.get('summary') or ''}" for r in ch.get(nodes) or [])
    if node := ch.get("special_eidolon"):
        out.append(f"- 奇缘星魂 · {node['title']}　{node['summary']}")
    for heading, items in (("武器" if gi else "光锥", card[weapon]["items"]),
                           ("圣遗物" if gi else "遗器与位面饰品", card[gear]["sets"])):
        if items:
            out.extend(["", f"## {heading}", ""])
            for row in items:
                out.append("- " + " · ".join(filter(None, [row.get("kind"), row["name"], row.get("note"),
                           f"{row['pieces']} 件" if row.get("pieces") else "", f"{row['rarity']}星" if row.get("rarity") else ""])))
    for s in card[gear].get("main_stats", []):
        out.append(f"- {s['slot']}　{s['stat']}")
    if card[gear].get("sub_stats"):
        out.append("- 副词条　" + " > ".join(card[gear]["sub_stats"]))
    if card["teams"].get("items") and not needs_team_review(game, card):
        out.extend(["", "## 配队", ""])
        for team in card["teams"]["items"]:
            members = " / ".join(m["name"] for m in team["members"])
            out.append("- " + " · ".join(filter(None, [team.get("tag"), members, team.get("note")])))
    partial, verified = inspect_groups(game, card)
    checks = source_checks(game, card)
    conflicts = material_conflicts(game, card)
    for group in active_groups(game, card):
        if group.key in conflicts:
            differences = rows(checks[group.key])
            unit = "阶" if group.start == 0 else "级"
            affected = "、".join(f"{r['slot']} {r['target']} {unit}" for r in differences
                                if r.get("slot") in group.slots and type(r.get("target")) is int
                                and group.start < r["target"] <= group.end)
            reason = f"国服图鉴与 Yatta 在{affected}的明细不一致" if affected else "来源核对记录不完整"
            out.append(f"\n{group.title}材料暂缺。{reason}，本组未计入。")
        elif items := card["materials"].get(group.key):
            note = "（部分，待核实）" if group.key in partial else ""
            out.extend(["", f"## {group.description}{note}", "",
                        "、".join(m["name"] + (f" ×{m['count']}" if m.get("count") else "") for m in items)])
            winner = verified_comparison(meta, group, checks.get(group.key), verified.get(group.key, {}))
            overrides = meta.get("material_overrides")
            if isinstance(overrides, list) and group.key in overrides:
                out.append("\n本组采用手工提供的完整逐级明细。")
            elif winner:
                method = meta["material_verification"][group.key]["method"]
                source = "国服养成计算器" if method == "calculator" else "StarRailRes 六阶晋阶表"
                label = "Yatta" if winner == "yatta" else "国服图鉴"
                detail = f"分歧项与{label}一致" if meta.get("overrides_applied") else f"整组采用{label}明细"
                out.append(f"\n{source}逐项核对了 {len(checks[group.key])} 处差异，{detail}。")
    out.extend(["", "## 资料来源", "", "采集时间 " + meta["fetched_at"]])
    for src in meta["profile_sources"] + meta["guide_sources"]:
        out.append(f"- [{src['name']}]({src['url']})　" + "、".join(src.get("fields") or []))
    return "\n".join(out).strip() + "\n"
