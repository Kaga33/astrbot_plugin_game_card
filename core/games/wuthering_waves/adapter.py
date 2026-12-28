"""《鸣潮》一图流游戏适配器（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import random
import time
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Any, ClassVar

from ...aliases import normalize_key, safe_filename, select_sync_targets
from ...card_transaction import recover_game
from ...dict_cache import card_regressions
from ...models import CatalogEntry, ReadinessResult, apply_char_overrides, unique_catalog_entries
from ...paths import (
    DEFAULT_GAME_ID,
    TEMPLATES_DIR,
    GameRuntimePaths,
    RuntimePaths,
    get_runtime_paths,
)
from ...preview_state import Hold, PreviewCheck, scheduled_identity
from ...renderer import (
    create_jinja_env,
    get_template_hash,
    render_and_commit_character,
    render_local_cards,
)
from ...sync_result import read_local_profile
from ..base import BaseGameAdapter, CardDeliveryHeld
from .parser import (
    CATALOGUE_API_URL,
    HOME_URL,
    SCHEMA_VERSION,
    SKILL_ATTR_MAP,
    _check_character_entry,
    _success,
    catalogue_page,
    fetch_api_on_goto,
    fetch_catalogue_records,
    find_topic_id,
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
_WIKI_HEADERS = {
    "User-Agent": _DEFAULT_UA,
    "wiki_type": "9",
    "source": "h5",
    "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
    "Referer": "https://wiki.kurobbs.com/",
}
_CN_TIME = timezone(timedelta(hours=8))
_PREVIEW_ERRORS = (OSError, HTTPException, AttributeError, KeyError, TypeError, ValueError)
_PREVIEW_API = "https://api.kurobbs.com/wiki/core/catalogue/"


def _wiki_opener(proxy: str | None):
    if proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener()


def _other_marker(entry: CatalogEntry) -> bool:
    """库街区类型 3 也用于已实装角色。它本身既不能确认前瞻，也不能解除前瞻。"""
    content = entry.raw.get("content") if isinstance(entry.raw, dict) else None
    if not isinstance(content, dict) or content.get("showTeaserIcon") is not True:
        return False
    link = content.get("linkConfig")
    return (content.get("showTeaserIconNum") == 3 and not entry.raw.get("invalid")
            and str(entry.raw.get("entryId")) == entry.entry_id and content.get("title") == entry.name
            and isinstance(link, dict) and str(link.get("entryId")) == entry.entry_id)


def _active_teaser(entry: CatalogEntry, now_cn: datetime, *, held: bool) -> bool | None:
    """True 需核对专题。已知预告不能只因角标过期、关闭或换成其他类型而解除。"""
    try:
        raw = entry.raw
        content = raw.get("content") or {}
        dates = content.get("teaserDateRange")
        no_marker = content.get("showTeaserIcon") is None and (not dates or dates == ["", ""])
        if (raw.get("invalid") or ("entryId" in raw and str(raw["entryId"]) != entry.entry_id)
                or (content.get("title") and content["title"] != entry.name)
                or (content.get("linkConfig") and str(content["linkConfig"]["entryId"]) != entry.entry_id)):
            return None
        if no_marker and not held:
            return False
        if "entryId" not in raw:
            return None
        if (held and (not content.get("linkConfig") or content.get("title") != entry.name)):
            return None
        if no_marker or (held and (_other_marker(entry) or content.get("showTeaserIcon") is False)):
            # 旧预告在正式上线后可能直接移除角标，仅由同名正式专题解锁。
            return True
        if content.get("showTeaserIcon") is False:
            return False
        number = content.get("showTeaserIconNum")
        if (not entry.entry_id.isascii() or not entry.entry_id.isdigit() or not content.get("linkConfig")
                or content.get("title") != entry.name or content.get("showTeaserIcon") is not True
                or type(number) is not int or number not in (1, 2)):
            return None
        start, end = (datetime.strptime(t, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_CN_TIME)
                      for t in content["teaserDateRange"])
        if start >= end or now_cn < start:
            return None
        return held or now_cn < end
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _topic_names(tree: dict[str, Any]) -> frozenset[str]:
    guides, = [
        section["children"] for group in tree["children"] for section in group.get("children") or []
        if section.get("name") == "角色攻略"
    ]
    names = frozenset(normalize_key(row["name"]) for row in guides if row.get("id"))
    # 沿用阶段二共鸣者目录的最低规模，避免将空树、截断或异常重复当作缺专题。
    if len(names) < 50 or len(names) != len(guides) or "" in names:
        raise ValueError("角色攻略目录不完整")
    return names


def _preview_data(payload: dict[str, Any]) -> dict[str, Any]:
    if not _success(payload) or payload.get("success") is not True:
        raise ValueError("库街区预告核对失败")
    return payload["data"]


@dataclass
class _SyncReview:
    """阶段二沿用当前页面的攻略树与请求会话，已核实的正式详情交给资料解析复用。"""
    topics: frozenset[str]
    target_ids: set[str]
    request: Any
    cache: dict[str, dict[str, Any]] = field(default_factory=dict)

    def detail(self, eid: str) -> dict[str, Any]:
        from playwright.sync_api import Error

        try:
            response = self.request.post(_PREVIEW_API + "item/getEntryDetail", data=f"id={eid}",
                                         headers=_WIKI_HEADERS, timeout=5000)
            if not response.ok:
                raise ValueError("库街区角色详情不可用")
            return _preview_data(response.json())
        except Error as exc:
            raise ValueError("库街区角色详情不可用") from exc


class WutheringWavesAdapter(BaseGameAdapter):
    """基于库街区《鸣潮》官方 WIKI 的角色一图流适配器。"""

    game_id: ClassVar[str] = DEFAULT_GAME_ID
    display_name: ClassVar[str] = "鸣潮"
    aliases: ClassVar[tuple[str, ...]] = ("鸣潮", "mc", "ww")
    template_name: ClassVar[str] = "card_ww.html"
    icon_filename: ClassVar[str] = "wuthering_waves.png"
    default_theme_rgb: ClassVar[str] = "243, 210, 107"
    schema_version: ClassVar[int] = SCHEMA_VERSION
    # v2.7.0 曾将因预算跳过的前瞻当作已解除。仅升级后复核一次未终结的旧记录。
    preview_revision: ClassVar[int] = 2
    tracks_previews: ClassVar[bool] = True
    unrelated_preview_marker = staticmethod(_other_marker)
    # 国服首期唤取计划只约束最早复查时间。复刻不录入，改期时保留原始身份。
    review_schedule: ClassVar[dict[tuple[str, str], str]] = {
        # https://www.taptap.cn/moment/883417318233736070 第四张图，第二阶段角色活动唤取。
        ("1575575456906248192", "露希尔"): "2027-01-14T10:00:00+08:00",
    }

    def catalog_hold(self, name: str, runtime_paths: RuntimePaths) -> Hold | None:
        state = self._preview_state(runtime_paths)
        key = normalize_key(name)
        hold = state.hold(key) if state else None
        released = state.opened.get(key) if state else None
        # 只对同 ID、同全名的历史记录应用官方排期。冷启动时即使已到计划时间也要有解除证据。
        for (eid, full_name), after in self.review_schedule.items():
            if name != full_name or released == after:
                continue
            if ((hold and hold.after == after) or (state and state.origins.get(key) == (eid, full_name))
                    or scheduled_identity(runtime_paths, self.game_id, eid, name)):
                return (hold or Hold())._replace(after=after)
        return hold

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

    def _catalog_entry(self, rec: dict[str, Any]) -> CatalogEntry:
        eid = str(rec.get("entryId") or "").strip()
        name = str(rec.get("name") or "").strip()
        rc = rec.get("content") or {}
        return CatalogEntry(
            entry_id=eid, name=name, update_at=str(rc.get("updateAt") or ""),
            rarity=parse_rarity(rc.get("star")), element=SKILL_ATTR_MAP.get(str(rc.get("skillAttr") or ""), ""),
            icon_url=str(rc.get("contentUrl") or ""), raw=rec, review_after=self.review_schedule.get((eid, name), ""),
        )

    def probe_catalog(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 15.0,
        max_pages: int = 50,
    ) -> list[CatalogEntry]:
        """阶段一：纯 HTTP 请求库街区目录接口，无需启动浏览器。"""
        opener = _wiki_opener(proxy)

        entries: list[CatalogEntry] = []
        seen_ids: dict[str, dict[str, Any]] = {}
        seen_names: dict[str, str] = {}
        total = 0
        page_num = 1
        limit = 100

        while True:
            body = f"catalogueId=1105&page={page_num}&limit={limit}".encode("utf-8")
            req = urllib.request.Request(
                CATALOGUE_API_URL,
                data=body,
                headers=_WIKI_HEADERS,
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
                if seen_names.get(name, eid) != eid:
                    raise RuntimeError("库街区角色目录包含冲突的名称或 ID")
                if eid in seen_ids:
                    # 角标和预告起止时间在原始记录中，不能在核对前按 ID 丢弃不同版本。
                    if seen_ids[eid] != rec:
                        raise RuntimeError("库街区角色目录中同一 ID 的记录不一致")
                    continue
                seen_ids[eid] = rec
                seen_names[name] = eid
                added_this_page += 1
                entries.append(self._catalog_entry(rec))

            if len(entries) >= total:
                break
            if added_this_page == 0 or page_num >= max(1, int(max_pages)):
                raise RuntimeError(f"库街区目录分页不完整，仅收到 {len(entries)}/{total} 项")
            page_num += 1

        if not entries:
            raise RuntimeError("库街区鸣潮角色目录返回为空，中止本轮探测")
        return entries

    def probe_previews(
        self, entries: Sequence[CatalogEntry], *, now: datetime, proxy: str | None = None,
        held: frozenset[str] = frozenset(), sync: _SyncReview | None = None,
    ) -> dict[str, bool | None]:
        """逐角色核对预告。None 表示无法核实，未返回的 ID 超出本轮两份详情预算。"""
        now_cn = now.astimezone(_CN_TIME)
        results: dict[str, bool | None] = {}
        candidates = []
        for entry in entries:
            active = _active_teaser(entry, now_cn, held=entry.entry_id in held)
            if active:
                candidates.append(entry)
            else:
                results[entry.entry_id] = active
        if not candidates:
            return results

        def read(endpoint: str, data: bytes = b"") -> dict[str, Any]:
            req = urllib.request.Request(_PREVIEW_API + endpoint, data=data, headers=_WIKI_HEADERS)
            with opener.open(req, timeout=5) as resp:
                return _preview_data(json.load(resp))

        if sync is not None:
            names = sync.topics
        else:
            try:
                opener = _wiki_opener(proxy)
                names = _topic_names(read("config/getTree"))
            except _PREVIEW_ERRORS:
                names = frozenset()
        if not names:
            results.update((entry.entry_id, None) for entry in candidates)
            return results

        remaining = 2
        for entry in candidates:
            if normalize_key(entry.name) in names:
                results[entry.entry_id] = False
                continue
            if ((sync is not None and entry.entry_id not in sync.target_ids)
                    or entry.raw["content"].get("showTeaserIcon") is not True or _other_marker(entry)):
                results[entry.entry_id] = None
                continue
            if not remaining:
                continue
            remaining -= 1
            try:
                detail = (sync.detail(entry.entry_id) if sync is not None else
                          read("item/getEntryDetail", f"id={entry.entry_id}".encode("ascii")))
                _check_character_entry(detail, entry.entry_id, entry.name)
                group = detail["orgFullName"].split(">")[-1].strip()
                if group == "共鸣者":
                    results[entry.entry_id] = False
                    if sync is not None:
                        sync.cache[entry.entry_id] = detail
                elif group == "共鸣者前瞻":
                    # 已知预告不能仅凭前瞻正文中一个未核实目标身份的链接解除。
                    results[entry.entry_id] = (sync is not None or entry.entry_id in held or
                                               not find_topic_id(None, detail, entry.name, entry.entry_id, {}))
                else:
                    results[entry.entry_id] = None
            except _PREVIEW_ERRORS:
                results[entry.entry_id] = None
        return results

    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        missing = guide_gaps(char_json)
        return ReadinessResult(ready=not missing, missing_fields=missing)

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
        """执行鸣潮全量/增量同步，或离线重渲染卡片；返回汇总统计字典。"""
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

        check = PreviewCheck(root_paths, self.game_id, review_schedule=self.review_schedule)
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

                topics: frozenset[str] = frozenset()
                try:
                    tree, = home_resps.get("catalogue/config/getTree") or []
                    if _success(tree) and tree.get("success") is True:
                        topics = _topic_names(tree["data"])
                except _PREVIEW_ERRORS:
                    pass  # 无法核实的专题不能作为解除证据，保留原预告。
                entries = unique_catalog_entries([self._catalog_entry(rec) for rec in resonator_records])

                review = _SyncReview(topics, set(), context.request)
                try:
                    targets = select_sync_targets(resonator_records, resolver, chars, exact_char=exact_char)
                    review.target_ids = {str(r["entryId"]) for r in targets}
                finally:
                    # 即使单人目标已从目录消失，也要先保存本批其余角色的新限制。
                    self._review_catalog(check, entries, sync=review)

                def missing(name: str) -> bool:
                    return is_char_missing_data(game_paths.chars_dir / f"{safe_filename(name)}.json", template_hash)

                targets, stats = self.filter_sync_targets(
                    targets, root_paths, explicit=bool(chars), limit=limit, missing=missing if fix_missing else None,
                )
                if fix_missing:
                    print(f"[INIT] --fix-missing matched {len(targets)} characters with missing data.")
                if not targets:
                    return stats

                print(f"[INIT] Fetching weapon catalog (fid={fid}, sid={weapon_sid})...")
                weapon_records = fetch_catalogue_records(fetch_page, fid, weapon_sid, min_expected=50)
                weapon_by_id = {str(w["entryId"]): w for w in weapon_records if w.get("entryId")}
                weapon_by_name = {w["name"]: w for w in weapon_records if w.get("name")}
                print(f"[INIT] Cached {len(weapon_records)} weapons.")

                for idx, rec in enumerate(targets):
                    name = rec.get("name", "")
                    sname = safe_filename(name)
                    json_path = game_paths.chars_dir / f"{sname}.json"
                    png_path = game_paths.cards_dir / f"{sname}.png"
                    md_path = game_paths.kb_docs_dir / f"{sname}.md"
                    rec_upd = (rec.get("content") or {}).get("updateAt")

                    if not force and not fix_missing and self.can_skip_sync(
                        json_path, png_path, md_path, entry_id=rec.get("entryId"),
                        update_at=rec_upd, template_hash=template_hash,
                    ):
                        print(f"[{idx + 1}/{len(targets)}] [SKIP] {name} (up-to-date)")
                        stats["skipped"] += 1
                        continue

                    print(f"[{idx + 1}/{len(targets)}] [SYNC] {name} (entryId={rec.get('entryId')})...")
                    try:
                        self.check_card_delivery(name, root_paths)
                        char_json, kb_md = parse_character_bundle(
                            context,
                            fetch_page,
                            rec,
                            weapon_by_id,
                            weapon_by_name,
                            resonator_by_name,
                            guide_cat_map,
                            review.cache,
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

                        old_json = read_local_profile(json_path)
                        regressions = card_regressions(old_json, char_json, game_id=self.game_id)
                        if regressions:
                            raise RuntimeError(
                                f"新资料存在缺项 ({', '.join(regressions)})，已保留旧卡"
                            )

                        self.check_card_delivery(name, root_paths)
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
                    except CardDeliveryHeld as exc:
                        print(f"  -> [SKIP] {exc}")
                        stats["failed" if chars else "skipped"] += 1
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
