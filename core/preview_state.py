"""查卡、同步与巡检共用的预告及解除证据，不创建订阅或待推送任务。"""
from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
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
from .sync_result import SyncSnapshot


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


Revision = tuple[int, int, int] | None


@dataclass(frozen=True)
class PreviewState:
    holds: Mapping[str, Hold] = field(default_factory=dict)
    # 只有损坏恢复后才启用。无法还原原名单时，只放行已逐人重新核实的角色。
    verified: frozenset[str] | None = None
    # 保留已解除的排期，区分到达计划时间和确实已核实同一排期。
    opened: Mapping[str, str] = field(default_factory=dict)
    # 仅保存有排期依据时的原目录 ID 和全名。后续目录换号不能据此改写原身份。
    origins: Mapping[str, tuple[str, str]] = field(default_factory=dict)

    def hold(self, key: str) -> Hold | None:
        if key in self.holds:
            return self.holds[key]
        if self.verified is not None and key not in self.verified:
            return Hold(pending=True)
        return None

    def restricted(self, extra: Mapping[str, Hold] | None, *,
                   origins: Mapping[str, tuple[str, str]] | None = None) -> PreviewState:
        """补入并发或尚未落盘的限制。迟到的快照不能用于解除或缩短排期。"""
        if not extra:
            return self
        holds = dict(self.holds)
        known = dict(self.origins)
        for key, new in extra.items():
            old = holds.get(key, Hold())
            after = old.after or new.after
            if old.after and new.after and _scheduled(new.after) > _scheduled(old.after):
                after = new.after
            holds[key] = Hold(old.observed or new.observed, after, old.pending or new.pending)
            # 独立角色的原身份随新排期一并保留。同名来源冲突时只保留较晚限制，不认领其 ID。
            previous = old.after or self.opened.get(key)
            if after != previous:
                origin = origins.get(key) if origins else None
                if after and origin and (not previous or origin == known.get(key)):
                    known[key] = origin
                else:
                    known.pop(key, None)
        verified = self.verified.difference(extra) if self.verified is not None else None
        opened = {key: after for key, after in self.opened.items() if key not in extra}
        return PreviewState(MappingProxyType(holds), verified, MappingProxyType(opened), MappingProxyType(known))


# 磁盘写入失败时，在当前进程继续拦截已经看到的预告，直至后续复核成功落盘。
# 每次替换整份映射，用对象身份区分同一文件版本下的两次失败。
_unsaved: dict[Path, Mapping[str, Hold]] = {}
_unsaved_lock = threading.Lock()


def _buffered(path: Path) -> Mapping[str, Hold] | None:
    with _unsaved_lock:
        return _unsaved.get(path)


def _state_path(paths: RuntimePaths, game: str) -> Path:
    return paths.for_game(game).data_dir / "cache" / "preview_holds.json"


def preview_lock(paths: RuntimePaths, game: str):
    """写入预告记录与提交卡片共用。涉及两把锁时须先取得卡片锁。"""
    return file_lock(_state_path(paths, game).with_suffix(".lock"))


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


def _valid_key(key: str) -> bool:
    return isinstance(key, str) and bool(key) and normalize_key(key) == key


@lru_cache(maxsize=8)
def _read_patrol(path: Path, revision: Revision, game: str) -> tuple[PreviewState, Mapping[str, str]]:
    """旧版只有巡检记录。首次写入独立记录前，只读继承已确认的限制。"""
    if not revision:
        return PreviewState(), {}
    raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    node = raw["games"].get(game, {})
    pending = set(node.get("pending_previews", ()))
    names = {}
    result = {}
    for eid, row in node.get("entries", {}).items():
        names[eid] = row.get("name") or ""
        # 旧版会把空日期、其他角标也放进待查队列，甚至触发全批熔断。
        # 仅继承预告证据，熔断后的已确认排期仍约束查卡，不恢复订阅推送。
        if not row.get("preview_observed") and (
                row.get("review_pending") or row.get("status") != "preview"):
            continue
        after = row.get("review_after", "")
        _scheduled(after)
        observed = bool(row.get("preview_observed")) or (not after and eid not in pending)
        result[normalize_key(row["name"])] = Hold(observed, after, eid in pending)
    return PreviewState(MappingProxyType(result)), MappingProxyType(names)


