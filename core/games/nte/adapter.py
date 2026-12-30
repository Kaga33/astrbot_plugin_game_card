"""《异环》（Neverness to Everness / NTE）一图流游戏适配器（零 AstrBot 依赖）。"""

from __future__ import annotations

import random
import time
from pathlib import Path
from typing import Any, ClassVar

from ...card_transaction import recover_game
from ...sync_result import read_local_profile
from ...aliases import normalize_key, safe_filename, select_sync_targets
from ...dict_cache import card_regressions, load_url_manifest, save_url_manifest
from ...legacy_guides import unverified_recommendations, verified_guide_view
from ...models import CatalogEntry, ReadinessResult, apply_char_overrides, unique_catalog_entries
from ...paths import TEMPLATES_DIR, GameRuntimePaths, RuntimePaths, get_runtime_paths
from ...quality import evaluate_card_quality, has_invalid_team_members, has_profile_mismatch, nte_guide_gaps
from ...renderer import (
    create_jinja_env,
    get_template_hash,
    render_and_commit_character,
    render_local_cards,
)
from ..base import BaseGameAdapter
from . import cn_guide
from .domestic import allows_card_delivery, fetch_cn_releases, merge_cn_releases
from .everness import enrich_station_profile
from .legacy import legacy_threshold, mixed_targets, retired_stats
from .profile import NteProfiles
from .sources import (
    SCHEMA_VERSION,
    assemble_nte_character,
    build_nte_dictionaries,
    build_nte_kb_markdown,
    fetch_bwiki_catalog,
    fetch_bwiki_char_detail,
    fetch_bwiki_dictionaries,
    fetch_gamekee_cartridge_detail,
    fetch_gamekee_char_detail,
    fetch_gamekee_entry_index,
    fetch_prydwen_nte_arcs,
    fetch_prydwen_nte_catalog,
    fetch_prydwen_nte_character,
    http_get_text,
    load_i18n_terms,
    merge_prydwen_catalog_entries,
    norm_token,
    resolve_prydwen_slug,
)
from .station import fetch_station_profile


def _catalog_entries(chars: list[dict]) -> list[CatalogEntry]:
    """两个阶段使用相同的目录身份约束，历史公告不能单独替代主目录。"""
    entries = unique_catalog_entries([
        CatalogEntry(
            entry_id=str(ch.get("entry_id") or ch.get("name") or ""),
            name=str(ch.get("name") or ""),
            update_at=str(ch.get("update_at") or ""),
            rarity=int(ch.get("rarity") or 0),
            element=str(ch.get("element") or ""),
            icon_url=str(ch.get("icon_url") or ""),
            raw=ch,
            released_at=str(ch.get("cn_released_at") or ""),
        )
        for ch in chars
    ])
    if not entries:
        raise RuntimeError("BWIKI 异环角色目录返回为空，中止本轮操作以防基线漂移")
    return entries


def _merge_catalog(
    bwiki: list[dict], prydwen: list[dict], terms: dict, *, cache_dir: Path,
    proxy: str | None, timeout: float = 15.0, persist: bool = False,
) -> list[dict]:
    merged = merge_prydwen_catalog_entries(bwiki, prydwen, terms)
    withheld: set[str] = set()
    releases = fetch_cn_releases(
        http_get_text, proxy=proxy, timeout=timeout, cache=cache_dir / "cn_releases.json", persist=persist,
        listed={ch["name"] for ch in merged if ch.get("name")}, withheld=withheld,
    )
    # 同一国服角色不能借 BWIKI 建页或国际服先行进入巡检及阶段二目标。
    held = {normalize_key(name) for name in withheld}
    return merge_cn_releases([ch for ch in merged if normalize_key(ch.get("name") or "") not in held], releases)


