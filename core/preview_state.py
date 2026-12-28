"""查卡与巡检共用的预告证据。只记录仍需等待的角色，不创建订阅或待推送任务。"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

from .aliases import normalize_key
from .models import CatalogEntry
from .paths import RuntimePaths, resolved_runtime_path
from .renderer import _file_revision
from .storage import durable_write_text, file_lock
from .subscriptions import _backup_corrupt_file


class Hold(NamedTuple):
    """保留仍需核实的原因，不能以排期到达或辅助检查暂缺代替开放证据。"""
    observed: bool = False
    after: str = ""
    pending: bool = False

    @property
    def unverified(self) -> bool:
        return self.pending and not self.observed and not self.after

    def message(self, name: str) -> str:
        when = _scheduled(self.after)
        if when and datetime.now(when.tzinfo) < when:
            local = when.astimezone(timezone(timedelta(hours=8)))
            return f"「{name}」仍为预告，最早于北京时间 {local:%Y-%m-%d %H:%M} 复核。实际开放以官方公告为准。"
        if self.pending and not self.observed:
            return f"「{name}」的预告状态待核实，暂缓提供卡片，请稍后重查在线图鉴。"
        return f"「{name}」仍为预告，请在开放后重新查询。"


Holds = dict[str, Hold]
Revision = tuple[int, int, int] | None


def pending_reviews(entries: Sequence[CatalogEntry], states: dict[str, bool | None], held: frozenset[str],
                    unrelated: Callable[[CatalogEntry], bool] | None = None) -> list[str]:
    """优先补查上轮超出预算的候选，失败的排到末尾，避免一直重试最前两人。"""
    pending = [e.entry_id for e in entries if e.entry_id not in states]
    pending.extend(e.entry_id for e in entries if e.entry_id in states and states[e.entry_id] is None
                   and (e.entry_id in held or not unrelated or not unrelated(e)))
    return pending


def _scheduled(value: str) -> datetime | None:
    if value == "":
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("预告复查时间缺少时区")
    return dt


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("预告记录中有重复字段")
    return result


@lru_cache(maxsize=32)
def _read(path: Path, revision: Revision, game: str, legacy: bool) -> Holds:
    """旧版只有巡检记录。首次写入独立记录前，只读继承已确认的限制。"""
    if not revision:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    result = {}
    if legacy:
        node = raw["games"].get(game, {})
        pending = set(node.get("pending_previews", ()))
        for eid, row in node.get("entries", {}).items():
            # 旧版会把空日期、其他角标也放进待查队列，甚至触发全批熔断。
            # 仅继承预告证据，熔断后的已确认排期仍约束查卡，不恢复订阅推送。
            if not row.get("preview_observed") and (
                    row.get("review_pending") or row.get("status") != "preview"):
                continue
            after = row.get("review_after", "")
            _scheduled(after)
            observed = bool(row.get("preview_observed")) or (not after and eid not in pending)
            result[normalize_key(row["name"])] = Hold(observed, after, eid in pending)
        return result
    if type(raw["format"]) is not int or raw["format"] != 1 or raw["game"] != game:
        raise ValueError("预告记录格式错误")
    for key, pair in raw["holds"].items():
        if (not key or normalize_key(key) != key or not isinstance(pair, list) or len(pair) != 3
                or not isinstance(pair[0], bool) or not isinstance(pair[1], str)
                or not isinstance(pair[2], bool) or not any(pair)):
            raise ValueError("预告记录内容错误")
        _scheduled(pair[1])
        result[key] = Hold(*pair)
    return result


_BAD_DATA = (ValueError, TypeError, KeyError, AttributeError, RecursionError)


def _patrol_holds(paths: RuntimePaths, game: str) -> Holds:
    source = paths.push_state_path
    if source.is_symlink() or resolved_runtime_path(source) != source:
        raise OSError("巡检记录路径异常")
    return _read(source, _file_revision(source), game, True)


def _snapshot(paths: RuntimePaths, game: str, *, repair: bool = False) -> tuple[Path, Revision, Holds | None]:
    path = paths.for_game(game).data_dir / "cache" / "preview_holds.json"
    if path.is_symlink() or resolved_runtime_path(path) != path:
        raise ValueError("预告记录路径异常")
    revision = _file_revision(path)
    try:
        holds = _read(path, revision, game, False) if revision else _patrol_holds(paths, game)
    except _BAD_DATA:
        if not repair:
            raise
        # 保留读取前的版本号。目录核对期间若有其他进程修复文件，不能覆盖它。
        holds = None
    return path, revision, holds


def preview_holds(paths: RuntimePaths, game: str) -> Mapping[str, Hold] | None:
    """None 表示尚无本地证据，空表表示最新核验已解除全部预告。"""
    try:
        _, revision, holds = _snapshot(paths, game)
        return MappingProxyType(holds) if holds is not None and (revision or holds) else None
    except _BAD_DATA as exc:
        raise ValueError("预告记录异常，请重新核对在线目录。") from exc


class PreviewCheck:
    """在 HTTP 请求前取快照，返回后短时加锁。迟到的结果不能解除较新的预告。"""

    def __init__(self, paths: RuntimePaths, game: str):
        self.paths = paths
        self.game = game
        self.path, self.revision, previous = _snapshot(paths, game, repair=True)
        self.damaged = previous is None
        if self.damaged and self.revision:
            # 修复独立文件时仍可从巡检恢复本轮缺席的角色，不能以目录缺项解除预告。
            try:
                previous = _patrol_holds(paths, game)
            except _BAD_DATA:
                pass
        self.previous = previous or {}

    def observed_ids(self, entries: Sequence[CatalogEntry]) -> frozenset[str]:
        held = set()
        for entry in entries:
            prior = self.previous.get(normalize_key(entry.name), Hold())
            if prior.observed or prior.pending or (entry.raw and (entry.review_after or prior.after)):
                held.add(entry.entry_id)
        return frozenset(held)

    def review_order(self, entries: Sequence[CatalogEntry]) -> list[CatalogEntry]:
        waiting = {k: i for i, (k, hold) in enumerate(self.previous.items()) if hold.pending}
        return sorted(entries, key=lambda e: waiting.get(normalize_key(e.name), len(self.previous)))

    def publish(self, entries: Sequence[CatalogEntry], now: datetime, *, query: bool,
                pending: Sequence[str] = ()) -> list[CatalogEntry]:
        if not entries:
            raise ValueError("空目录不能更新预告记录")
        current = self.previous.copy()
        unresolved: dict[str, str | None] = dict.fromkeys(pending)
        result = []
        for entry in entries:
            key = normalize_key(entry.name)
            observed, prior, waiting = current.get(key, Hold())
            after = entry.review_after or prior
            scheduled = _scheduled(after)
            if entry.is_preview is not None:
                observed = entry.is_preview
                waiting = False
            elif self.damaged or entry.entry_id in unresolved:
                waiting = True
                if entry.entry_id in unresolved:
                    unresolved[entry.entry_id] = key
            if observed or waiting or (scheduled and (now < scheduled or entry.is_preview is None)):
                current[key] = Hold(observed, after, waiting)
            else:
                current.pop(key, None)
            # 巡检自身区分排期和实际预告，查询则将两者都显示为预告。
            held = observed or (query and key in current)
            result.append(replace(entry, review_after=after if key in current else entry.review_after,
                                  is_preview=True if held else entry.is_preview))

        # 以姓名保存待查顺序，来源更换 ID 后仍能轮到同一角色。
        for key in unresolved.values():
            if key:
                current[key] = current.pop(key)
        if (not current and not self.previous and not self.damaged and not self.revision
                and not self.path.exists()):
            return result
        with file_lock(self.path.with_suffix(".lock")):
            if self.path.is_symlink() or resolved_runtime_path(self.path) != self.path:
                raise ValueError("预告记录路径异常")
            if _file_revision(self.path) != self.revision:
                if _snapshot(self.paths, self.game)[2] != current:
                    raise RuntimeError("预告状态已变动，请重新查询。")
                return result
            # 仅备份将被替换的独立文件。旧巡检文件由 PushStateStore 管理，始终只读。
            if self.damaged and self.revision and not _backup_corrupt_file(self.path):
                raise OSError("无法备份损坏的预告记录")
            # 即使预告名单未变，也要让并发中的更早解除结果察觉本轮已重新确认。
            if self.damaged or not self.revision or current != self.previous or current:
                data = {"format": 1, "game": self.game, "holds": current}
                durable_write_text(self.path, json.dumps(data, ensure_ascii=False))
        return result
