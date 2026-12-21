"""《绝区零》一图流游戏适配器（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import random
import re
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, ClassVar

from ...aliases import normalize_key, safe_filename
from ...dict_cache import card_regressions, load_url_manifest, save_url_manifest
from ...models import CatalogEntry, ReadinessResult, apply_char_overrides
from ...paths import TEMPLATES_DIR, GameRuntimePaths, get_runtime_paths
from ...quality import detect_english_leak, evaluate_card_quality, has_profile_mismatch
from ...renderer import (
    create_jinja_env,
    get_template_hash,
    render_and_commit_character,
    render_local_cards,
)
from ..base import BaseGameAdapter
from .sources import (
    SCHEMA_VERSION,
    _resolve_prydwen_slug,
    assemble_zzz_character,
    build_en_zh_dictionaries,
    build_zzz_kb_markdown,
    fetch_bwiki_agent_fallback,
    fetch_hoyowiki_agent_detail,
    fetch_hoyowiki_dictionaries,
    fetch_obc_catalog,
    fetch_obc_profile,
    fetch_prydwen_catalog_slugs,
    fetch_prydwen_character,
    full_team,
    guide_gaps,
    load_i18n_terms,
    merge_obc_profile,
    norm_token,
    translate_stat_expr,
)


def _legacy_recommendations(data: dict[str, Any]) -> bool:
    """旧版会给未提供加点的角色按固定顺序填等级，并按角色等级猜音擎等级。"""
    meta = data.get("meta") or {}
    if meta.get("zzz_guide_version") or meta.get("overrides_applied"):
        return False
    skills = data.get("skills") or {}
    character = data.get("character") or {}
    return bool(
        str(character.get("mindscape_summary") or "").startswith("推荐关键影画：")
        or any(isinstance(g, dict) and g.get("label") == "初始双暴面板"
               for g in (data.get("graduation_stats") or {}).get("items") or [])
        or skills.get("priority_text") or any(
            isinstance(s, dict) and (s.get("rank") or s.get("level_target"))
            for s in skills.get("priority") or []
        ) or any(
            isinstance(w, dict) and w.get("rarity_grade")
            for w in (data.get("w_engines") or {}).get("items") or []
        )
    )


def _refresh_override_status(card: dict[str, Any]) -> None:
    """覆盖后从编辑过的字段重算，不继承合并前的质量结论。"""
    meta = card.setdefault("meta", {})
    meta.pop("degraded", None)
    meta.pop("quality_issues", None)
    if guide_gaps(card):
        meta["guide_pending"] = True
    else:
        meta.pop("guide_pending", None)
    issues = evaluate_card_quality("zzz", card)
    meta["quality_issues"] = issues
    meta["degraded"] = bool(issues)


def _has_profile_gaps(data: dict[str, Any], *, check_icons: bool = False) -> bool:
    """资料缺口与样式过期分开判断。没有独立影画背景也能使用现有角色资料。"""
    meta = data.get("meta") or {}
    ch = data.get("character") or {}
    nodes = ch.get("mindscapes") or []
    if _legacy_recommendations(data) or (meta.get("zzz_guide_version") and guide_gaps(data)):
        return True
    if meta.get("hoyowiki_materials_pending") or meta.get("hoyowiki_materials_partial") or meta.get("guide_pending"):
        return True
    # v2 按稀有度预填影画建议，即使六个标题齐全，也没有按角色核实收益与核心技消耗。
    if meta.get("schema_version") == 2 and str(ch.get("mindscape_summary") or "").startswith("推荐关键影画："):
        return True
    # 早期有目录编号的整卡可能仅保留一组材料，或整段攻略尚未采集，且没有任何缺项标志。
    if meta.get("entry_id"):
        mats = data.get("materials") or {}
        discs = data.get("drive_discs") or {}
        if (not nodes or not all(mats.get(k) for k in ("ascension_60", "skill_upgrade"))
                or not (data.get("skills") or {}).get("priority")
                or not (data.get("w_engines") or {}).get("items")
                or not (discs.get("four_pc") or discs.get("main_stats"))
                or not (data.get("teams") or {}).get("items")):
            return True
    if "mindscapes" in ch and len(nodes) != 6:
        return True
    for node in nodes:
        title = str(node.get("title") or "").strip() if isinstance(node, dict) else ""
        if not title or re.fullmatch(r"(?:(?:意象)?影画\s*)?\d+\s*画?", title):
            return True
    # 仅在旧卡升级或明确修缺时补图，避免上游少图导致当前版本每次查卡都联网。
    if ch.get("portrait_stand_local") and (check_icons or meta.get("schema_version") != SCHEMA_VERSION):
        skills = (data.get("skills") or {}).get("priority") or []
        if any(not item.get("icon_local") for item in [*nodes, *skills] if isinstance(item, dict)):
            return True
    return False


def is_zzz_char_missing_data(json_path: Path, expected_template_hash: str) -> bool:
    """判断本地绝区零角色 JSON 是否缺失核心攻略数据或模板过期。"""
    if not json_path.is_file() or json_path.stat().st_size == 0:
        return True
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return True
    if not isinstance(data, dict) or has_profile_mismatch("zzz", data, file_stem=json_path.stem):
        return True
    meta = data.get("meta") or {}
    if meta.get("template_hash") != expected_template_hash or _has_profile_gaps(data, check_icons=True):
        return True
    if not (data.get("w_engines") or {}).get("items"):
        return True
    dd = data.get("drive_discs") or {}
    if not (dd.get("four_pc") or dd.get("main_stats")):
        return True
    if not (data.get("teams") or {}).get("items"):
        return True
    if evaluate_card_quality("zzz", data):
        return True
    return False


class ZzzAdapter(BaseGameAdapter):
    """基于米游社 OBC + HoYoWiki + Prydwen 零 Token 混合管线的《绝区零》适配器。"""

    game_id: ClassVar[str] = "zzz"
    display_name: ClassVar[str] = "绝区零"
    aliases: ClassVar[tuple[str, ...]] = ("绝区零", "zzz", "绝")
    template_name: ClassVar[str] = "card_zzz.html"
    icon_filename: ClassVar[str] = "zzz.png"
    default_theme_rgb: ClassVar[str] = "255, 196, 46"
    schema_version: ClassVar[int] = SCHEMA_VERSION

    def needs_profile_update(self, char_json: dict[str, Any]) -> bool:
        return _has_profile_gaps(char_json) or any(
            issue.startswith("english_leak:")
            or issue in {"profile_mismatch", "missing_materials", "missing_hoyowiki_detail"}
            for issue in self.evaluate_quality(char_json)
        )

    def prepare_render_context(
        self, render_ctx: dict[str, Any], *, game_paths: GameRuntimePaths | None = None,
    ) -> dict[str, Any]:
        """旧卡重绘隐藏无法核实的推荐，保留原 JSON 供后续资料补齐。"""
        render_ctx = super().prepare_render_context(render_ctx, game_paths=game_paths)
        legacy = _legacy_recommendations(render_ctx)
        translate_legacy = legacy or (render_ctx.get("meta") or {}).get("schema_version") != SCHEMA_VERSION
        if translate_legacy:
            render_ctx = deepcopy(render_ctx)
        if legacy:
            render_ctx.setdefault("meta", {})["guide_pending"] = True
            skills = render_ctx.get("skills") or {}
            skills["priority_text"] = ""
            for item in skills.get("priority") or []:
                if isinstance(item, dict):
                    item.update(rank=None, level_target="")
            for weapon in (render_ctx.get("w_engines") or {}).get("items") or []:
                if isinstance(weapon, dict):
                    weapon.update(rarity=0, rarity_grade="", tier="")
            for bangboo in (render_ctx.get("bangboos") or {}).get("items") or []:
                if isinstance(bangboo, dict):
                    bangboo["rarity"] = ""
            stats = render_ctx.get("graduation_stats") or {}
            if stats.get("items"):
                stats["items"] = [g for g in stats["items"] if isinstance(g, dict) and g.get("label") != "初始双暴面板"
                                  and g.get("value") != "-"]
                stats["base_only"] = all(g.get("sub") == "满级突破基础白值" for g in stats["items"])
            character = render_ctx.get("character") or {}
            teams = render_ctx.get("teams") or {}
            if teams.get("items"):
                teams["items"] = [t for t in teams["items"] if isinstance(t, dict)
                                  and full_team(t.get("members"), character.get("name"))]
                for team in teams["items"]:
                    if detect_english_leak(team.get("note")):
                        team["note"] = ""
            character.update(rarity=0, rarity_grade="")
            if str(character.get("mindscape_summary") or "").startswith("推荐关键影画："):
                character["mindscape_summary"] = ""
                for node in character.get("mindscapes") or []:
                    if isinstance(node, dict):
                        node["recommended"] = False
        if translate_legacy:
            terms = load_i18n_terms()

            def translate(value: Any) -> Any:
                return translate_stat_expr(value, terms) if detect_english_leak(value) else value

            discs = render_ctx.get("drive_discs") or {}
            if discs.get("sub_stats"):
                discs["sub_stats"] = [translate(value) for value in discs["sub_stats"]]
            for items, keys in (
                (discs.get("main_stats"), ("stat",)),
                ((render_ctx.get("graduation_stats") or {}).get("items"), ("label", "value")),
                ((render_ctx.get("w_engines") or {}).get("items"), ("main_stat", "note")),
            ):
                for item in items or []:
                    if isinstance(item, dict):
                        for key in keys:
                            if key in item:
                                item[key] = translate(item[key])
        return render_ctx

    def probe_catalog(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 15.0,
    ) -> list[CatalogEntry]:
        """阶段一：纯 HTTP 请求米游社观测枢绝区零目录接口，无需启动浏览器。"""
        catalog = fetch_obc_catalog(proxy=proxy, timeout=timeout)
        entries: list[CatalogEntry] = []
        for agent in catalog.get("agents", []):
            entries.append(
                CatalogEntry(
                    entry_id=str(agent.get("content_id") or ""),
                    name=str(agent.get("name") or ""),
                    update_at=str(agent.get("update_at") or ""),
                    rarity=int(agent.get("rarity") or 0),
                    element=str(agent.get("element") or ""),
                    icon_url=str(agent.get("icon_url") or ""),
                    raw=agent,
                )
            )
        if not entries:
            raise RuntimeError("米游社观测枢绝区零代理人目录返回为空，中止本轮探测")
        return entries

    def needs_recommendation_review(self, char_json: dict[str, Any]) -> bool:
        return _legacy_recommendations(char_json)

    def block_incomplete_push(self, char_json: dict[str, Any]) -> bool:
        return bool(super().block_incomplete_push(char_json) or self.evaluate_quality(char_json)
                    or _legacy_recommendations(char_json) or guide_gaps(char_json))

    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        """校验绝区零音擎、驱动盘与配队核心攻略字段是否就绪。"""
        missing = guide_gaps(char_json)
        if (char_json.get("meta") or {}).get("guide_pending") or _legacy_recommendations(char_json):
            missing.append("guide_pending")

        for issue in self.evaluate_quality(char_json):
            if issue not in missing:
                missing.append(issue)

        return ReadinessResult(ready=len(missing) == 0, missing_fields=missing)

    def sync_all(
        self,
        *,
        chars: list[str] | None = None,
        limit: int = 0,
        force: bool = False,
        fix_missing: bool = False,
        render_only: bool = False,
        min_delay: float = 1.5,
        max_delay: float = 3.0,
        data_dir: Path | str | None = None,
        proxy: str | None = None,
    ) -> dict[str, Any]:
        """执行《绝区零》全量/增量同步，或离线重渲染卡片；返回汇总统计字典。"""
        root_paths = get_runtime_paths(data_dir)
        game_paths = root_paths.for_game(self.game_id)
        game_paths.ensure_dirs()
        template_hash = get_template_hash(self.get_template_path())

        if render_only:
            stats = render_local_cards(
                char_names=chars,
                limit=limit,
                data_dir=root_paths.data_dir,
                game_id=self.game_id,
                template_name=self.template_name,
            )
            print(
                f"\n[DONE] total={stats['total']}, updated={stats['updated']}, "
                f"skipped={stats['skipped']}, failed={stats['failed']}"
            )
            return stats

        terms = load_i18n_terms()
        print("[INIT] Fetching miHoYo OBC ZZZ catalog...")
        obc_catalog = fetch_obc_catalog(proxy=proxy)
        agents = obc_catalog.get("agents") or []
        print(f"[INIT] Discovered {len(agents)} ZZZ agents in OBC catalog.")

        print("[INIT] Fetching HoYoWiki EN/ZH dictionaries...")
        hoyo_lists = fetch_hoyowiki_dictionaries(
            proxy=proxy,
            cache_path=game_paths.data_dir / "cache" / "hoyowiki_dicts.json",
        )

        dicts = build_en_zh_dictionaries(hoyo_lists, obc_catalog, terms)

        prydwen_slugs: list[str] = []
        try:
            print("[INIT] Fetching Prydwen ZZZ character catalog...")
            prydwen_slugs = fetch_prydwen_catalog_slugs(proxy=proxy)
            print(f"[INIT] Discovered {len(prydwen_slugs)} Prydwen slugs.")
        except Exception as e:
            print(f"[WARN] Prydwen catalog fetch failed (fallback active): {e}")

        resolver = self.get_resolver(runtime_paths=root_paths)
        targets = agents
        if chars:
            all_names = [str(a.get("name") or "") for a in agents if a.get("name")]
            matched_norms: set[str] = set()
            for c in chars:
                if not c or not c.strip():
                    continue
                res = resolver.match_candidates(c, all_names, allow_prefix=True, allow_substring=False)
                if res.canonical:
                    matched_norms.add(normalize_key(res.canonical))
                else:
                    matched_norms.add(normalize_key(c))
                    matched_norms.add(normalize_key(resolver.resolve_name(c)))
            targets = [a for a in targets if normalize_key(a.get("name", "")) in matched_norms]
        if fix_missing:
            targets = [
                a
                for a in targets
                if is_zzz_char_missing_data(
                    game_paths.chars_dir / f"{safe_filename(a.get('name', ''))}.json",
                    template_hash,
                )
            ]
            print(f"[INIT] --fix-missing matched {len(targets)} ZZZ agents.")
        if limit > 0:
            targets = targets[:limit]

        stats = {"total": len(targets), "updated": 0, "skipped": 0, "failed": 0}
        if not targets:
            return stats

        jinja_env = create_jinja_env(TEMPLATES_DIR)
        launch_kwargs: dict[str, Any] = {"headless": True}
        if proxy:
            launch_kwargs["proxy"] = {"server": proxy}

        manifest_path = game_paths.assets_dir / ".url_manifest.json"
        url_manifest = load_url_manifest(manifest_path)
        failed_urls: set[str] = set()

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            try:
                render_page = browser.new_page(
                    viewport={"width": 900, "height": 1200},
                    device_scale_factor=2,
                    offline=True,
                )

                for idx, agent in enumerate(targets):
                    name = agent.get("name", "")
                    sname = safe_filename(name)
                    json_path = game_paths.chars_dir / f"{sname}.json"
                    png_path = game_paths.cards_dir / f"{sname}.png"
                    md_path = game_paths.kb_docs_dir / f"{sname}.md"
                    rec_upd = agent.get("update_at")

                    if not force and not fix_missing and json_path.exists() and png_path.exists() and md_path.exists():
                        if json_path.stat().st_size > 0 and png_path.stat().st_size > 0 and md_path.stat().st_size > 0:
                            try:
                                old = json.loads(json_path.read_text(encoding="utf-8"))
                                meta = old.get("meta") or {}
                                if (
                                    meta.get("catalog_update_at") == rec_upd
                                    and meta.get("template_hash") == template_hash
                                    and str(meta.get("entry_id") or "") == str(agent.get("content_id") or "")
                                    and meta.get("schema_version") == SCHEMA_VERSION
                                    and not has_profile_mismatch(self.game_id, old, file_stem=sname)
                                    and not _has_profile_gaps(old)
                                    and not self.evaluate_quality(old)
                                ):
                                    print(f"[{idx + 1}/{len(targets)}] [SKIP] {name} (up-to-date)")
                                    stats["skipped"] += 1
                                    continue
                            except Exception:
                                pass

                    print(f"[{idx + 1}/{len(targets)}] [SYNC] {name} (obc_id={agent.get('content_id')})...")
                    try:
                        zh_to_ep = dicts.get("agents_zh_to_ep") or {}
                        hoyo_ep = zh_to_ep.get(name) or zh_to_ep.get(norm_token(name)) or ""
                        hoyo_detail: dict[str, Any] = {}
                        hoyo_err = ""
                        if hoyo_ep:
                            try:
                                hoyo_detail = fetch_hoyowiki_agent_detail(
                                    hoyo_ep,
                                    materials_by_ep_id=dicts.get("materials_by_ep_id"),
                                    obc_mats_by_norm=dicts.get("obc_mats_by_norm"),
                                    terms=terms,
                                    proxy=proxy,
                                )
                            except Exception as e:
                                hoyo_err = str(e)
                                print(f"  -> [WARN] HoYoWiki detail failed for {name}: {e}")

                        bwiki_data: dict[str, Any] = {}
                        if not hoyo_detail or (not hoyo_detail.get("faction") and not agent.get("faction")):
                            try:
                                bwiki_data = fetch_bwiki_agent_fallback(name, proxy=proxy)
                            except Exception as e:
                                print(f"  -> [WARN] BWIKI fallback failed for {name}: {e}")

                        prydwen_data: dict[str, Any] = {}
                        p_slug = _resolve_prydwen_slug(name, agent, dicts, prydwen_slugs, terms)
                        if p_slug:
                            try:
                                prydwen_data = fetch_prydwen_character(p_slug, proxy=proxy)
                            except Exception as e:
                                print(f"  -> [WARN] Prydwen fetch failed for {name} ({p_slug}): {e}")

                        if ((not prydwen_data or (prydwen_data.get("character") or {}).get("upcoming") is True)
                                and not any(m.get("summary") for m in hoyo_detail.get("mindscapes") or [])):
                            try:
                                extra = fetch_obc_profile(agent, proxy=proxy)
                                hoyo_detail = merge_obc_profile(hoyo_detail, extra)
                            except Exception as e:
                                print(f"  -> [WARN] 米游社补充资料暂不可用 {name}: {e}")

                        old_json = None
                        if json_path.is_file() and not json_path.is_symlink():
                            try:
                                loaded_old = json.loads(json_path.read_text(encoding="utf-8"))
                                if isinstance(loaded_old, dict):
                                    old_json = loaded_old
                            except (OSError, ValueError):
                                pass
                        char_json, kb_md = assemble_zzz_character(
                            agent,
                            hoyo_detail,
                            prydwen_data,
                            bwiki_data,
                            dicts,
                            terms,
                            template_hash=template_hash,
                            catalog_update_at=str(rec_upd or ""),
                            game_paths=game_paths,
                            proxy=proxy,
                            url_manifest=url_manifest,
                            failed_urls=failed_urls,
                            previous_card=old_json,
                        )
                        char_json = apply_char_overrides(
                            char_json,
                            self.game_id,
                            name,
                            runtime_overrides_dir=root_paths.overrides_dir,
                        )
                        if (char_json.get("meta") or {}).get("overrides_applied"):
                            _refresh_override_status(char_json)
                            kb_md = build_zzz_kb_markdown(char_json)

                        regressions = card_regressions(old_json, char_json, game_id=self.game_id)
                        if regressions:
                            hoyo_hint = f"（HoYoWiki: {hoyo_err}）" if hoyo_err else ""
                            raise RuntimeError(
                                f"新资料存在缺项 ({', '.join(regressions)})，已保留旧卡{hoyo_hint}"
                            )

                        pw, ph = render_and_commit_character(
                            render_page,
                            jinja_env,
                            char_json,
                            kb_md,
                            json_path,
                            md_path,
                            png_path,
                            runtime_paths=game_paths,
                            template_name=self.template_name,
                            game_id=self.game_id,
                            adapter=self,
                        )
                        print(f"  -> OK: {json_path.name} | {md_path.name} | {png_path.name} ({pw}x{ph})")
                        stats["updated"] += 1
                    except Exception as e:
                        print(f"  -> [ERROR] {name}: {e}")
                        stats["failed"] += 1

                    if idx < len(targets) - 1:
                        delay = random.uniform(min_delay, max_delay)
                        print(f"  [SLEEP] {delay:.2f}s")
                        time.sleep(delay)
            finally:
                save_url_manifest(manifest_path, url_manifest)
                browser.close()

        print(
            f"\n[DONE] total={stats['total']}, updated={stats['updated']}, "
            f"skipped={stats['skipped']}, failed={stats['failed']}"
        )
        return stats
