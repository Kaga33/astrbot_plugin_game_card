"""《明日方舟：终末地》一图流游戏适配器（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, ClassVar

from playwright.sync_api import sync_playwright

from ...aliases import normalize_key, safe_filename
from ...dict_cache import load_url_manifest, save_url_manifest, should_preserve_existing_card
from ...models import CatalogEntry, ReadinessResult, apply_char_overrides
from ...paths import TEMPLATES_DIR, get_runtime_paths
from ...quality import evaluate_card_quality
from ...renderer import (
    create_jinja_env,
    get_template_hash,
    render_card_png,
    render_local_cards,
    render_single_json,
)
from ..base import BaseGameAdapter
from .sources import (
    SCHEMA_VERSION,
    assemble_endfield_character,
    build_endfield_dictionaries,
    build_endfield_kb_markdown,
    fetch_bwiki_catalog,
    fetch_bwiki_dictionaries,
    fetch_bwiki_gear_index,
    fetch_bwiki_operator_detail,
    fetch_bwiki_weapons_index,
    fetch_prydwen_endfield_character,
    fetch_prydwen_endfield_slugs,
    load_i18n_terms,
    merge_prydwen_catalog_entries,
    resolve_prydwen_slug,
)


def is_endfield_char_missing_data(json_path: Path, expected_template_hash: str) -> bool:
    """判断本地终末地干员 JSON 是否缺失核心攻略字段或模板过期。"""
    if not json_path.is_file() or json_path.stat().st_size == 0:
        return True
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return True
    meta = data.get("meta") or {}
    if meta.get("template_hash") != expected_template_hash:
        return True
    if not (data.get("weapons") or {}).get("items"):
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
                    rarity=int(op.get("rarity") or 5),
                    element=str(op.get("element") or ""),
                    icon_url=str(op.get("icon_url") or ""),
                    raw=op,
                )
            )
        return entries

    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        """攻略就绪门控：校验推荐武器、装备套装/词条与配队是否齐全。"""
        missing: list[str] = []
        if not (char_json.get("weapons") or {}).get("items"):
            missing.append("weapons")

        gear = char_json.get("gear") or {}
        if not (gear.get("sets") or gear.get("pieces") or gear.get("stat_focus")):
            missing.append("gear")

        teams = char_json.get("teams") or {}
        if not ((teams.get("items") or []) or (teams.get("general_note") or "").strip()):
            missing.append("teams")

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
            if stats["failed"] > 0:
                raise SystemExit(1)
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

        jinja_env = create_jinja_env(TEMPLATES_DIR)
        launch_kwargs: dict[str, Any] = {"headless": True}
        if proxy:
            launch_kwargs["proxy"] = {"server": proxy}

        manifest_path = game_paths.assets_dir / ".url_manifest.json"
        url_manifest = load_url_manifest(manifest_path)
        failed_urls: set[str] = set()

        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            try:
                render_page = browser.new_page(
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

                        char_json, kb_md = assemble_endfield_character(
                            op,
                            bwiki_detail,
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
                            issues = self.evaluate_quality(char_json)
                            char_json.setdefault("meta", {})["quality_issues"] = issues
                            char_json["meta"]["degraded"] = bool(issues)

                        old_json: dict[str, Any] | None = None
                        if json_path.is_file() and json_path.stat().st_size > 0:
                            try:
                                loaded_old = json.loads(json_path.read_text(encoding="utf-8"))
                                if isinstance(loaded_old, dict):
                                    old_json = loaded_old
                            except Exception:
                                old_json = None
                        if should_preserve_existing_card(old_json, char_json, game_id=self.game_id):
                            raise RuntimeError(
                                f"新版卡片存在质量缺陷 ({char_json['meta'].get('quality_issues')})，已拒绝覆盖本地完整良品"
                            )

                        json_path.write_text(json.dumps(char_json, ensure_ascii=False, indent=2), encoding="utf-8")
                        md_path.write_text(kb_md, encoding="utf-8")
                        pw, ph = render_card_png(
                            render_page,
                            jinja_env,
                            char_json,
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
        if stats["failed"] > 0:
            raise SystemExit(1)
        return stats

    def ensure_character_card(
        self,
        raw_name: str,
        *,
        force_render: bool = False,
        force_sync: bool = False,
        allow_online_sync: bool = True,
        data_dir: Path | str | None = None,
        proxy: str | None = None,
    ) -> tuple[str, Path]:
        """根据终末地干员名/外号返回对应一图流 PNG 路径；缺失时按需离线渲染或在线抓取。"""
        root_paths = get_runtime_paths(data_dir)
        game_paths = root_paths.for_game(self.game_id)
        resolver = self.get_resolver(runtime_paths=root_paths)
        canonical, card_path, ambiguous = resolver.resolve_card_match(
            raw_name,
            cards_dir=game_paths.cards_dir,
            allow_prefix=True,
            allow_substring=True,
        )
        if not canonical:
            raise ValueError("角色名不能为空")
        if ambiguous:
            raise ValueError(f"匹配到多个相似干员：{'、'.join(ambiguous)}，请补充更完整的干员名。")

        if force_sync:
            if not allow_online_sync:
                raise PermissionError("当前未允许在线抓取同步")
            self.sync_all(chars=[canonical], force=True, data_dir=root_paths.data_dir, proxy=proxy)
            resolved_name, new_card = resolver.resolve_card_path(canonical, cards_dir=game_paths.cards_dir)
            if new_card:
                return resolved_name, new_card
            raise FileNotFoundError(f"在线同步完成，但未找到干员「{canonical}」的数据，请检查名称是否正确。")

        if not force_render and card_path is not None:
            return canonical, card_path

        json_name, json_path, j_amb = resolver.resolve_json_match(
            canonical,
            data_chars_dir=game_paths.chars_dir,
            allow_prefix=True,
            allow_substring=True,
        )
        if j_amb:
            raise ValueError(f"匹配到多个相似干员：{'、'.join(j_amb)}，请补充更完整的干员名。")
        if json_path is not None:
            target_png = game_paths.cards_dir / f"{json_path.stem}.png"
            render_single_json(
                json_path,
                target_png,
                data_dir=root_paths.data_dir,
                game_id=self.game_id,
                template_name=self.template_name,
            )
            return json_name, target_png

        if allow_online_sync:
            self.sync_all(chars=[canonical], data_dir=root_paths.data_dir, proxy=proxy)
            resolved_name, new_card = resolver.resolve_card_path(canonical, cards_dir=game_paths.cards_dir)
            if new_card:
                return resolved_name, new_card

        raise FileNotFoundError(
            f"未找到干员「{raw_name}」（归一化：{canonical}）的本地数据或卡片；"
            "请先执行全量/单角色同步，或确认干员名称。"
        )
