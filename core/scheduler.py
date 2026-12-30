"""两阶段零 Token 多游戏自动巡检与就绪推送协调器（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .aliases import normalize_key, safe_filename
from .card_transaction import card_guard
from .games.base import BaseGameAdapter
from .models import CatalogEntry, unique_catalog_entries
from .paths import RuntimePaths, get_runtime_paths
from .preview_state import PreviewCheck, pending_reviews
from .quality import has_profile_mismatch
from .registry import discover_adapters
from .storage import atomic_write_text
from .sync_result import SyncSnapshot
from .subscriptions import DEFAULT_MAX_NEW_PER_CYCLE, CatalogDiff, PushStateStore

DEFAULT_MAX_SILENT_UPDATES_PER_CYCLE = 5


def _now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc).astimezone()
    return dt.isoformat(timespec="seconds")


@dataclass(frozen=True)
class ReadyPushItem:
    """单名已完成抓取渲染且达到推送条件的新角色交付项。"""

    game_id: str
    game_display_name: str
    entry_id: str
    char_name: str
    card_path: Path
    json_path: Path
    is_ready: bool
    missing_fields: list[str] = field(default_factory=list)
    summary_text: str = ""
    source_version: tuple[str, str] | None = None


@dataclass(frozen=True)
class GameCheckReport:
    """单个游戏一轮巡检的汇总报告。"""

    game_id: str
    display_name: str
    catalog_count: int = 0
    baseline_seeded_count: int = 0
    new_count: int = 0
    watching_count: int = 0
    updated_count: int = 0
    synced_count: int = 0
    ready_items: list[ReadyPushItem] = field(default_factory=list)
    still_watching: list[str] = field(default_factory=list)
    failed_names: list[str] = field(default_factory=list)
    anomaly_reseeded_count: int = 0
    error: str = ""


@dataclass(frozen=True)
class CycleReport:
    """全游戏一轮巡检的汇总报告。"""

    started_at: str
    finished_at: str
    game_reports: list[GameCheckReport] = field(default_factory=list)
    ready_items: list[ReadyPushItem] = field(default_factory=list)


@dataclass(frozen=True)
class GameProbePlan:
    """单款游戏阶段一探测后生成的阶段二同步计划。"""

    adapter: BaseGameAdapter
    entries: list[CatalogEntry]
    diff: CatalogDiff
    push_targets: list[CatalogEntry]
    silent_targets: list[CatalogEntry]
    dt_now: datetime
    push_readiness_required: bool = True
    max_new_per_cycle: int = DEFAULT_MAX_NEW_PER_CYCLE
    proxy: str | None = None


def build_push_caption(
    game_display_name: str,
    char_json: dict[str, Any],
    *,
    is_ready: bool = True,
) -> str:
    """构造新角色一图流自动推送的简洁中文简报（零 LLM Token）。"""
    ch = char_json.get("character") or {}
    name = str(ch.get("name") or "新角色").strip()
    rarity_grade = str(ch.get("rarity_grade") or "").strip()
    rarity_num = ch.get("rarity")
    rarity_label = f"{rarity_grade}级" if rarity_grade else (f"{rarity_num}★" if rarity_num else "")
    element = str(ch.get("element") or "").strip()
    role_slot = str(ch.get("op_class") or ch.get("specialty") or ch.get("weapon_type") or ch.get("path") or "").strip()

    meta_parts = [p for p in (rarity_label, element, role_slot) if p]
    meta_str = f"（{' · '.join(meta_parts)}）" if meta_parts else ""

    if is_ready:
        return f"【{game_display_name} · 新角色一图流就绪】{name}{meta_str}核心攻略已整理完成，欢迎查阅！"
    return f"【{game_display_name} · 新角色抢先档案】{name}{meta_str}基础档案已收录（部分攻略待补充）。"


def _default_sync_executor(
    adapter: BaseGameAdapter,
    char_names: list[str],
    *,
    data_dir: Path,
    proxy: str | None = None,
    force: bool = True,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "chars": char_names,
        "force": force,
        "data_dir": data_dir,
    }
    if proxy:
        kwargs["proxy"] = proxy
    return adapter.sync_all(**kwargs)


_CATALOG_WRITE_LOCK = threading.Lock()


def _block_push(adapter: BaseGameAdapter, data: dict[str, Any]) -> bool:
    if (data.get("meta") or {}).get("guide_pending"):
        return True
    check = getattr(adapter, "block_incomplete_push", None)
    return bool(check and check(data))


def _update_catalog_cache(
    cache_path: Path,
    game_id: str,
    entries: Sequence[CatalogEntry],
    *,
    ts: str,
) -> None:
    payload: dict[str, Any] = {"version": 1, "games": {}}
    if cache_path.is_file() and cache_path.stat().st_size > 0:
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("games"), dict):
                payload = loaded
        except Exception:
            pass

    payload.setdefault("games", {})[game_id] = {
        "probed_at": ts,
        "count": len(entries),
        "names": [e.name for e in entries],
    }
    atomic_write_text(cache_path, json.dumps(payload, ensure_ascii=False, indent=2))


SyncExecutor = Callable[..., dict[str, Any]]


class UpdateScheduler:
    """与 AstrBot 解耦的两阶段零 Token 巡检调度器：阶段一纯 HTTP 探测，阶段二按需增量同步。"""

    def __init__(
        self,
        *,
        runtime_paths: RuntimePaths | None = None,
        push_state: PushStateStore | None = None,
        adapters: Sequence[BaseGameAdapter] | None = None,
        sync_executor: SyncExecutor | None = None,
        profile_repairs: dict[str, str] | None = None,
    ):
        self.paths = runtime_paths or get_runtime_paths()
        self.push_state = push_state or PushStateStore(self.paths.push_state_path)
        self.adapters = list(adapters) if adapters is not None else discover_adapters()
        self.sync_executor: SyncExecutor = sync_executor or _default_sync_executor
        self.profile_repairs = dict(profile_repairs or {})
        self.deferred_profile_repairs: set[str] = set()

    def _build_ready_item_from_disk(
        self,
        adapter: BaseGameAdapter,
        entry_id: str,
        char_name: str,
        *,
        require_ready: bool,
        expected_revision: str = "",
    ) -> ReadyPushItem | None:
        game_paths = self.paths.for_game(adapter.game_id)
        sname = safe_filename(char_name)
        json_path = game_paths.chars_dir / f"{sname}.json"
        card_path = game_paths.cards_dir / f"{sname}.png"
        # 重启后遗留的 ready 是旧版结论。以当前文件和当前推送规则复核，不在此处启动抓取。
        def recheck_later(issues: list[str]) -> None:
            self.push_state.record_sync_outcome(
                adapter.game_id, CatalogEntry(entry_id=entry_id, name=char_name),
                ready=False, missing_fields=issues,
            )

        with card_guard(game_paths):
            if (json_path.is_symlink() or card_path.is_symlink() or not json_path.is_file()
                    or not card_path.is_file() or card_path.stat().st_size == 0):
                recheck_later(["missing_card"])
                return None
            try:
                char_json = json.loads(json_path.read_text(encoding="utf-8"))
                if (has_profile_mismatch(adapter.game_id, char_json, file_stem=sname)
                        or not (char_json.get("character") or {}).get("name")):
                    recheck_later(["profile_mismatch"])
                    return None
                revision = str((char_json.get("meta") or {}).get("catalog_update_at") or "")
                if expected_revision and revision != expected_revision:
                    recheck_later(["catalog_revision"])
                    return None
                readiness = adapter.check_guide_readiness(char_json)
                blocked = _block_push(adapter, char_json)
            except (ValueError, OSError, TypeError, AttributeError, KeyError, IndexError):
                recheck_later(["invalid_card"])
                return None
        # 只有角色档案时，即使宽松模式也不把它当正式攻略。重启恢复与刚同步的卡片同规则。
        if blocked or (require_ready and not readiness.ready):
            recheck_later(readiness.missing_fields)
            return None

        return ReadyPushItem(
            game_id=adapter.game_id,
            game_display_name=adapter.display_name,
            entry_id=entry_id,
            char_name=char_name,
            card_path=card_path,
            json_path=json_path,
            is_ready=readiness.ready,
            missing_fields=list(readiness.missing_fields),
            source_version=(revision, str((char_json.get("meta") or {}).get("fetched_at") or "")),
            summary_text=build_push_caption(adapter.display_name, char_json, is_ready=readiness.ready),
        )

    def _collect_pending_ready(
        self, adapter: BaseGameAdapter, *, require_ready: bool = True,
        entries: Sequence[CatalogEntry] | None = None,
    ) -> list[ReadyPushItem]:
        current = ({(str(e.entry_id or e.name).strip(), normalize_key(e.name)): e.update_at
                    for e in entries if not e.is_preview}
                   if entries is not None else None)
        items: list[ReadyPushItem] = []
        for rec in self.push_state.get_pending_ready_items(adapter.game_id):
            eid = str(rec.get("entry_id") or "")
            cname = str(rec.get("name") or "")
            if not eid or not cname or (current is not None and (eid, normalize_key(cname)) not in current):
                # 本轮没有实装证据时先不推，目录暂时落后也不丢重试资格。
                continue
            allows = getattr(adapter, "allows_card_delivery", None)
            if allows and not allows(cname, self.paths):
                continue
            item = self._build_ready_item_from_disk(
                adapter,
                eid,
                cname,
                require_ready=require_ready,
                expected_revision=current[(eid, normalize_key(cname))] if current is not None else "",
            )
            if item is not None:
                items.append(item)
        return items

    def get_target_adapters(
        self,
        enabled_games: Sequence[str] | None = None,
    ) -> list[BaseGameAdapter]:
        """返回本轮待巡检的目标游戏适配器列表。"""
        enabled_set = set(enabled_games) if enabled_games is not None else None
        return [
            a for a in self.adapters if enabled_set is None or a.game_id in enabled_set
        ]

    def _review_previews(
        self, adapter: BaseGameAdapter, entries: list[CatalogEntry], *,
        now: datetime, proxy: str | None, revision: int, previews: PreviewCheck | None = None,
    ) -> tuple[list[CatalogEntry], list[str], bool]:
        """只有已明确核验的候选才能解除预告，未核验条目按顺序等待。"""
        review = getattr(adapter, "probe_previews", None)
        if not review:
            return entries, [], True
        candidates, held = self.push_state.preview_candidates(adapter.game_id, entries, preview_revision=revision)
        if previews:
            observed = previews.observed_ids(entries)
            held |= observed
            checked = {e.entry_id for e in candidates}
            # 只有真实目录字段才能补充证据。缺字段的既有排期由 publish 保留，不能当作解除。
            candidates.extend(e for e in entries if e.raw and e.entry_id in observed and e.entry_id not in checked)
        if not candidates:
            return entries, [], True
        ids = [e.entry_id for e in candidates]
        try:
            states = review(candidates, now=now, proxy=proxy, **({"held": held} if revision else {}))
        except RuntimeError:
            # 整批失败只暂停本轮候选，不能把全目录当作待查预告写入熔断队列。
            return entries, ids, False
        if isinstance(states, set):  # 兼容返回全部已核实预告 ID 的旧适配器
            states = {eid: eid in states for eid in ids}
        pending = pending_reviews(candidates, states, held, getattr(adapter, "unrelated_preview_marker", None))
        checked = set(ids)
        entries = [replace(e, is_preview=states.get(e.entry_id)) if e.entry_id in checked else e
                   for e in entries]
        return entries, pending, True

    def probe_game(
        self,
        adapter: BaseGameAdapter,
        *,
        proxy: str | None = None,
        push_readiness_required: bool = True,
        watch_ttl_days: int = 14,
        sync_existing_updates: bool = True,
        max_new_per_cycle: int = DEFAULT_MAX_NEW_PER_CYCLE,
        max_silent_updates_per_cycle: int = DEFAULT_MAX_SILENT_UPDATES_PER_CYCLE,
        now: datetime | None = None,
    ) -> GameProbePlan | GameCheckReport:
        """执行单款游戏的阶段一纯 HTTP 探测；无需同步时直接返回 GameCheckReport，否则返回阶段二同步计划。"""
        dt_now = now or datetime.now(timezone.utc).astimezone()
        ts = _now_iso(dt_now)

        # 阶段一：纯 HTTP 轻量探测
        schedule = getattr(adapter, "review_schedule", None)
        previews = (PreviewCheck(self.paths, adapter.game_id, review_schedule=schedule)
                    if getattr(adapter, "tracks_previews", False) else None)
        entries = unique_catalog_entries(adapter.probe_catalog_for_runtime(runtime_paths=self.paths, proxy=proxy))
        if not entries:
            return GameCheckReport(
                game_id=adapter.game_id,
                display_name=adapter.display_name,
                catalog_count=0,
                error="目录探测返回空列表，已跳过本轮基线比对",
            )
        with _CATALOG_WRITE_LOCK:
            _update_catalog_cache(self.paths.catalog_cache_path, adapter.game_id, entries, ts=ts)
        preview_revision = getattr(adapter, "preview_revision", 0)
        entries, pending_previews, preview_reviewed = self._review_previews(
            adapter, entries, now=dt_now, proxy=proxy, revision=preview_revision, previews=previews,
        )
        if previews:
            entries = previews.publish(entries, dt_now, query=False,
                                       pending=pending_previews if preview_reviewed else ())
        diff = self.push_state.diff_catalog(
            adapter.game_id,
            entries,
            now=dt_now,
            watch_ttl_days=watch_ttl_days,
            max_new_per_cycle=max_new_per_cycle,
            preview_reviewed=preview_reviewed,
            pending_previews=pending_previews,
            preview_revision=preview_revision,
            review_schedule=schedule,
        )

        # 首次初始化：基线静默完成，绝不启动阶段二或推送老角色
        if diff.is_first_seed:
            return GameCheckReport(
                game_id=adapter.game_id,
                display_name=adapter.display_name,
                catalog_count=len(entries),
                baseline_seeded_count=diff.baseline_seeded_count,
            )

        push_candidates = list(diff.new_entries) + list(diff.watching_entries)
        raw_silent_updates = list(diff.updated_entries) if sync_existing_updates else []

        def can_refresh(entry: CatalogEntry) -> bool:
            # 已建基线或推送过的角色保留原状态。后补预告和改期不能占用静默名额，也不推进修订。
            return (not entry.is_preview and entry.entry_id not in diff.waiting_preview_ids
                    and (previews is None or adapter.allows_card_delivery(entry.name, self.paths)))

        push_targets: list[CatalogEntry] = []
        silent_targets: list[CatalogEntry] = []
        seen_names: set[str] = set()
        for e in push_candidates:
            if e.name and e.name not in seen_names:
                seen_names.add(e.name)
                push_targets.append(e)
        # 新增、复查和重启遗留的待发卡共享本轮额度。避免几个正常批次合并后
        # 误触异常积压保护，未轮到的角色保持 watching，下一轮再查。
        if max_new_per_cycle > 0:
            push_targets = push_targets[:max(0, max_new_per_cycle - diff.current_ready_count)]
        for e in raw_silent_updates:
            if e.name and e.name not in seen_names and can_refresh(e):
                seen_names.add(e.name)
                silent_targets.append(e)
        # 仅处理查询实际命中的旧资料。复核单个文件和目录身份，沿用老角色静默配额。
        stem = self.profile_repairs.get(adapter.game_id)
        if stem and sync_existing_updates:
            self.deferred_profile_repairs.discard(adapter.game_id)
            matches = [e for e in entries if e.name and safe_filename(e.name).casefold() == stem.casefold()]
            if len(matches) == 1 and matches[0] not in push_candidates and can_refresh(matches[0]):
                if max_silent_updates_per_cycle > 0 and len(silent_targets) >= max_silent_updates_per_cycle:
                    if matches[0] not in silent_targets[:max_silent_updates_per_cycle]:
                        self.deferred_profile_repairs.add(adapter.game_id)
                elif matches[0].name not in seen_names:
                    gp = self.paths.for_game(adapter.game_id)
                    png = gp.cards_dir / f"{stem}.png"
                    if not png.is_symlink() and adapter.cached_card_state(gp, png).needs_profile:
                        silent_targets.append(matches[0])
        if max_silent_updates_per_cycle > 0 and len(silent_targets) > max_silent_updates_per_cycle:
            silent_targets = silent_targets[:max_silent_updates_per_cycle]

        # 无增量与观察对象时零 Playwright 退出（同时补捞重启残留的 ready 项）
        if not push_targets and not silent_targets:
            extra_suppressed = self.push_state.sanitize_ready_backlog(
                adapter.game_id,
                max_ready=max_new_per_cycle,
                catalog=entries,
                now=dt_now,
            )
            return GameCheckReport(
                game_id=adapter.game_id,
                display_name=adapter.display_name,
                catalog_count=len(entries),
                ready_items=self._collect_pending_ready(adapter, require_ready=push_readiness_required, entries=entries),
                anomaly_reseeded_count=diff.anomaly_reseeded_count + extra_suppressed,
            )

        return GameProbePlan(
            adapter=adapter,
            entries=list(entries),
            diff=diff,
            push_targets=push_targets,
            silent_targets=silent_targets,
            dt_now=dt_now,
            push_readiness_required=push_readiness_required,
            max_new_per_cycle=max_new_per_cycle,
            proxy=proxy,
        )

    def execute_game_sync(self, plan: GameProbePlan) -> GameCheckReport:
        """执行阶段二同步：推送候选批与静默更新批隔离执行，并结合退出码与产物变更校验真实更新。"""
        adapter = plan.adapter
        game_paths = self.paths.for_game(adapter.game_id)
        synced_count = 0
        still_watching: list[str] = []
        failed_names: list[str] = []

        batches: list[tuple[list[CatalogEntry], bool]] = []
        if plan.push_targets:
            batches.append((plan.push_targets, True))
        if plan.silent_targets:
            batches.append((plan.silent_targets, False))

        for batch_entries, is_push_candidate in batches:
            pre_snapshot = {entry.name: SyncSnapshot.read(game_paths, entry.name)[0] for entry in batch_entries}
            batch_names = [e.name for e in batch_entries]
            batch_ok = True
            try:
                exec_res = self.sync_executor(
                    adapter,
                    batch_names,
                    data_dir=self.paths.data_dir,
                    proxy=plan.proxy,
                    force=True,
                )
            except Exception:
                exec_res = None
                batch_ok = False

            if batch_ok and isinstance(exec_res, dict):
                if exec_res.get("timed_out"):
                    batch_ok = False
                elif "returncode" in exec_res:
                    batch_ok = exec_res.get("returncode") == 0
                elif "failed" in exec_res:
                    batch_ok = int(exec_res.get("failed") or 0) == 0

            for entry in batch_entries:
                snapshot, char_json = SyncSnapshot.read(game_paths, entry.name)
                # 批次失败时保留已确实写入的成员；成功退出也必须逐一核验。
                if not char_json or not snapshot.refreshed(pre_snapshot[entry.name], entry.update_at):
                    failed_names.append(entry.name)
                    continue
                if not batch_ok and not (snapshot.fetched or snapshot.catalog):
                    failed_names.append(entry.name)
                    continue

                try:
                    readiness = adapter.check_guide_readiness(char_json)
                    blocked = _block_push(adapter, char_json)
                except (ValueError, TypeError, AttributeError, KeyError, IndexError):
                    failed_names.append(entry.name)
                    continue
                synced_count += 1
                new_status = self.push_state.record_sync_outcome(
                    adapter.game_id,
                    entry,
                    ready=readiness.ready and not blocked,
                    missing_fields=readiness.missing_fields,
                    push_readiness_required=plan.push_readiness_required or blocked,
                    is_new_or_watching=is_push_candidate,
                    now=plan.dt_now,
                )
                if is_push_candidate and new_status == "watching":
                    still_watching.append(entry.name)

        extra_suppressed = self.push_state.sanitize_ready_backlog(
            adapter.game_id,
            max_ready=plan.max_new_per_cycle,
            catalog=plan.entries,
            now=plan.dt_now,
        )
        ready_items = self._collect_pending_ready(adapter, require_ready=plan.push_readiness_required, entries=plan.entries)
        return GameCheckReport(
            game_id=adapter.game_id,
            display_name=adapter.display_name,
            catalog_count=len(plan.entries),
            new_count=len(plan.diff.new_entries),
            watching_count=len(plan.diff.watching_entries),
            updated_count=len(plan.diff.updated_entries),
            synced_count=synced_count,
            ready_items=ready_items,
            still_watching=still_watching,
            failed_names=failed_names,
            anomaly_reseeded_count=plan.diff.anomaly_reseeded_count + extra_suppressed,
        )

    def run_game_cycle(
        self,
        adapter: BaseGameAdapter,
        *,
        proxy: str | None = None,
        push_readiness_required: bool = True,
        watch_ttl_days: int = 14,
        sync_existing_updates: bool = True,
        max_new_per_cycle: int = DEFAULT_MAX_NEW_PER_CYCLE,
        max_silent_updates_per_cycle: int = DEFAULT_MAX_SILENT_UPDATES_PER_CYCLE,
        now: datetime | None = None,
    ) -> GameCheckReport:
        """执行单款游戏的阶段一探测与按需阶段二同步。"""
        probed = self.probe_game(
            adapter,
            proxy=proxy,
            push_readiness_required=push_readiness_required,
            watch_ttl_days=watch_ttl_days,
            sync_existing_updates=sync_existing_updates,
            max_new_per_cycle=max_new_per_cycle,
            max_silent_updates_per_cycle=max_silent_updates_per_cycle,
            now=now,
        )
        if isinstance(probed, GameCheckReport):
            return probed
        return self.execute_game_sync(probed)

    def run_cycle(
        self,
        *,
        enabled_games: Sequence[str] | None = None,
        proxy: str | None = None,
        push_readiness_required: bool = True,
        watch_ttl_days: int = 14,
        sync_existing_updates: bool = True,
        max_new_per_cycle: int = DEFAULT_MAX_NEW_PER_CYCLE,
        max_silent_updates_per_cycle: int = DEFAULT_MAX_SILENT_UPDATES_PER_CYCLE,
        now: datetime | None = None,
    ) -> CycleReport:
        """依次巡检所有已启用游戏；单款游戏失败自动隔离，不阻断后续游戏。"""
        dt_start = now or datetime.now(timezone.utc).astimezone()
        targets = self.get_target_adapters(enabled_games)

        reports: list[GameCheckReport] = []
        all_ready: list[ReadyPushItem] = []

        for adapter in targets:
            try:
                rep = self.run_game_cycle(
                    adapter,
                    proxy=proxy,
                    push_readiness_required=push_readiness_required,
                    watch_ttl_days=watch_ttl_days,
                    sync_existing_updates=sync_existing_updates,
                    max_new_per_cycle=max_new_per_cycle,
                    max_silent_updates_per_cycle=max_silent_updates_per_cycle,
                    now=now,
                )
            except Exception as exc:
                rep = GameCheckReport(
                    game_id=adapter.game_id,
                    display_name=adapter.display_name,
                    error=str(exc),
                )
            reports.append(rep)
            all_ready.extend(rep.ready_items)

        dt_end = now or datetime.now(timezone.utc).astimezone()
        return CycleReport(
            started_at=_now_iso(dt_start),
            finished_at=_now_iso(dt_end),
            game_reports=reports,
            ready_items=all_ready,
        )