@lru_cache(maxsize=32)
def _read(path: Path, revision: Revision, game: str) -> PreviewState:
    raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    result = {}
    if type(raw["format"]) is not int or raw["format"] != 1 or raw["game"] != game:
        raise ValueError("预告记录格式错误")
    for key, pair in raw["holds"].items():
        if (not _valid_key(key) or not isinstance(pair, list) or len(pair) != 3
                or not isinstance(pair[0], bool) or not isinstance(pair[1], str)
                or not isinstance(pair[2], bool) or not any(pair)):
            raise ValueError("预告记录内容错误")
        _scheduled(pair[1])
        result[key] = Hold(*pair)
    verified = None
    if "verified" in raw:
        names = raw["verified"]
        if (not isinstance(names, list) or not all(_valid_key(n) for n in names)
                or len(set(names)) != len(names) or not result.keys().isdisjoint(names)):
            raise ValueError("预告恢复记录错误")
        verified = frozenset(names)
    opened = raw.get("opened", {})
    for key, after in opened.items():
        if (not _valid_key(key) or key in result or (verified is not None and key not in verified)
                or not isinstance(after, str) or not _scheduled(after)):
            raise ValueError("排期解除记录错误")
    origins = {}
    for key, pair in raw.get("origins", {}).items():
        if (not _valid_key(key) or not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(s, str) and s and s == s.strip() for s in pair)
                or normalize_key(pair[1]) != key or not (result.get(key, Hold()).after or key in opened)):
            raise ValueError("排期身份记录错误")
        origins[key] = (pair[0], pair[1])
    return PreviewState(MappingProxyType(result), verified, MappingProxyType(opened), MappingProxyType(origins))


_BAD_DATA = (ValueError, TypeError, KeyError, AttributeError, RecursionError)


def _patrol_evidence(paths: RuntimePaths, game: str) -> tuple[PreviewState, Mapping[str, str]]:
    source = paths.push_state_path
    if source.is_symlink() or resolved_runtime_path(source) != source:
        raise OSError("巡检记录路径异常")
    return _read_patrol(source, _file_revision(source), game)


def scheduled_identity(paths: RuntimePaths, game: str, eid: str, name: str) -> bool:
    """升级恰逢换 ID 时，旧巡检或同名旧档案必须能证明排期所列的原 ID 与全名。"""
    try:
        if _patrol_evidence(paths, game)[1].get(eid) == name:
            return True
    except _BAD_DATA:
        pass
    gp = paths.for_game(game)
    if not gp.chars_dir.exists():
        return False
    _, data = SyncSnapshot.read(gp, name)
    return ((data.get("character") or {}).get("name") == name
            and str((data.get("meta") or {}).get("entry_id")) == eid)


def _snapshot(paths: RuntimePaths, game: str, *, repair: bool = False) -> tuple[Path, Revision, PreviewState | None]:
    path = _state_path(paths, game)
    if path.is_symlink() or resolved_runtime_path(path) != path:
        raise ValueError("预告记录路径异常")
    revision = _file_revision(path)
    try:
        holds = _read(path, revision, game) if revision else _patrol_evidence(paths, game)[0]
    except _BAD_DATA:
        if not repair:
            raise
        # 保留读取前的版本号。目录核对期间若有其他进程修复文件，不能覆盖它。
        holds = None
    return path, revision, holds


def preview_state(paths: RuntimePaths, game: str) -> PreviewState | None:
    """None 表示尚无本地证据，空表表示最新核验已解除全部预告。"""
    try:
        path, revision, state = _snapshot(paths, game)
        if state is not None:
            state = state.restricted(_buffered(path))
        return state if state is not None and (revision or state.holds) else None
    except _BAD_DATA as exc:
        raise ValueError("预告记录异常，请重新核对在线目录。") from exc


def preview_holds(paths: RuntimePaths, game: str) -> Mapping[str, Hold] | None:
    """已知的预告名单。逐人查卡须另核对损坏恢复后仍未核实的姓名。"""
    state = preview_state(paths, game)
    return state.holds if state else None


