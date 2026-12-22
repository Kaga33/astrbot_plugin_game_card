"""《明日方舟：终末地》一图流游戏适配器（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, ClassVar

from ...aliases import normalize_key, safe_filename
from ...dict_cache import card_regressions, load_url_manifest, save_url_manifest
from ...legacy_guides import unverified_recommendations, verified_guide_view
from ...models import CatalogEntry, ReadinessResult, apply_char_overrides
from ...paths import TEMPLATES_DIR, GameRuntimePaths, get_runtime_paths
from ...quality import evaluate_card_quality, has_invalid_team_members, has_profile_mismatch
from ...renderer import (
    create_jinja_env,
    get_template_hash,
    render_and_commit_character,
    render_local_cards,
)
from ..base import BaseGameAdapter
from .profile import fetch_cep_index, supplement_operator
from .sources import (
    SCHEMA_VERSION,
    assemble_endfield_character,
    build_endfield_dictionaries,
    build_endfield_kb_markdown,
    fetch_bwiki_catalog,
    fetch_bwiki_dictionaries,
    fetch_bwiki_operator_detail,
    fetch_prydwen_endfield_character,
    fetch_prydwen_endfield_slugs,
    load_i18n_terms,
    merge_prydwen_catalog_entries,
    profile_text,
    resolve_prydwen_slug,
)


def _profile_gaps(data: dict[str, Any]) -> list[str]:
    """仅判断资料本身，不把某个补充来源当作推送的必要条件。"""
    ch = data.get("character") or {}
    skills = [s for s in (data.get("skills") or {}).get("priority") or [] if isinstance(s, dict)]
    pots = [p for p in ch.get("potentials") or [] if isinstance(p, dict)]
    gaps = []
    if not ch.get("role_comment") or not ch.get("faction"):
        gaps.append("missing_operator_profile")
    if len({s.get("slot") for s in skills if s.get("name") and s["name"] != s.get("slot")}) != 4:
        gaps.append("missing_operator_skills")
    meta = data.get("meta") or {}
    expected = {1, 2, 3, 4, 5}
    if (ch.get("name") == "管理员" and meta.get("operator_id") == "chr_9000_endmin"
            and meta.get("cep_pending_potential") == 5 and "CEP" in (meta.get("profile_sources") or [])):
        expected.remove(5)
    complete = {p.get("node_num") for p in pots if profile_text(p.get("title")) and profile_text(p.get("summary"))}
    if complete != expected or len(pots) != len(expected):
        gaps.append("missing_operator_potentials")
    return gaps


def _needs_profile_update(data: dict[str, Any]) -> bool:
    """资料升级和缺项修复共用，缺单张可选图标不触发在线更新。"""
    ch = data.get("character") or {}
    materials = data.get("materials") or {}
    return (
        bool(_profile_gaps(data)) or bool((data.get("meta") or {}).get("cep_pending_potential"))
        or unverified_recommendations("endfield", data) or has_invalid_team_members(data)
        or not (data.get("weapons") or {}).get("items")
        or not ch.get("main_stat") or not ch.get("sub_stat")
        or not all(materials.get(k) for k in ("elite_materials", "skill_materials", "mastery_materials"))
    )


def is_endfield_char_missing_data(json_path: Path, expected_template_hash: str) -> bool:
    """判断本地终末地干员 JSON 是否缺失核心攻略字段或模板过期。"""
    if not json_path.is_file() or json_path.stat().st_size == 0:
        return True
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return True
    if not isinstance(data, dict):
        return True
    if has_profile_mismatch("endfield", data, file_stem=json_path.stem):
        return True
    meta = data.get("meta") or {}
    if meta.get("template_hash") != expected_template_hash or _needs_profile_update(data):
        return True
    gear = data.get("gear") or {}
    if not (gear.get("sets") or gear.get("pieces") or gear.get("stat_focus")):
        return True
    teams = data.get("teams") or {}
    if not (teams.get("items") or (teams.get("general_note") or "").strip()):
        return True
    if evaluate_card_quality("endfield", data):
        return True
    return False


class EndfieldAdapter(BaseGameAdapter):
    """基于 BWIKI 终末地 + Prydwen Endfield 零 Token 混合管线的适配器。"""

    game_id: ClassVar[str] = "endfield"
    display_name: ClassVar[str] = "明日方舟：终末地"
    aliases: ClassVar[tuple[str, ...]] = (
        "终末地",
        "zmd",
        "endfield",
        "明日方舟终末地",
        "明日方舟：终末地",
    )
    template_name: ClassVar[str] = "card_endfield.html"
    icon_filename: ClassVar[str] = "endfield.png"
    default_theme_rgb: ClassVar[str] = "245, 224, 66"
    schema_version: ClassVar[int] = SCHEMA_VERSION

    def needs_profile_update(self, char_json: dict[str, Any]) -> bool:
        return _needs_profile_update(char_json)

    def needs_recommendation_review(self, char_json: dict[str, Any]) -> bool:
        return unverified_recommendations(self.game_id, char_json) or has_invalid_team_members(char_json)

    def prepare_render_context(
        self, render_ctx: dict[str, Any], *, game_paths: GameRuntimePaths | None = None,
    ) -> dict[str, Any]:
        view = verified_guide_view(self.game_id, render_ctx)
        return super().prepare_render_context(view, game_paths=game_paths)

    def probe_catalog(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 15.0,
    ) -> list[CatalogEntry]:
        """阶段一：纯 HTTP 探测 BWIKI + Prydwen 终末地干员目录与修订指纹（零 Playwright）。"""
        ops = fetch_bwiki_catalog(proxy=proxy, timeout=timeout)
        if not ops:
            raise RuntimeError("BWIKI 终末地干员目录返回为空，中止本轮探测以防基线漂移")
        try:
            prydwen_slugs = fetch_prydwen_endfield_slugs(proxy=proxy, timeout=timeout)
            ops = merge_prydwen_catalog_entries(ops, prydwen_slugs, load_i18n_terms())
        except Exception:
            pass
        entries: list[CatalogEntry] = []
        for op in ops:
            entries.append(
                CatalogEntry(
                    entry_id=str(op.get("entry_id") or op.get("name") or ""),
                    name=str(op.get("name") or ""),
                    update_at=str(op.get("update_at") or ""),
                    rarity=int(op.get("rarity") or 0),
                    element=str(op.get("element") or ""),
                    icon_url=str(op.get("icon_url") or ""),
                    raw=op,
                )
            )
        return entries

    @staticmethod
    def _guide_gaps(char_json: dict[str, Any]) -> list[str]:
        missing = _profile_gaps(char_json)
        if unverified_recommendations("endfield", char_json):
            missing.append("unverified_recommendations")
        if (char_json.get("meta") or {}).get("guide_pending"):
            missing.append("guide_pending")
        if not (char_json.get("weapons") or {}).get("items"):
            missing.append("weapons")

        gear = char_json.get("gear") or {}
        if not (gear.get("sets") or gear.get("pieces") or gear.get("stat_focus")):
            missing.append("gear")

        teams = char_json.get("teams") or {}
        if not ((teams.get("items") or []) or (teams.get("general_note") or "").strip()):
            missing.append("teams")
        elif has_invalid_team_members(char_json):
            missing.append("invalid_team_members")

        return missing

    def block_incomplete_push(self, char_json: dict[str, Any]) -> bool:
        return bool(self._guide_gaps(char_json) or (char_json.get("meta") or {}).get("degraded"))

    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        """攻略就绪门控：校验推荐武器、装备套装/词条与配队是否齐全。"""
        missing = self._guide_gaps(char_json)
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
        """执行《明日方舟：终末地》全量/增量同步或离线重渲染；返回统计字典。"""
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
        print("[INIT] Fetching BWIKI Endfield operator catalog...")
        bwiki_catalog = fetch_bwiki_catalog(proxy=proxy)
        print(f"[INIT] Discovered {len(bwiki_catalog)} operators in BWIKI catalog.")

        print("[INIT] Fetching BWIKI Endfield weapons & gear dictionaries...")
        bwiki_weapons, bwiki_gear = fetch_bwiki_dictionaries(
            proxy=proxy,
            cache_path=game_paths.data_dir / "cache" / "bwiki_dicts.json",
        )

        prydwen_slugs: list[str] = []
        try:
            print("[INIT] Fetching Prydwen Endfield character catalog...")
            prydwen_slugs = fetch_prydwen_endfield_slugs(proxy=proxy)
            print(f"[INIT] Discovered {len(prydwen_slugs)} Prydwen Endfield slugs.")
        except Exception as e:
            print(f"[WARN] Prydwen Endfield catalog failed (fallback active): {e}")

        catalog = merge_prydwen_catalog_entries(bwiki_catalog, prydwen_slugs, terms)
        dicts = build_endfield_dictionaries(catalog, bwiki_weapons, bwiki_gear, terms)

        resolver = self.get_resolver(runtime_paths=root_paths)
        targets = catalog
        if chars:
            all_names = [str(op.get("name") or "") for op in catalog if op.get("name")]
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
            targets = [op for op in targets if normalize_key(op.get("name", "")) in matched_norms]
        if fix_missing:
            targets = [
                op
                for op in targets
                if is_endfield_char_missing_data(
                    game_paths.chars_dir / f"{safe_filename(op.get('name', ''))}.json",
                    template_hash,
                )
            ]
            print(f"[INIT] --fix-missing matched {len(targets)} Endfield operators.")
        if limit > 0:
            targets = targets[:limit]

        stats = {"total": len(targets), "updated": 0, "skipped": 0, "failed": 0}
        if not targets:
            return stats

        profile_cache = game_paths.data_dir / "cache" / "profiles"
        profile_index: dict[str, str] | None = None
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
                    offline=True,
                    viewport={"width": 900, "height": 1200},
                    device_scale_factor=2,
                )

                for idx, op in enumerate(targets):
                    name = op.get("name", "")
                    sname = safe_filename(name)
                    json_path = game_paths.chars_dir / f"{sname}.json"
                    png_path = game_paths.cards_dir / f"{sname}.png"
                    md_path = game_paths.kb_docs_dir / f"{sname}.md"
                    rec_upd = op.get("update_at")

                    if not force and not fix_missing and json_path.exists() and png_path.exists() and md_path.exists():
                        if json_path.stat().st_size > 0 and png_path.stat().st_size > 0 and md_path.stat().st_size > 0:
                            try:
                                old = json.loads(json_path.read_text(encoding="utf-8"))
                                meta = old.get("meta") or {}
                                if (
                                    meta.get("catalog_update_at") == rec_upd
                                    and meta.get("template_hash") == template_hash
                                    and meta.get("schema_version") == SCHEMA_VERSION
                                    and not has_profile_mismatch(self.game_id, old, file_stem=sname)
                                    and not self.needs_profile_update(old)
                                    and not self.evaluate_quality(old)
                                ):
                                    print(f"[{idx + 1}/{len(targets)}] [SKIP] {name} (up-to-date)")
                                    stats["skipped"] += 1
                                    continue
                            except Exception:
                                pass

                    print(f"[{idx + 1}/{len(targets)}] [SYNC] {name} (page_id={op.get('entry_id')})...")
                    try:
                        bwiki_detail: dict[str, Any] = {}
                        if not str(op.get("entry_id") or "").startswith("prydwen:"):
                            try:
                                bwiki_detail = fetch_bwiki_operator_detail(name, proxy=proxy)
                            except Exception as e:
                                print(f"  -> [WARN] BWIKI detail failed for {name}: {e}")

                        prydwen_data: dict[str, Any] = {}
                        p_slug = resolve_prydwen_slug(name, op, prydwen_slugs, terms)
                        if p_slug:
                            try:
                                prydwen_data = fetch_prydwen_endfield_character(p_slug, proxy=proxy)
                            except Exception as e:
                                print(f"  -> [WARN] Prydwen fetch failed for {name} ({p_slug}): {e}")

                        if not bwiki_detail and not prydwen_data:
                            raise RuntimeError(f"BWIKI 与 Prydwen 均未能获取 {name} 详情数据")

                        if profile_index is None:
                            profile_index = fetch_cep_index(profile_cache, proxy)
                        detail = supplement_operator(
                            name, bwiki_detail, p_slug, profile_index, terms, profile_cache, proxy,
                        )
                        char_json, kb_md = assemble_endfield_character(
                            op,
                            detail,
                            prydwen_data,
                            dicts,
                            terms,
                            template_hash=template_hash,
                            catalog_update_at=str(rec_upd or ""),
                            game_paths=game_paths,
                            proxy=proxy,
                            url_manifest=url_manifest,
                            failed_urls=failed_urls,
                        )
                        char_json = apply_char_overrides(
                            char_json,
                            self.game_id,
                            name,
                            runtime_overrides_dir=root_paths.overrides_dir,
                        )
                        if (char_json.get("meta") or {}).get("overrides_applied"):
                            kb_md = build_endfield_kb_markdown(char_json)
                        # 各来源及人工覆盖均已尝试。首次缺资料仍可生成真实内容，禁止以残卡推送或覆盖良品。
                        meta = char_json.setdefault("meta", {})
                        meta["degraded"] = False
                        issues = self.evaluate_quality(char_json) + _profile_gaps(char_json)
                        meta["quality_issues"] = issues
                        meta["degraded"] = bool(issues)

                        old_json: dict[str, Any] | None = None
                        if json_path.is_file() and json_path.stat().st_size > 0:
                            try:
                                loaded_old = json.loads(json_path.read_text(encoding="utf-8"))
                                if isinstance(loaded_old, dict):
                                    old_json = loaded_old
                            except Exception:
                                old_json = None
                        regressions = card_regressions(old_json, char_json, game_id=self.game_id)
                        if regressions:
                            raise RuntimeError(
                                f"新资料存在缺项 ({', '.join(regressions)})，已保留旧卡"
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
                        delay = random.uniform(max(min_delay, 1.5), max(max_delay, 2.0))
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
