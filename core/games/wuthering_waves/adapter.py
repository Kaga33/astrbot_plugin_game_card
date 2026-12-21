"""《鸣潮》一图流游戏适配器（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import random
import time
import urllib.request
from pathlib import Path
from typing import Any, ClassVar

from ...aliases import normalize_key, safe_filename
from ...dict_cache import card_regressions
from ...models import CatalogEntry, ReadinessResult, apply_char_overrides
from ...paths import (
    DEFAULT_GAME_ID,
    TEMPLATES_DIR,
    GameRuntimePaths,
    RuntimePaths,
    get_runtime_paths,
)
from ...quality import has_profile_mismatch
from ...renderer import (
    create_jinja_env,
    get_template_hash,
    render_and_commit_character,
    render_local_cards,
)
from ..base import BaseGameAdapter
from .parser import (
    CATALOGUE_API_URL,
    HOME_URL,
    SCHEMA_VERSION,
    SKILL_ATTR_MAP,
    catalogue_page,
    fetch_api_on_goto,
    fetch_catalogue_records,
    guide_gaps,
    has_profile_gaps,
    is_char_missing_data,
    needs_recommendation_review,
    parse_character_bundle,
    parse_rarity,
    verified_legacy_view,
)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class WutheringWavesAdapter(BaseGameAdapter):
    """基于库街区《鸣潮》官方 WIKI 的角色一图流适配器。"""

    game_id: ClassVar[str] = DEFAULT_GAME_ID
    display_name: ClassVar[str] = "鸣潮"
    aliases: ClassVar[tuple[str, ...]] = ("鸣潮", "mc", "ww")
    template_name: ClassVar[str] = "card_ww.html"
    icon_filename: ClassVar[str] = "wuthering_waves.png"
    default_theme_rgb: ClassVar[str] = "243, 210, 107"
    schema_version: ClassVar[int] = SCHEMA_VERSION

    def needs_recommendation_review(self, char_json: dict[str, Any]) -> bool:
        return needs_recommendation_review(char_json)

    def needs_profile_update(self, char_json: dict[str, Any]) -> bool:
        """仅对可识别的攻略记录补档，旧的姓名索引及可选图片缺失不触发联网。"""
        if self.needs_recommendation_review(char_json):
            return True
        if not any(k in char_json for k in ("weapons", "echoes", "teams", "materials", "skills")):
            return False
        return has_profile_gaps(char_json)

    def prepare_render_context(
        self,
        render_ctx: dict[str, Any],
        *,
        game_paths: GameRuntimePaths | None = None,
    ) -> dict[str, Any]:
        render_ctx = super().prepare_render_context(render_ctx, game_paths=game_paths)
        view = verified_legacy_view(render_ctx)
        if view is not render_ctx and self.needs_profile_update(render_ctx):
            view["meta"] = {**(view.get("meta") or {}), "guide_pending": True}
        return view

    def block_incomplete_push(self, char_json: dict[str, Any]) -> bool:
        return super().block_incomplete_push(char_json) or bool(guide_gaps(char_json))

    def probe_catalog(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 15.0,
        max_pages: int = 50,
    ) -> list[CatalogEntry]:
        """阶段一：纯 HTTP 请求库街区目录接口，无需启动浏览器。"""
        opener = (
            urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
            if proxy
            else urllib.request.build_opener()
        )
        headers = {
            "User-Agent": _DEFAULT_UA,
            "wiki_type": "9",
            "source": "h5",
            "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Referer": "https://wiki.kurobbs.com/",
        }

        entries: list[CatalogEntry] = []
        seen_ids: dict[str, str] = {}
        seen_names: dict[str, str] = {}
        total = 0
        page_num = 1
        limit = 100

        while True:
            body = f"catalogueId=1105&page={page_num}&limit={limit}".encode("utf-8")
            req = urllib.request.Request(
                CATALOGUE_API_URL,
                data=body,
                headers=headers,
                method="POST",
            )
            with opener.open(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))

            records, reported_total = catalogue_page(payload, expected_page=page_num)
            if total and total != reported_total:
                raise RuntimeError("库街区目录分页不完整，翻页时总数变化")
            total = reported_total

            added_this_page = 0
            for rec in records:
                eid = str(rec.get("entryId") or "").strip()
                name = str(rec.get("name") or "").strip()
                if not eid or not name:
                    continue
                if seen_ids.get(eid, name) != name or seen_names.get(name, eid) != eid:
                    raise RuntimeError("库街区角色目录包含冲突的名称或 ID")
                if eid in seen_ids:
                    continue
                seen_ids[eid] = name
                seen_names[name] = eid
                added_this_page += 1
                rc = rec.get("content") or {}
                entries.append(
                    CatalogEntry(
                        entry_id=eid,
                        name=name,
                        update_at=str(rc.get("updateAt") or ""),
                        rarity=parse_rarity(rc.get("star")),
                        element=SKILL_ATTR_MAP.get(str(rc.get("skillAttr") or ""), ""),
                        icon_url=str(rc.get("contentUrl") or ""),
                        raw=rec,
                    )
                )

            if len(entries) >= total:
                break
            if added_this_page == 0 or page_num >= max(1, int(max_pages)):
                raise RuntimeError(f"库街区目录分页不完整，仅收到 {len(entries)}/{total} 项")
            page_num += 1

        if not entries:
            raise RuntimeError("库街区鸣潮角色目录返回为空，中止本轮探测")
        return entries

    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        missing = guide_gaps(char_json)
        return ReadinessResult(ready=not missing, missing_fields=missing)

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
        """执行鸣潮全量/增量同步，或离线重渲染卡片；返回汇总统计字典。"""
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

        jinja_env = create_jinja_env(TEMPLATES_DIR)
        resolver = self.get_resolver(runtime_paths=root_paths)

        launch_kwargs: dict[str, Any] = {"headless": True}
        if proxy:
            launch_kwargs["proxy"] = {"server": proxy}

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    user_agent=_DEFAULT_UA,
                    locale="zh-CN",
                )
                fetch_page = context.new_page()
                render_page = browser.new_page(
                    viewport={"width": 900, "height": 1200},
                    device_scale_factor=2,
                    offline=True,
                )

                print("[INIT] Opening Kuro Wiki home:", HOME_URL)
                home_resps = fetch_api_on_goto(
                    fetch_page, HOME_URL, ("homepage/getPage", "catalogue/config/getTree")
                )
                fid, resonator_sid, weapon_sid = 1099, 1105, 1106
                for hp in home_resps.get("homepage/getPage") or []:
                    for mod in ((hp.get("data") or {}).get("contentJson") or {}).get("mainModules") or []:
                        if mod.get("title") == "游戏图鉴":
                            for child in (mod.get("content") or {}).get("children") or []:
                                if child.get("name") == "共鸣者":
                                    fid = child.get("parentId", fid)
                                    resonator_sid = child.get("id", resonator_sid)
                                elif child.get("name") == "武器":
                                    weapon_sid = child.get("id", weapon_sid)

                guide_cat_map: dict[str, int] = {}
                for tr in home_resps.get("catalogue/config/getTree") or []:
                    root = tr.get("data") or {}
                    for c in root.get("children") or []:
                        for cc in c.get("children") or []:
                            if cc.get("name") == "角色攻略":
                                for ccc in cc.get("children") or []:
                                    if ccc.get("name") and ccc.get("id"):
                                        guide_cat_map[ccc["name"].strip()] = int(ccc["id"])
                print(f"[INIT] Cached {len(guide_cat_map)} guide categories from tree.")

                print(f"[INIT] Fetching resonator catalog (fid={fid}, sid={resonator_sid})...")
                resonator_records = fetch_catalogue_records(fetch_page, fid, resonator_sid, min_expected=50)
                resonator_by_name = {r["name"]: r for r in resonator_records if r.get("name")}
                if len(resonator_by_name) != len(resonator_records):
                    raise RuntimeError("库街区目录含同名角色或缺名条目，无法唯一核对身份")
                print(f"[INIT] Discovered {len(resonator_records)} resonators.")

                print(f"[INIT] Fetching weapon catalog (fid={fid}, sid={weapon_sid})...")
                weapon_records = fetch_catalogue_records(fetch_page, fid, weapon_sid, min_expected=50)
                weapon_by_id = {str(w["entryId"]): w for w in weapon_records if w.get("entryId")}
                weapon_by_name = {w["name"]: w for w in weapon_records if w.get("name")}
                print(f"[INIT] Cached {len(weapon_records)} weapons.")

                targets = resonator_records
                if chars:
                    all_names = [str(r.get("name") or "") for r in resonator_records if r.get("name")]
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
                    targets = [r for r in targets if normalize_key(r.get("name", "")) in matched_norms]
                if fix_missing:
                    targets = [
                        r for r in targets
                        if is_char_missing_data(
                            game_paths.chars_dir / f"{safe_filename(r.get('name', ''))}.json", template_hash,
                        )
                    ]
                    print(f"[INIT] --fix-missing matched {len(targets)} characters with missing data.")
                if limit > 0:
                    targets = targets[:limit]

                entry_cache: dict[str, dict[str, Any]] = {}
                stats = {"total": len(targets), "updated": 0, "skipped": 0, "failed": 0}

                for idx, rec in enumerate(targets):
                    name = rec.get("name", "")
                    sname = safe_filename(name)
                    json_path = game_paths.chars_dir / f"{sname}.json"
                    png_path = game_paths.cards_dir / f"{sname}.png"
                    md_path = game_paths.kb_docs_dir / f"{sname}.md"
                    rec_upd = (rec.get("content") or {}).get("updateAt")

                    if not force and not fix_missing and json_path.exists() and png_path.exists() and md_path.exists():
                        if json_path.stat().st_size > 0 and png_path.stat().st_size > 0 and md_path.stat().st_size > 0:
                            try:
                                old = json.loads(json_path.read_text(encoding="utf-8"))
                                meta = old.get("meta") or {}
                                if (
                                    not has_profile_mismatch(self.game_id, old, file_stem=sname)
                                    and meta.get("catalog_update_at") == rec_upd
                                    and meta.get("template_hash") == template_hash
                                    and meta.get("schema_version") == SCHEMA_VERSION
                                    and not self.needs_profile_update(old)
                                    and not self.evaluate_quality(old)
                                ):
                                    print(f"[{idx + 1}/{len(targets)}] [SKIP] {name} (up-to-date)")
                                    stats["skipped"] += 1
                                    continue
                            except Exception:
                                pass

                    print(f"[{idx + 1}/{len(targets)}] [SYNC] {name} (entryId={rec.get('entryId')})...")
                    try:
                        char_json, kb_md = parse_character_bundle(
                            context,
                            fetch_page,
                            rec,
                            weapon_by_id,
                            weapon_by_name,
                            resonator_by_name,
                            guide_cat_map,
                            entry_cache,
                            template_hash,
                            runtime_paths=game_paths,
                        )
                        char_json = apply_char_overrides(
                            char_json,
                            self.game_id,
                            name,
                            runtime_overrides_dir=root_paths.overrides_dir,
                        )
                        char_json.setdefault("meta", {})["degraded"] = False
                        issues = self.evaluate_quality(char_json)
                        char_json["meta"]["quality_issues"] = issues
                        char_json["meta"]["degraded"] = bool(issues)
                        char_json["meta"]["guide_pending"] = has_profile_gaps(char_json)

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
                        delay = random.uniform(min_delay, max_delay)
                        print(f"  [SLEEP] {delay:.2f}s")
                        time.sleep(delay)
            finally:
                browser.close()

        print(
            f"\n[DONE] total={stats['total']}, updated={stats['updated']}, "
            f"skipped={stats['skipped']}, failed={stats['failed']}"
        )
        return stats