class PreviewCheck:
    """在 HTTP 请求前取快照，返回后短时加锁。迟到的结果不能解除较新的预告。"""

    def __init__(self, paths: RuntimePaths, game: str, *,
                 review_schedule: Mapping[tuple[str, str], str] | None = None):
        self.paths = paths
        self.game = game
        self.path, self.revision, previous = _snapshot(paths, game, repair=True)
        self.damaged = previous is None
        if self.damaged and self.revision:
            # 修复独立文件时仍可从巡检恢复本轮缺席的角色，不能以目录缺项解除预告。
            try:
                previous, _ = _patrol_evidence(paths, game)
            except _BAD_DATA:
                pass
        self.buffered = _buffered(self.path)
        self.previous = (previous or PreviewState()).restricted(self.buffered)
        if self.damaged:
            self.previous = replace(self.previous, verified=frozenset())
        self._prior_holds = self.previous.holds
        self._schedule = review_schedule or {}
        self._origins = dict(self.previous.origins)
        for (eid, name), after in self._schedule.items():
            key = normalize_key(name)
            prior = self.previous.hold(key) or Hold()
            released = self.previous.opened.get(key)
            # 排期变更时须重新核实原 ID 与全名，不能沿用旧的解除时间。
            if self._origins.get(key) != (eid, name) and not scheduled_identity(paths, game, eid, name):
                continue
            self._origins[key] = (eid, name)
            if prior.after == after or released == after:
                continue
            holds = {**self.previous.holds, key: prior._replace(after=after)}
            verified = self.previous.verified
            opened = {k: v for k, v in self.previous.opened.items() if k != key}
            self.previous = replace(self.previous, holds=holds, opened=opened,
                                    verified=verified - {key} if verified is not None else None)

    def observed_ids(self, entries: Sequence[CatalogEntry]) -> frozenset[str]:
        held = set()
        for entry in entries:
            key = normalize_key(entry.name)
            prior = self.previous.hold(key)
            if prior or (entry.review_after and self.previous.opened.get(key) != entry.review_after):
                held.add(entry.entry_id)
        return frozenset(held)

    def review_order(self, entries: Sequence[CatalogEntry]) -> list[CatalogEntry]:
        holds = self.previous.holds
        waiting = {k: i for i, (k, hold) in enumerate(holds.items()) if hold.pending}
        return sorted(entries, key=lambda e: waiting.get(normalize_key(e.name), len(holds)))

    def publish(self, entries: Sequence[CatalogEntry], now: datetime, *, query: bool,
                pending: Sequence[str] = ()) -> list[CatalogEntry]:
        if not entries:
            raise ValueError("空目录不能更新预告记录")
        current = dict(self.previous.holds)
        verified = set(self.previous.verified) if self.previous.verified is not None else None
        opened = dict(self.previous.opened)
        origins = dict(self._origins)
        unresolved: dict[str, str | None] = dict.fromkeys(pending)
        result = []
        for entry in entries:
            key = normalize_key(entry.name)
            observed, prior, waiting = self.previous.hold(key) or Hold()
            after = entry.review_after or prior or opened.get(key, "")
            scheduled = _scheduled(after)
            if entry.review_after and entry.entry_id:
                identity = (entry.entry_id, entry.name)
                if self._schedule.get(identity) == entry.review_after or (not prior and key not in opened):
                    origins[key] = identity
            if entry.is_preview is not None:
                observed = entry.is_preview
                waiting = False
            elif entry.entry_id in unresolved:
                waiting = True
                unresolved[entry.entry_id] = key
            needs_review = entry.is_preview is None and opened.get(key) != after
            if observed or waiting or (scheduled and (now < scheduled or needs_review)):
                current[key] = Hold(observed, after, waiting)
                opened.pop(key, None)
                if verified is not None:
                    verified.discard(key)
            else:
                current.pop(key, None)
                if entry.is_preview is False:
                    if after:
                        opened[key] = after
                    if verified is not None:
                        verified.add(key)
            # 巡检自身区分排期和实际预告，查询则将两者都显示为预告。
            held = observed or (query and key in current) or (waiting and entry.entry_id not in unresolved)
            result.append(replace(entry, review_after=after if key in current else entry.review_after,
                                  is_preview=True if held else entry.is_preview))

        # 以姓名保存待查顺序，来源更换 ID 后仍能轮到同一角色。
        for key in unresolved.values():
            if key:
                current[key] = current.pop(key)
        state = PreviewState(current, frozenset(verified) if verified is not None else None, opened, origins)
        if (state == PreviewState() and not self.previous.holds and not self.revision
                and not self.path.exists() and _buffered(self.path) is None):
            return result
        confirmed = {normalize_key(e.name) for e in entries if e.is_preview is True}
        additions = {k: v for k, v in current.items() if k in confirmed or v != self._prior_holds.get(k)}
        try:
            self._commit(state, additions)
        except OSError:
            if additions:
                with _unsaved_lock:
                    old = _unsaved.get(self.path, {})
                    _unsaved[self.path] = PreviewState(old).restricted(additions).holds
            raise
        return result

    def _commit(self, state: PreviewState, additions: Mapping[str, Hold]) -> None:
        with preview_lock(self.paths, self.game):
            if self.path.is_symlink() or resolved_runtime_path(self.path) != self.path:
                raise ValueError("预告记录路径异常")
            buffered = _buffered(self.path)
            if _file_revision(self.path) != self.revision or buffered is not self.buffered:
                latest = _snapshot(self.paths, self.game)[2].restricted(buffered)
                if latest == state:
                    return
                # 另一角色先写入时，也必须保留本轮已确认的预告。冲突请求不能发送旧结果。
                if additions:
                    self._write(latest.restricted(additions, origins=state.origins), buffered)
                raise RuntimeError("预告状态已变动，请重新查询。")
            # 仅备份将被替换的独立文件。旧巡检文件由 PushStateStore 管理，始终只读。
            if self.damaged and self.revision and not _backup_corrupt_file(self.path):
                raise OSError("无法备份损坏的预告记录")
            # 即使预告名单未变，也要让并发中的更早解除结果察觉本轮已重新确认。
            if self.damaged or buffered or not self.revision or state != self.previous or state.holds:
                self._write(state, buffered)

    def _write(self, state: PreviewState, buffered: Mapping[str, Hold] | None) -> None:
        data = {"format": 1, "game": self.game, "holds": dict(state.holds)}
        if state.verified is not None:
            data["verified"] = sorted(state.verified)
        if state.opened:
            data["opened"] = dict(state.opened)
        if state.origins:
            data["origins"] = dict(state.origins)
        durable_write_text(self.path, json.dumps(data, ensure_ascii=False))
        if buffered:
            with _unsaved_lock:
                if _unsaved.get(self.path) is buffered:
                    _unsaved.pop(self.path)
