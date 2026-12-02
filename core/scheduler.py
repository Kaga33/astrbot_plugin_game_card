"""两阶段零 Token 多游戏自动巡检与就绪推送协调器（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .aliases import safe_filename
from .games.base import BaseGameAdapter
from .models import CatalogEntry
from .paths import RuntimePaths, get_runtime_paths
from .registry import discover_adapters
from .subscriptions import DEFAULT_MAX_NEW_PER_CYCLE, PushStateStore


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
    role_slot = str(ch.get("op_class") or ch.get("specialty") or ch.get("weapon_type") or "").strip()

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
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cache_path)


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
    ):
        self.paths = runtime_paths or get_runtime_paths()
        self.push_state = push_state or PushStateStore(self.paths.push_state_path)
        self.adapters = list(adapters) if adapters is not None else discover_adapters()
        self.sync_executor: SyncExecutor = sync_executor or _default_sync_executor

    def _build_ready_item_from_disk(
        self,
        adapter: BaseGameAdapter,
        entry_id: str,
        char_name: str,
        *,
        is_ready: bool,
        missing_fields: list[str],
    ) -> ReadyPushItem | None:
        game_paths = self.paths.for_game(adapter.game_id)
        sname = safe_filename(char_name)
        json_path = game_paths.chars_dir / f"{sname}.json"
        card_path = game_paths.cards_dir / f"{sname}.png"
        if not json_path.is_file() or not card_path.is_file() or card_path.stat().st_size == 0:
            return None
        try:
            char_json = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:
            return None

        return ReadyPushItem(
            game_id=adapter.game_id,
            game_display_name=adapter.display_name,
            entry_id=entry_id,
            char_name=char_name,
            card_path=card_path,
            json_path=json_path,
            is_ready=is_ready,
            missing_fields=list(missing_fields),
            summary_text=build_push_caption(adapter.display_name, char_json, is_ready=is_ready),
        )

    def _collect_pending_ready(self, adapter: BaseGameAdapter) -> list[ReadyPushItem]:
        items: list[ReadyPushItem] = []
        for rec in self.push_state.get_pending_ready_items(adapter.game_id):
            eid = str(rec.get("entry_id") or "")
            cname = str(rec.get("name") or "")
            if not eid or not cname:
                continue
            item = self._build_ready_item_from_disk(
                adapter,
                eid,
                cname,
                is_ready=True,
                missing_fields=list(rec.get("missing_fields") or []),
            )
            if item is not None:
                items.append(item)
        return items

    def run_game_cycle(
        self,
        adapter: BaseGameAdapter,
        *,
        proxy: str | None = None,
        push_readiness_required: bool = True,
        watch_ttl_days: int = 14,
        sync_existing_updates: bool = True,
        max_new_per_cycle: int = DEFAULT_MAX_NEW_PER_CYCLE,
        now: datetime | None = None,
    ) -> GameCheckReport:
        """执行单款游戏的阶段一探测与按需阶段二同步。"""
        dt_now = now or datetime.now(timezone.utc).astimezone()
        ts = _now_iso(dt_now)

        # 阶段一：纯 HTTP 轻量探测
        entries = adapter.probe_catalog(proxy=proxy)
        if not entries:
            return GameCheckReport(
                game_id=adapter.game_id,
                display_name=adapter.display_name,
                catalog_count=0,
                error="目录探测返回空列表，已跳过本轮基线比对",
            )
        _update_catalog_cache(self.paths.catalog_cache_path, adapter.game_id, entries, ts=ts)
        diff = self.push_state.diff_catalog(
            adapter.game_id,
            entries,
            now=dt_now,
            watch_ttl_days=watch_ttl_days,
            max_new_per_cycle=max_new_per_cycle,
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
        silent_updates = list(diff.updated_entries) if sync_existing_updates else []

        target_entries: list[tuple[CatalogEntry, bool]] = []
        seen_names: set[str] = set()
        for e in push_candidates:
            if e.name and e.name not in seen_names:
                seen_names.add(e.name)
                target_entries.append((e, True))
        for e in silent_updates:
            if e.name and e.name not in seen_names:
                seen_names.add(e.name)
                target_entries.append((e, False))

        # 无增量与观察对象时零 Playwright 退出（同时补捞重启残留的 ready 项）
        if not target_entries:
            extra_suppressed = self.push_state.sanitize_ready_backlog(
                adapter.game_id,
                max_ready=max_new_per_cycle,
                now=dt_now,
            )
            return GameCheckReport(
                game_id=adapter.game_id,
                display_name=adapter.display_name,
                catalog_count=len(entries),
                ready_items=self._collect_pending_ready(adapter),
                anomaly_reseeded_count=diff.anomaly_reseeded_count + extra_suppressed,
            )

        # 阶段二：仅针对增量角色按需执行同步与渲染
        target_names = [e.name for e, _ in target_entries]
        try:
            self.sync_executor(
                adapter,
                target_names,
                data_dir=self.paths.data_dir,
                proxy=proxy,
                force=True,
            )
        except SystemExit as exc:
            # 某些适配器单角色失败时会 raise SystemExit(1)，仍需对已产出的角色校验状态
            if exc.code not in (None, 0):
                pass

        game_paths = self.paths.for_game(adapter.game_id)
        synced_count = 0
        still_watching: list[str] = []
        failed_names: list[str] = []

        for entry, is_push_candidate in target_entries:
            sname = safe_filename(entry.name)
            json_path = game_paths.chars_dir / f"{sname}.json"
            card_path = game_paths.cards_dir / f"{sname}.png"
            if not json_path.is_file() or not card_path.is_file() or card_path.stat().st_size == 0:
                failed_names.append(entry.name)
                continue

            try:
                char_json = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception:
                failed_names.append(entry.name)
                continue

            synced_count += 1
            readiness = adapter.check_guide_readiness(char_json)
            new_status = self.push_state.record_sync_outcome(
                adapter.game_id,
                entry,
                ready=readiness.ready,
                missing_fields=readiness.missing_fields,
                push_readiness_required=push_readiness_required,
                is_new_or_watching=is_push_candidate,
                now=dt_now,
            )
            if is_push_candidate and new_status == "watching":
                still_watching.append(entry.name)

        extra_suppressed = self.push_state.sanitize_ready_backlog(
            adapter.game_id,
            max_ready=max_new_per_cycle,
            now=dt_now,
        )
        ready_items = self._collect_pending_ready(adapter)
        return GameCheckReport(
            game_id=adapter.game_id,
            display_name=adapter.display_name,
            catalog_count=len(entries),
            new_count=len(diff.new_entries),
            watching_count=len(diff.watching_entries),
            updated_count=len(diff.updated_entries),
            synced_count=synced_count,
            ready_items=ready_items,
            still_watching=still_watching,
            failed_names=failed_names,
            anomaly_reseeded_count=diff.anomaly_reseeded_count + extra_suppressed,
        )

    def run_cycle(
        self,
        *,
        enabled_games: Sequence[str] | None = None,
        proxy: str | None = None,
        push_readiness_required: bool = True,
        watch_ttl_days: int = 14,
        sync_existing_updates: bool = True,
        max_new_per_cycle: int = DEFAULT_MAX_NEW_PER_CYCLE,
        now: datetime | None = None,
    ) -> CycleReport:
        """依次巡检所有已启用游戏；单款游戏失败自动隔离，不阻断后续游戏。"""
        dt_start = now or datetime.now(timezone.utc).astimezone()
        enabled_set = set(enabled_games) if enabled_games is not None else None
        targets = [
            a for a in self.adapters if enabled_set is None or a.game_id in enabled_set
        ]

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