def _profile_gaps(data: dict[str, Any]) -> list[str]:
    """按实际内容验收，单个装饰图下载失败不触发反复联网。"""
    ch = data.get("character") or {}
    mats = data.get("materials") or {}
    skills = (data.get("skills") or {}).get("priority") or []
    gaps = []
    for group, nodes in (("awakenings", {1, 2, 3, 4, 5, 6}), ("resonances", {3, 6})):
        actual = {x.get("node_num") for x in ch.get(group) or []
                  if isinstance(x, dict) and x.get("title") and x.get("summary")}
        if actual != nodes:
            gaps.append(f"missing_{group}")
    if len({x["slot"] for x in skills if isinstance(x, dict) and x.get("slot") and x.get("name")}) != 4:
        gaps.append("missing_esper_skills")
    if not mats.get("ascension") or not mats.get("skill_upgrade"):
        gaps.append("missing_materials")
    return gaps


def _push_profile_gaps(data: dict) -> list[str]:
    """兼容无节点组的历史攻略，已写入的节点组和国服新档案仍须完整。"""
    meta = data.get("meta") or {}
    ch = data.get("character") or {}
    issues = []
    for issue in _profile_gaps(data):
        has_group = issue in ("missing_awakenings", "missing_resonances") and ch.get(issue.removeprefix("missing_"))
        no_skills = issue == "missing_esper_skills" and not (data.get("skills") or {}).get("priority")
        if (no_skills or has_group or issue in (meta.get("quality_issues") or [])
                or meta.get("cn_notice") or meta.get("cn_guide")):
            issues.append(issue)
    return issues


def _full_profile(profile: dict) -> bool:
    """判断数据源档案是否完整，尚未组装的技能使用英文槽位作为键。"""
    skills = [{"slot": key, "name": item.get("name")} for key, item in (profile.get("skills") or {}).items()]
    return not _profile_gaps({"character": profile, "materials": profile.get("materials"),
                              "skills": {"priority": skills}})


def _select_cn_profile(primary: dict, station: dict) -> dict:
    """中文图鉴补录初期可能只有一半字段。整份选择核心档案，禁止跨人拼接。"""
    if not primary:
        return station
    if (not station or station.get("name") != primary.get("name")
            or any(primary.get(k) and station.get(k) and primary[k] != station[k]
                   for k in ("element", "rarity_grade", "version", "arc_compat"))):
        return primary
    if not _full_profile(primary) and _full_profile(station):
        return {**station, "id": primary.get("id")}
    extra = {key: station[key] for key in ("arc_compat", "console_spec", "version", "en_name")
             if not primary.get(key) and station.get(key)}
    return {**primary, **extra, "station_supplement": True} if extra else primary


def _needs_profile_update(data: dict[str, Any]) -> bool:
    meta = data.get("meta") or {}
    name = (data.get("character") or {}).get("name")
    return (not name or meta.get("schema_version") != SCHEMA_VERSION or bool(meta.get("nte_rate_pending"))
            or bool(meta.get("guide_pending")) or bool(_cn_guide_gaps(data))
            or not (data.get("arcs") or {}).get("items")
            or has_invalid_team_members(data) or mixed_targets(data) or cn_guide.changed(data)
            or meta.get("profile_name") != name or bool(_profile_gaps(data)))


def _cn_guide_gaps(data: dict[str, Any]) -> list[str]:
    """国服先行档案转为攻略前，须有实际配装、加点、四人编队和可核实的测算。"""
    meta = data.get("meta") or {}
    gaps = nte_guide_gaps(data) if meta.get("cn_notice") or meta.get("cn_guide") else []
    if meta.get("cn_guide"):
        sets = (data.get("cartridges") or {}).get("sets") or []
        if any(not isinstance(s, dict) or not (s.get("two_pc") and s.get("four_pc")) for s in sets):
            gaps.append("cartridge_effects")
        if meta.get("cn_assets_pending"):
            gaps.append("cn_assets_pending")
    return gaps


def is_nte_char_missing_data(json_path: Path, expected_template_hash: str) -> bool:
    """判断本地《异环》角色 JSON 是否缺失核心攻略字段或模板过期。"""
    data = read_local_profile(json_path)
    if data is None:
        return True
    if has_profile_mismatch("nte", data, file_stem=json_path.stem):
        return True
    meta = data.get("meta") or {}
    if meta.get("template_hash") != expected_template_hash or _needs_profile_update(data):
        return True
    carts = data.get("cartridges") or {}
    if not (carts.get("sets") or carts.get("main_stats") or carts.get("sub_stats")):
        return True
    teams = data.get("teams") or {}
    if not (teams.get("items") or (teams.get("general_note") or "").strip()):
        return True
    if evaluate_card_quality("nte", data):
        return True
    return False


class NteAdapter(BaseGameAdapter):
    """使用 NTE DB、BWIKI、GameKee 与 Prydwen 公开数据的《异环》适配器。"""

    game_id: ClassVar[str] = "nte"
    display_name: ClassVar[str] = "异环"
    aliases: ClassVar[tuple[str, ...]] = (
        "异环",
        "yh",
        "nte",
        "yihuan",
        "neverness",
    )
    template_name: ClassVar[str] = "card_nte.html"
    icon_filename: ClassVar[str] = "nte.png"
    default_theme_rgb: ClassVar[str] = "181, 116, 245"
    schema_version: ClassVar[int] = SCHEMA_VERSION

    def needs_profile_update(self, char_json: dict[str, Any]) -> bool:
        return _needs_profile_update(char_json)

    def needs_recommendation_review(self, char_json: dict[str, Any]) -> bool:
        return unverified_recommendations(self.game_id, char_json) or has_invalid_team_members(char_json)

    def needs_display_review(self, char_json: dict[str, Any]) -> bool:
        return self.needs_recommendation_review(char_json) or mixed_targets(char_json)

    def prepare_render_context(
        self, render_ctx: dict[str, Any], *, game_paths: GameRuntimePaths | None = None,
    ) -> dict[str, Any]:
        view = verified_guide_view(self.game_id, render_ctx)
        if mixed_targets(view):
            view = {**view, "meta": {**(view.get("meta") or {}), "guide_pending": True}, "graduation_stats": {}}
        elif unverified_recommendations(self.game_id, render_ctx):
            # verified_guide_view 已隔离旧版展示副本，原始资料和采集时间保持不变。
            for row in (view.get("graduation_stats") or {}).get("items") or []:
                if value := legacy_threshold(row):
                    row["value"] = value
                    # 同版历史记录未区分无来源的默认词条和真实排序，待同步后再展示。
                    if carts := view.get("cartridges"):
                        carts.pop("main_stats", None)
                        carts.pop("sub_stats", None)
        return super().prepare_render_context(view, game_paths=game_paths)

    def profile_check_is_current(self, char_json: dict[str, Any]) -> bool:
        return not cn_guide.changed(char_json)

    def allows_card_delivery(self, name: str, runtime_paths: RuntimePaths) -> bool:
        cache = runtime_paths.for_game(self.game_id).data_dir / "cache" / "cn_releases.json"
        return allows_card_delivery(name, cache)

    def probe_catalog_for_runtime(
        self, *, runtime_paths: RuntimePaths, proxy: str | None = None, timeout: float = 15.0,
    ) -> list[CatalogEntry]:
        return self.probe_catalog(runtime_paths=runtime_paths, proxy=proxy, timeout=timeout)

    def probe_catalog(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 15.0,
        runtime_paths: RuntimePaths | None = None,
    ) -> list[CatalogEntry]:
        """仅通过公开 HTTP 目录与国服开放公告发现角色，不因预告或剧情提前收录。"""
        chars = fetch_bwiki_catalog(proxy=proxy, timeout=timeout)
        chars = [e.raw for e in _catalog_entries(chars)]
        try:
            prydwen_chars = fetch_prydwen_nte_catalog(proxy=proxy, timeout=timeout)
        except Exception:
            prydwen_chars = []
        gp = (runtime_paths or get_runtime_paths(auto_migrate=False)).for_game(self.game_id)
        chars = _merge_catalog(
            chars, prydwen_chars, load_i18n_terms(), cache_dir=gp.data_dir / "cache",
            proxy=proxy, timeout=timeout,
        )
        return _catalog_entries(chars)

    @staticmethod
    def _guide_gaps(char_json: dict[str, Any]) -> list[str]:
        missing = _cn_guide_gaps(char_json)
        if unverified_recommendations("nte", char_json):
            missing.append("unverified_recommendations")
        if mixed_targets(char_json):
            missing.append("mixed_graduation_stats")
        if (char_json.get("meta") or {}).get("guide_pending"):
            missing.append("guide_pending")
        missing.extend(_push_profile_gaps(char_json))
        if not (char_json.get("arcs") or {}).get("items"):
            missing.append("arcs")

        carts = char_json.get("cartridges") or {}
        if not (carts.get("sets") or carts.get("main_stats") or carts.get("sub_stats")):
            missing.append("cartridges")

        teams = char_json.get("teams") or {}
        if not ((teams.get("items") or []) or (teams.get("general_note") or "").strip()):
            missing.append("teams")
        elif has_invalid_team_members(char_json):
            missing.append("invalid_team_members")

        return missing

    def block_incomplete_push(self, char_json: dict[str, Any]) -> bool:
        return bool(self._guide_gaps(char_json) or (char_json.get("meta") or {}).get("degraded"))

    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        """检查配装、配队与技能，防止历史记录中残缺的觉醒组被视为完整。"""
        missing = self._guide_gaps(char_json)
        for issue in self.evaluate_quality(char_json):
            if issue not in missing:
                missing.append(issue)

        return ReadinessResult(ready=len(missing) == 0, missing_fields=missing)

    def sync_all(
        self,
        *,
        chars: list[str] | None = None,
        exact_char: bool = False,
        limit: int = 0,
        force: bool = False,
        fix_missing: bool = False,
        render_only: bool = False,
        min_delay: float = 1.5,
        max_delay: float = 3.0,
        data_dir: Path | str | None = None,
        proxy: str | None = None,
    ) -> dict[str, Any]:
        """执行《异环》全量/增量同步或离线重渲染；返回统计字典。"""
        root_paths = get_runtime_paths(data_dir)
        game_paths = root_paths.for_game(self.game_id)
        game_paths.ensure_dirs()
        recover_game(game_paths)
        template_hash = get_template_hash(self.get_template_path())

        if exact_char and render_only:
            raise ValueError("单人目录核验不能与离线重绘同时使用")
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
        print("[INIT] Fetching BWIKI NTE character catalog...")
        bwiki_catalog = [e.raw for e in _catalog_entries(fetch_bwiki_catalog(proxy=proxy))]
        print(f"[INIT] Discovered {len(bwiki_catalog)} characters in BWIKI catalog.")

        print("[INIT] Fetching BWIKI NTE arcs & cartridges dictionaries...")
        bwiki_arcs, bwiki_cartridges = fetch_bwiki_dictionaries(
            proxy=proxy,
            cache_path=game_paths.data_dir / "cache" / "bwiki_dicts.json",
        )

        gk_index = fetch_gamekee_entry_index(
            proxy=proxy,
            cache_path=game_paths.data_dir / "cache" / "gamekee_index.json",
        )
        # 若 BWIKI 迪亚波罗斯等卡带缺少中文描述，尝试用 GameKee 补全
        for cart_name, cid in (gk_index.get("cartridges_by_name") or {}).items():
            bw_c = bwiki_cartridges.get(cart_name)
            if isinstance(bw_c, dict) and not (bw_c.get("two_pc") or bw_c.get("four_pc")):
                try:
                    gk_c = fetch_gamekee_cartridge_detail(cid, proxy=proxy)
                    if gk_c.get("two_pc"):
                        bw_c["two_pc"] = gk_c["two_pc"]
                    if gk_c.get("four_pc"):
                        bw_c["four_pc"] = gk_c["four_pc"]
                except Exception as exc:
                    print(f"[WARN] GameKee cartridge detail failed for {cart_name}: {exc}")

        prydwen_chars: list[dict[str, Any]] = []
        try:
            print("[INIT] Fetching Prydwen NTE character catalog...")
            prydwen_chars = fetch_prydwen_nte_catalog(proxy=proxy)
            print(f"[INIT] Discovered {len(prydwen_chars)} Prydwen NTE entries.")
        except Exception as e:
            print(f"[WARN] Prydwen NTE catalog failed (fallback active): {e}")

        prydwen_arcs = fetch_prydwen_nte_arcs(
            proxy=proxy,
            cache_path=game_paths.data_dir / "cache" / "prydwen_arcs.json",
        )

        cache_dir = game_paths.data_dir / "cache"
        catalog = _merge_catalog(
            bwiki_catalog, prydwen_chars, terms, cache_dir=cache_dir, proxy=proxy, persist=True,
        )
        catalog = [e.raw for e in _catalog_entries(catalog)]
        print(f"[INIT] Merged {len(catalog)} NTE characters including verified CN releases.")
        dicts = build_nte_dictionaries(
            catalog,
            bwiki_arcs,
            bwiki_cartridges,
            prydwen_arcs=prydwen_arcs,
            terms=terms,
        )

        resolver = self.get_resolver(runtime_paths=root_paths)
        targets = select_sync_targets(catalog, resolver, chars, exact_char=exact_char)
        if fix_missing:
            targets = [
                ch
                for ch in targets
                if is_nte_char_missing_data(
                    game_paths.chars_dir / f"{safe_filename(ch.get('name', ''))}.json",
                    template_hash,
                )
            ]
            print(f"[INIT] --fix-missing matched {len(targets)} NTE characters.")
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
        profiles = NteProfiles(game_paths.data_dir / "cache", http_get_text, proxy)

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            try:
                render_page = browser.new_page(
                    offline=True,
                    viewport={"width": 900, "height": 1200},
                    device_scale_factor=2,
                )

                for idx, ch in enumerate(targets):
                    name = ch.get("name", "")
                    sname = safe_filename(name)
                    json_path = game_paths.chars_dir / f"{sname}.json"
                    png_path = game_paths.cards_dir / f"{sname}.png"
                    md_path = game_paths.kb_docs_dir / f"{sname}.md"
                    rec_upd = ch.get("update_at")

                    if not force and not fix_missing and self.can_skip_sync(
                        json_path, png_path, md_path, entry_id=ch.get("entry_id"),
                        update_at=rec_upd, template_hash=template_hash,
                    ):
                        print(f"[{idx + 1}/{len(targets)}] [SKIP] {name} (up-to-date)")
                        stats["skipped"] += 1
                        continue

                    print(f"[{idx + 1}/{len(targets)}] [SYNC] {name} (page_id={ch.get('entry_id')})...")
                    try:
                        bwiki_detail: dict[str, Any] = {}
                        if not str(ch.get("entry_id") or "").startswith(("prydwen:", "cn:")):
                            try:
                                bwiki_detail = fetch_bwiki_char_detail(name, proxy=proxy)
                            except Exception as e:
                                print(f"  -> [WARN] BWIKI detail failed for {name}: {e}")

                        try:
                            profile = profiles.fetch(name)
                        except Exception as exc:
                            # 新增图鉴只负责补充资料，原有中文词典的强制校验仍在初始化阶段执行。
                            print(f"  -> [WARN] NTE DB 资料不可用，回退其他来源 {name} ({exc})")
                            profile = {}
                        if not profile or (ch.get("cn_notice") and
                                           (not _full_profile(profile) or not profile.get("arc_compat"))):
                            station = fetch_station_profile(name, http_get_text, proxy=proxy, cache_dir=cache_dir)
                            profile = _select_cn_profile(profile, station)
                        if ch.get("cn_notice") and profile.get("station"):
                            enrich_station_profile(profile, terms, http_get_text, cache_dir=cache_dir, proxy=proxy)
                        gamekee_detail: dict[str, Any] = {}
                        gk_cid = (gk_index.get("chars_by_name") or {}).get(name, 0)
                        if gk_cid and not profile:
                            try:
                                gamekee_detail = fetch_gamekee_char_detail(gk_cid, expected_name=name, proxy=proxy)
                            except Exception as e:
                                print(f"  -> [WARN] GameKee detail failed for {name}: {e}")

                        prydwen_data: dict[str, Any] = {}
                        prydwen_err = ""
                        p_slug = resolve_prydwen_slug(name, ch, prydwen_chars, terms)
                        if not p_slug and profile.get("en_name"):
                            # 尚无静态译名时，要求中英双语档案与目录精确唯一对应。
                            en = norm_token(profile["en_name"])
                            matches = [it["slug"] for it in prydwen_chars if it.get("slug") and en
                                       and norm_token(it.get("name") or it["slug"]) == en]
                            if len(matches) == 1 and dicts["char_en_to_zh"].get(norm_token(matches[0]), name) == name:
                                p_slug = matches[0]
                                dicts["char_en_to_zh"][norm_token(p_slug)] = name
                        if p_slug:
                            try:
                                prydwen_data = fetch_prydwen_nte_character(p_slug, proxy=proxy)
                                if (prydwen_data.get("character") or {}).get("slug") != p_slug:
                                    prydwen_data = {}
                                    raise ValueError("Prydwen 角色详情与请求不一致")
                                states = [it.get("is_upcoming") for it in prydwen_chars if it.get("slug") == p_slug]
                                # 链接只能核对角色，国服公告不能替代国际服的正式标记。
                                confirmed = len(states) == 1 and states[0] is False
                                if any(v is True for v in states) or (ch.get("cn_notice") and not confirmed):
                                    prydwen_data = {"character": {**prydwen_data["character"], "is_upcoming": True}}
                            except Exception as e:
                                prydwen_err = str(e)
                                print(f"  -> [WARN] Prydwen fetch failed for {name} ({p_slug}): {e}")

                        if not (profile or bwiki_detail or prydwen_data or gamekee_detail):
                            err_hint = f"（Prydwen: {prydwen_err}）" if prydwen_err else ""
                            raise RuntimeError(f"所有来源均未能获取 {name} 详情数据{err_hint}")

                        guide = {}
                        character_dicts = dicts
                        if ch.get("cn_notice") and profile:
                            # 仅用于校对配队。不要把图鉴里的其他人加入目录、推送或同步目标。
                            roster = dict(dicts["char_by_name"])
                            for teammate, icon in profiles.teammate_icons().items():
                                roster[teammate] = {**roster.get(teammate, {}), "team_icon": icon}
                            guide = cn_guide.load_guide(
                                ch, profile, roster, get_text=http_get_text, cache_dir=cache_dir, proxy=proxy,
                            )
                            if guide:
                                character_dicts = {**dicts, "char_by_name": roster}
                        if profile and not profile.get("arc_icon") and (profile.get("station") or guide):
                            try:
                                profile["arc_icon"] = profiles.arc_class_icon(profile.get("arc_compat") or guide.get("arc_class", ""))
                            except Exception as exc:
                                print(f"  -> [WARN] {name} 的弧盘类型图标暂不可用 ({exc})")
                        char_json, kb_md = assemble_nte_character(
                            ch,
                            bwiki_detail,
                            gamekee_detail,
                            prydwen_data,
                            character_dicts,
                            terms,
                            profile=profile,
                            domestic_guide=guide,
                            lookup_arc=profiles.arc if profile else None,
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
                        # 所有来源与人工修订合并后才能判断是否适合自动推送。
                        meta = char_json.setdefault("meta", {})
                        meta["degraded"] = False
                        issues = self.evaluate_quality(char_json) + _profile_gaps(char_json)
                        meta["quality_issues"] = issues
                        meta["degraded"] = bool(issues)
                        if ch.get("cn_notice"):
                            if not (char_json.get("skills") or {}).get("priority"):
                                raise RuntimeError("国服已开放，尚无可核实的角色技能，保留旧卡并等待补齐")
                            if not self.check_guide_readiness(char_json).ready:
                                meta["guide_pending"] = True
                        if meta.get("overrides_applied") or meta.get("guide_pending"):
                            kb_md = build_nte_kb_markdown(char_json)

                        old_json = read_local_profile(json_path)
                        if archived := retired_stats(old_json, char_json):
                            char_json["cartridges"]["legacy_stats"] = archived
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
