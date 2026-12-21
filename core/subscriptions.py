"""多游戏会话订阅持久化、目标解析、权限校验与巡检推送状态机（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import threading
from functools import wraps
import re
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .aliases import normalize_key
from .models import CatalogEntry, unique_catalog_entries
from .paths import get_runtime_paths
from .storage import atomic_write_text

_ALL_TOKENS = frozenset({"all", "全部", "所有", "全选", "*"})
_ADMIN_ROLES = frozenset({"admin", "owner", "administrator", "creator", "群主", "管理员"})
_SUB_STATUSES = frozenset({"seeded", "watching", "ready", "pushed", "expired"})
DEFAULT_MAX_NEW_PER_CYCLE = 5
_STATUS_PRIORITY = {"pushed": 5, "seeded": 4, "expired": 3, "ready": 2, "watching": 1}
_LEGACY_V2_DEFAULT_GAMES = ("wuthering_waves", "zzz", "endfield")


def _now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc).astimezone()
    return dt.isoformat(timespec="seconds")


def _parse_iso(ts: str) -> datetime | None:
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _backup_corrupt_file(path: Path) -> Path | None:
    """将损坏的状态文件备份为 <name>.corrupt-<ts>，避免静默清空后被覆盖丢失。"""
    if not path.is_file():
        return None
    ts_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{path.name}.corrupt-{ts_tag}")
    idx = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.corrupt-{ts_tag}-{idx}")
        idx += 1
    try:
        shutil.copy2(path, candidate)
        return candidate
    except Exception:
        return None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _locked(method):
    """保护整次状态读写，允许 diff、seed、save 之间嵌套。"""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return guarded


def _unique_entries(entries: Sequence[CatalogEntry]) -> list[tuple[str, CatalogEntry]]:
    return [(str(e.entry_id or e.name).strip(), e) for e in unique_catalog_entries(entries)]


def can_manage_subscription(
    *,
    is_private: bool,
    is_bot_admin: bool,
    sender_role: str = "",
) -> bool:
    """判定当前事件发送者是否有权管理当前会话的游戏订阅（决策 A4）。"""
    if is_private or is_bot_admin:
        return True
    role = str(sender_role or "").strip().lower()
    return role in _ADMIN_ROLES


@dataclass(frozen=True)
class ParsedSubscriptionTargets:
    """批量游戏订阅参数解析结果。"""

    game_ids: list[str] = field(default_factory=list)
    unknown_tokens: list[str] = field(default_factory=list)
    disabled_games: list[str] = field(default_factory=list)
    is_all: bool = False


def _segment_concat_tokens(
    raw_token: str,
    token_pairs: list[tuple[str, str]],
) -> list[str] | None:
    """尝试对无空格连写字符串（如 '鸣潮绝区零'）按别名长度降序做完全切分。"""
    norm_str = normalize_key(raw_token)
    if not norm_str:
        return None

    # token_pairs 已按规范化长度降序排列: [(norm_alias, game_id), ...]
    n = len(norm_str)
    if n > 256:
        return None
    suffixes: dict[int, tuple[str, int]] = {}
    for pos in range(n - 1, -1, -1):
        for alias, gid in token_pairs:
            end = pos + len(alias)
            if alias and (end == n or end in suffixes) and norm_str.startswith(alias, pos):
                suffixes[pos] = (gid, end)
                break
    if 0 not in suffixes:
        return None
    result = []
    pos = 0
    while pos < n:
        game_id, pos = suffixes[pos]
        result.append(game_id)
    return result


def parse_subscription_targets(
    raw_args: str,
    *,
    adapters: Sequence[Any] | None = None,
    enabled_games: Sequence[str] | None = None,
    default_games: Sequence[str] | None = None,
) -> ParsedSubscriptionTargets:
    """解析批量或连写订阅目标，如 '鸣潮 绝区零'、'mc,zzz,zmd'、'鸣潮绝区零' 或 'all'。"""
    from .registry import discover_adapters, resolve_game_id

    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    registered_ids = [a.game_id for a in adapter_list]
    if enabled_games is not None:
        enabled_set = {g for g in enabled_games if g in registered_ids}
        ordered_enabled = [g for g in registered_ids if g in enabled_set]
    else:
        enabled_set = set(registered_ids)
        ordered_enabled = list(registered_ids)

    raw = str(raw_args or "").strip()
    if not raw:
        defaults = list(default_games) if default_games is not None else ordered_enabled
        picked = [g for g in defaults if g in enabled_set]
        if not picked:
            picked = list(ordered_enabled)
        return ParsedSubscriptionTargets(game_ids=picked, is_all=False)

    parts = [p.strip() for p in re.split(r"[\s,，、/+]+", raw) if p.strip()]
    if any(p.lower() in _ALL_TOKENS for p in parts):
        return ParsedSubscriptionTargets(game_ids=list(ordered_enabled), is_all=True)

    # 构造别名完全切分表（用于无空格连写如 "鸣潮绝区零"）
    alias_pairs: list[tuple[str, str]] = []
    for adapter in adapter_list:
        for tok in (adapter.game_id, adapter.display_name, *adapter.aliases):
            nt = normalize_key(tok)
            if nt:
                alias_pairs.append((nt, adapter.game_id))
    alias_pairs.sort(key=lambda x: len(x[0]), reverse=True)

    game_ids: list[str] = []
    disabled_games: list[str] = []
    unknown_tokens: list[str] = []

    def _add_gid(gid: str) -> None:
        if gid in enabled_set:
            if gid not in game_ids:
                game_ids.append(gid)
        else:
            if gid not in disabled_games:
                disabled_games.append(gid)

    for tok in parts:
        direct = resolve_game_id(tok, adapters=adapter_list)
        if direct:
            _add_gid(direct)
            continue
        segmented = _segment_concat_tokens(tok, alias_pairs)
        if segmented:
            for gid in segmented:
                _add_gid(gid)
        else:
            unknown_tokens.append(tok)

    return ParsedSubscriptionTargets(
        game_ids=game_ids,
        unknown_tokens=unknown_tokens,
        disabled_games=disabled_games,
        is_all=False,
    )


class SubscriptionStore:
    """会话（群聊/私聊）游戏订阅持久化存储。"""

    VERSION = 1

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        on_corrupt: Callable[[Path, Path | None, str], None] | None = None,
    ):
        self.path = Path(path) if path is not None else get_runtime_paths().subscriptions_path
        self._lock = threading.RLock()
        self._on_corrupt = on_corrupt
        self.last_corrupt_backup: Path | None = None
        self._data: dict[str, Any] = {"version": self.VERSION, "sessions": {}}
        self.reload()

    @_locked
    def reload(self) -> dict[str, Any]:
        reset = self.path.is_file()
        if reset:
            corrupt_reason = ""
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if (isinstance(loaded, dict) and isinstance(loaded.get("sessions"), dict)
                        and all(isinstance(rec, dict) and isinstance(rec.get("games", []), list)
                                for rec in loaded["sessions"].values())):
                    self._data = {
                        "version": int(loaded.get("version") or self.VERSION),
                        "sessions": dict(loaded["sessions"]),
                    }
                    return self._data
                corrupt_reason = "JSON 结构缺少 sessions 字典"
            except Exception as exc:
                corrupt_reason = str(exc)
            backup = _backup_corrupt_file(self.path)
            self.last_corrupt_backup = backup
            if self._on_corrupt is not None:
                try:
                    self._on_corrupt(self.path, backup, corrupt_reason)
                except Exception:
                    pass
            if backup is None:
                raise OSError(f"状态文件备份失败，保留原文件：{self.path.name}")
        self._data = {"version": self.VERSION, "sessions": {}}
        if reset:
            self.save()
        return self._data

    @_locked
    def save(self) -> None:
        _atomic_write_json(self.path, self._data)

    @_locked
    def get_session_games(self, umo: str) -> list[str]:
        rec = (self._data.get("sessions") or {}).get(str(umo), {})
        games = rec.get("games") or []
        return [str(g) for g in games if g]

    @_locked
    def subscribe(
        self,
        umo: str,
        game_ids: Sequence[str],
        *,
        updated_by: str = "",
        now: datetime | None = None,
    ) -> tuple[list[str], list[str]]:
        """为指定会话新增游戏订阅，返回 (本次新增列表, 最新完整订阅列表)。"""
        key = str(umo).strip()
        if not key:
            return [], []
        sessions = self._data.setdefault("sessions", {})
        rec = sessions.get(key) or {"games": []}
        current = [str(g) for g in (rec.get("games") or []) if g]

        added: list[str] = []
        for gid in game_ids:
            g = str(gid).strip()
            if g and g not in current:
                current.append(g)
                added.append(g)

        if added or key not in sessions:
            sessions[key] = {
                "games": current,
                "updated_at": _now_iso(now),
                "updated_by": str(updated_by or ""),
            }
            self.save()
        return added, current

    @_locked
    def unsubscribe(
        self,
        umo: str,
        game_ids: Sequence[str] | None = None,
        *,
        updated_by: str = "",
        now: datetime | None = None,
    ) -> tuple[list[str], list[str]]:
        """退订指定游戏或清空该会话全部订阅，返回 (本次移除列表, 剩余订阅列表)。"""
        key = str(umo).strip()
        sessions = self._data.setdefault("sessions", {})
        rec = sessions.get(key)
        if not rec:
            return [], []

        current = [str(g) for g in (rec.get("games") or []) if g]
        if game_ids is None:
            removed = list(current)
            sessions.pop(key, None)
            self.save()
            return removed, []

        remove_set = {str(g).strip() for g in game_ids if g}
        removed = [g for g in current if g in remove_set]
        remaining = [g for g in current if g not in remove_set]

        if removed:
            if remaining:
                sessions[key] = {
                    "games": remaining,
                    "updated_at": _now_iso(now),
                    "updated_by": str(updated_by or ""),
                }
            else:
                sessions.pop(key, None)
            self.save()

        return removed, remaining

    @_locked
    def list_subscribers(self, game_id: str) -> list[str]:
        """返回订阅了指定 game_id 的全部会话 umo。"""
        gid = str(game_id).strip()
        if not gid:
            return []
        sessions = self._data.get("sessions") or {}
        return [
            umo
            for umo, rec in sessions.items()
            if isinstance(rec, dict) and gid in (rec.get("games") or [])
        ]

    @_locked
    def list_all_sessions(self) -> dict[str, dict[str, Any]]:
        return dict(self._data.get("sessions") or {})


@dataclass(frozen=True)
class CatalogDiff:
    """阶段一纯 HTTP 目录探测与推送状态机比对结果。"""

    game_id: str
    is_first_seed: bool = False
    baseline_seeded_count: int = 0
    new_entries: list[CatalogEntry] = field(default_factory=list)
    watching_entries: list[CatalogEntry] = field(default_factory=list)
    updated_entries: list[CatalogEntry] = field(default_factory=list)
    expired_ids: list[str] = field(default_factory=list)
    anomaly_reseeded_count: int = 0

    @property
    def has_sync_targets(self) -> bool:
        return bool(self.new_entries or self.watching_entries or self.updated_entries)


def _deduplicate_entries_by_name(entry_map: dict[str, Any]) -> bool:
    """按归一化角色名去重，保留状态优先级最高且优先非 prydwen 键的记录。"""
    grouped: dict[str, list[tuple[int, str, dict[str, Any]]]] = {}
    for idx, (eid, rec) in enumerate(list(entry_map.items())):
        if not isinstance(rec, dict):
            continue
        norm_name = normalize_key(str(rec.get("name") or ""))
        if not norm_name:
            continue
        grouped.setdefault(norm_name, []).append((idx, str(eid), rec))

    mutated = False
    for items in grouped.values():
        if len(items) <= 1:
            continue
        winner_idx, winner_eid, _ = max(
            items,
            key=lambda item: (
                _STATUS_PRIORITY.get(str(item[2].get("status") or "seeded"), 0),
                0 if item[1].startswith("prydwen:") else 1,
                -item[0],
            ),
        )
        for idx, eid, _ in items:
            if eid != winner_eid or idx != winner_idx:
                entry_map.pop(eid, None)
                mutated = True
    return mutated


class PushStateStore:
    """巡检基线、攻略就绪观察队列与已推送防重持久化存储。"""

    VERSION = 1

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        on_corrupt: Callable[[Path, Path | None, str], None] | None = None,
    ):
        self.path = Path(path) if path is not None else get_runtime_paths().push_state_path
        self._lock = threading.RLock()
        self._on_corrupt = on_corrupt
        self.last_corrupt_backup: Path | None = None
        self._data: dict[str, Any] = {"version": self.VERSION, "games": {}}
        self.reload()

    @_locked
    def reload(self) -> dict[str, Any]:
        reset = self.path.is_file()
        if reset:
            corrupt_reason = ""
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if (isinstance(loaded, dict) and isinstance(loaded.get("games"), dict)
                        and all(isinstance(node, dict) and isinstance(node.get("entries", {}), dict)
                                and all(isinstance(rec, dict) for rec in node.get("entries", {}).values())
                                for node in loaded["games"].values())):
                    self._data = {
                        "version": int(loaded.get("version") or self.VERSION),
                        "games": dict(loaded["games"]),
                    }
                    return self._data
                corrupt_reason = "JSON 结构缺少 games 字典"
            except Exception as exc:
                corrupt_reason = str(exc)
            backup = _backup_corrupt_file(self.path)
            self.last_corrupt_backup = backup
            if self._on_corrupt is not None:
                try:
                    self._on_corrupt(self.path, backup, corrupt_reason)
                except Exception:
                    pass
            if backup is None:
                raise OSError(f"状态文件备份失败，保留原文件：{self.path.name}")
        self._data = {"version": self.VERSION, "games": {}}
        if reset:
            self.save()
        return self._data

    @_locked
    def save(self) -> None:
        _atomic_write_json(self.path, self._data)

    def _game_node(self, game_id: str) -> dict[str, Any]:
        games = self._data.setdefault("games", {})
        node = games.get(game_id)
        if not isinstance(node, dict):
            node = {
                "baseline_seeded": False,
                "seeded_at": "",
                "last_probe_at": "",
                "entries": {},
            }
            games[game_id] = node
        node.setdefault("entries", {})
        return node

    @_locked
    def is_baseline_seeded(self, game_id: str) -> bool:
        return bool(self._game_node(game_id).get("baseline_seeded"))

    @_locked
    def seed_baseline(
        self,
        game_id: str,
        entries: Sequence[CatalogEntry],
        *,
        now: datetime | None = None,
    ) -> int:
        """首次初始化游戏基线：全部既有角色静默标为 seeded，绝不向群聊补推老角色。"""
        valid_entries = _unique_entries(entries)
        if not valid_entries:
            return 0

        ts = _now_iso(now)
        node = self._game_node(game_id)
        entry_map = node["entries"]
        for eid, entry in valid_entries:
            entry_map[eid] = {
                "entry_id": eid,
                "name": entry.name,
                "status": "seeded",
                "update_at": str(entry.update_at or ""),
                "first_seen_at": ts,
                "last_checked_at": ts,
                "pushed_at": "",
                "missing_fields": [],
            }
        node["baseline_seeded"] = True
        node["seeded_at"] = ts
        node["last_probe_at"] = ts
        self.save()
        return len(entry_map)

    def _sanitize_flood_backlog(
        self,
        game_id: str,
        *,
        max_allowed: int = DEFAULT_MAX_NEW_PER_CYCLE,
        include_watching: bool = True,
        now: datetime | None = None,
    ) -> int:
        """去重并折叠异常批量残留的 ready/watching 记录，防止重启后继续刷屏。"""
        ts = _now_iso(now)
        node = self._game_node(game_id)
        entry_map = node["entries"]
        mutated = _deduplicate_entries_by_name(entry_map)
        suppressed = 0

        if max_allowed > 0:
            cohort_counts: dict[str, int] = {}
            for rec in entry_map.values():
                if not isinstance(rec, dict):
                    continue
                if rec.get("status") not in ("watching", "ready", "pushed", "expired"):
                    continue
                fsa = str(rec.get("first_seen_at") or "").strip()
                if fsa:
                    cohort_counts[fsa] = cohort_counts.get(fsa, 0) + 1

            target_statuses = ("ready", "watching") if include_watching else ("ready",)
            for rec in entry_map.values():
                if not isinstance(rec, dict) or rec.get("status") not in target_statuses:
                    continue
                fsa = str(rec.get("first_seen_at") or "").strip()
                if fsa and cohort_counts.get(fsa, 0) > max_allowed:
                    rec["status"] = "seeded"
                    rec["last_checked_at"] = ts
                    suppressed += 1
                    mutated = True

            ready_recs = [
                rec
                for rec in entry_map.values()
                if isinstance(rec, dict) and rec.get("status") == "ready"
            ]
            if len(ready_recs) > max_allowed:
                for rec in ready_recs:
                    rec["status"] = "seeded"
                    rec["last_checked_at"] = ts
                suppressed += len(ready_recs)
                mutated = True

            if include_watching:
                watching_recs = [
                    rec
                    for rec in entry_map.values()
                    if isinstance(rec, dict) and rec.get("status") == "watching"
                ]
                if len(watching_recs) > max_allowed:
                    for rec in watching_recs:
                        rec["status"] = "seeded"
                        rec["last_checked_at"] = ts
                    suppressed += len(watching_recs)
                    mutated = True

        if mutated:
            self.save()
        return suppressed

    @_locked
    def sanitize_ready_backlog(
        self,
        game_id: str,
        *,
        max_ready: int = DEFAULT_MAX_NEW_PER_CYCLE,
        now: datetime | None = None,
    ) -> int:
        """清理异常积压的待推送 ready 记录。"""
        return self._sanitize_flood_backlog(
            game_id,
            max_allowed=max_ready,
            include_watching=False,
            now=now,
        )

    @_locked
    def diff_catalog(
        self,
        game_id: str,
        entries: Sequence[CatalogEntry],
        *,
        now: datetime | None = None,
        watch_ttl_days: int = 14,
        max_new_per_cycle: int = DEFAULT_MAX_NEW_PER_CYCLE,
    ) -> CatalogDiff:
        """比对阶段一探测目录与持久化状态，产出待同步/复检/更新条目列表。"""
        dt_now = now or datetime.now(timezone.utc).astimezone()
        ts = _now_iso(dt_now)
        node = self._game_node(game_id)

        valid_entries = _unique_entries(entries)

        if not valid_entries:
            return CatalogDiff(
                game_id=game_id,
                is_first_seed=not bool(node.get("baseline_seeded")),
            )

        if not node.get("baseline_seeded") or not node.get("entries"):
            seeded_count = self.seed_baseline(
                game_id,
                [entry for _, entry in valid_entries],
                now=dt_now,
            )
            return CatalogDiff(
                game_id=game_id,
                is_first_seed=True,
                baseline_seeded_count=seeded_count,
            )

        anomaly_reseeded = self._sanitize_flood_backlog(
            game_id,
            max_allowed=max_new_per_cycle,
            include_watching=True,
            now=dt_now,
        )

        entry_map = node["entries"]
        by_norm_name: dict[str, str] = {}
        for rec_eid, rec in entry_map.items():
            if not isinstance(rec, dict):
                continue
            norm_name = normalize_key(str(rec.get("name") or ""))
            if norm_name and norm_name not in by_norm_name:
                by_norm_name[norm_name] = str(rec_eid)

        new_entries: list[CatalogEntry] = []
        watching_entries: list[CatalogEntry] = []
        updated_entries: list[CatalogEntry] = []
        expired_ids: list[str] = []
        candidate_new: list[tuple[str, CatalogEntry]] = []

        ttl = timedelta(days=max(1, int(watch_ttl_days)))

        for eid, entry in valid_entries:
            existing = entry_map.get(eid)
            if not isinstance(existing, dict):
                norm_name = normalize_key(entry.name)
                old_eid = by_norm_name.get(norm_name) if norm_name else None
                if old_eid and old_eid != eid and isinstance(entry_map.get(old_eid), dict):
                    rec = entry_map.pop(old_eid)
                    rec["entry_id"] = eid
                    rec["name"] = entry.name or rec.get("name", "")
                    entry_map[eid] = rec
                    by_norm_name[norm_name] = eid
                    existing = rec

            if not isinstance(existing, dict):
                candidate_new.append((eid, entry))
                continue

            status = str(existing.get("status") or "seeded")
            if status not in _SUB_STATUSES:
                status = "seeded"

            if status == "watching":
                first_dt = _parse_iso(existing.get("first_seen_at", ""))
                if first_dt is not None and (dt_now - first_dt) > ttl:
                    existing["status"] = "expired"
                    existing["last_checked_at"] = ts
                    expired_ids.append(eid)
                else:
                    existing["name"] = entry.name or existing.get("name", "")
                    existing["last_checked_at"] = ts
                    watching_entries.append(entry)
            elif status in ("seeded", "pushed"):
                new_upd = str(entry.update_at or "")
                old_upd = str(existing.get("update_at") or "")
                if new_upd and new_upd != old_upd:
                    existing["name"] = entry.name or existing.get("name", "")
                    updated_entries.append(entry)

        if max_new_per_cycle > 0 and len(candidate_new) > max_new_per_cycle:
            for eid, entry in candidate_new:
                entry_map[eid] = {
                    "entry_id": eid,
                    "name": entry.name,
                    "status": "seeded",
                    "update_at": str(entry.update_at or ""),
                    "first_seen_at": ts,
                    "last_checked_at": ts,
                    "pushed_at": "",
                    "missing_fields": [],
                }
            anomaly_reseeded += len(candidate_new)
        else:
            for eid, entry in candidate_new:
                entry_map[eid] = {
                    "entry_id": eid,
                    "name": entry.name,
                    "status": "watching",
                    "update_at": str(entry.update_at or ""),
                    "first_seen_at": ts,
                    "last_checked_at": ts,
                    "pushed_at": "",
                    "missing_fields": [],
                }
                new_entries.append(entry)

        if max_new_per_cycle > 0 and len(watching_entries) > max_new_per_cycle:
            for entry in watching_entries:
                weid = str(entry.entry_id or entry.name).strip()
                wrec = entry_map.get(weid)
                if isinstance(wrec, dict):
                    wrec["status"] = "seeded"
                    wrec["last_checked_at"] = ts
                    anomaly_reseeded += 1
            watching_entries.clear()

        node["last_probe_at"] = ts
        self.save()
        return CatalogDiff(
            game_id=game_id,
            is_first_seed=False,
            new_entries=new_entries,
            watching_entries=watching_entries,
            updated_entries=updated_entries,
            expired_ids=expired_ids,
            anomaly_reseeded_count=anomaly_reseeded,
        )

    @_locked
    def record_sync_outcome(
        self,
        game_id: str,
        entry: CatalogEntry,
        *,
        ready: bool,
        missing_fields: Sequence[str] = (),
        push_readiness_required: bool = True,
        is_new_or_watching: bool = True,
        now: datetime | None = None,
    ) -> str:
        """根据阶段二抓取与攻略就绪校验结果更新角色状态，返回最新 status。"""
        ts = _now_iso(now)
        node = self._game_node(game_id)
        entry_map = node["entries"]
        eid = str(entry.entry_id or entry.name).strip()
        rec = entry_map.get(eid) or {
            "entry_id": eid,
            "name": entry.name,
            "status": "watching",
            "update_at": str(entry.update_at or ""),
            "first_seen_at": ts,
            "last_checked_at": ts,
            "pushed_at": "",
            "missing_fields": [],
        }

        rec["name"] = entry.name or rec.get("name", "")
        rec["update_at"] = str(entry.update_at or rec.get("update_at") or "")
        rec["last_checked_at"] = ts
        rec["missing_fields"] = [str(m) for m in missing_fields]

        prev_status = str(rec.get("status") or "seeded")
        if is_new_or_watching and prev_status in ("watching", "ready"):
            if ready or not push_readiness_required:
                rec["status"] = "ready"
            else:
                rec["status"] = "watching"
        elif prev_status not in _SUB_STATUSES:
            rec["status"] = "seeded"

        entry_map[eid] = rec
        self.save()
        return str(rec["status"])

    @_locked
    def mark_pushed(
        self,
        game_id: str,
        entry_id: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        """将就绪角色标记为已推送（防止后续轮次重复发送）。"""
        ts = _now_iso(now)
        node = self._game_node(game_id)
        rec = (node.get("entries") or {}).get(str(entry_id).strip())
        if not isinstance(rec, dict):
            return False
        rec["status"] = "pushed"
        rec["pushed_at"] = ts
        rec["last_checked_at"] = ts
        rec["push_fail_count"] = 0
        self.save()
        return True

    @_locked
    def record_push_failure(
        self,
        game_id: str,
        entry_id: str,
        *,
        max_retries: int = 3,
        now: datetime | None = None,
    ) -> tuple[int, bool]:
        """记录全订阅发送失败次数；未达上限保留 ready 待下次重试，达到上限则止损标为 pushed。"""
        ts = _now_iso(now)
        node = self._game_node(game_id)
        rec = (node.get("entries") or {}).get(str(entry_id).strip())
        if not isinstance(rec, dict):
            return 0, True
        fail_count = int(rec.get("push_fail_count") or 0) + 1
        rec["push_fail_count"] = fail_count
        rec["last_checked_at"] = ts
        gave_up = fail_count >= max(1, int(max_retries))
        if gave_up:
            rec["status"] = "pushed"
            rec["pushed_at"] = ts
        self.save()
        return fail_count, gave_up

    @_locked
    def get_pending_ready_items(self, game_id: str) -> list[dict[str, Any]]:
        """返回处于 ready 但尚未完成 mark_pushed 的角色记录。"""
        node = self._game_node(game_id)
        entries = node.get("entries") or {}
        return [
            dict(rec)
            for rec in entries.values()
            if isinstance(rec, dict) and rec.get("status") == "ready"
        ]

    @_locked
    def list_tracked_games(self) -> list[str]:
        """返回 push_state 中已记录的所有游戏 ID。"""
        return [str(g) for g in (self._data.get("games") or {}).keys() if g]

    @_locked
    def get_game_summary(self, game_id: str) -> dict[str, Any]:
        """汇总指定游戏的基线状态与各状态条目计数。"""
        node = self._game_node(game_id)
        counts = {"seeded": 0, "watching": 0, "ready": 0, "pushed": 0, "expired": 0}
        for rec in (node.get("entries") or {}).values():
            if not isinstance(rec, dict):
                continue
            st = str(rec.get("status") or "seeded")
            counts[st] = counts.get(st, 0) + 1
        return {
            "baseline_seeded": bool(node.get("baseline_seeded")),
            "seeded_at": str(node.get("seeded_at") or ""),
            "last_probe_at": str(node.get("last_probe_at") or ""),
            "total": sum(counts.values()),
            "counts": counts,
        }


@dataclass(frozen=True)
class ReconciledGameConfig:
    """插件升级时游戏启用/默认列表与历史已知适配器状态的对齐结果。"""

    enabled_games: list[str]
    default_games: list[str]
    newly_added_games: list[str] = field(default_factory=list)
    enabled_mutated: bool = False
    default_mutated: bool = False
    known_games: list[str] = field(default_factory=list)


def reconcile_game_list_config(
    *,
    registered_ids: Sequence[str],
    configured_enabled: Sequence[str] | None,
    configured_default: Sequence[str] | None,
    state_path: Path | str,
    push_state_games: Sequence[str] = (),
    has_existing_runtime_data: bool = False,
    on_corrupt: Callable[[Path, Path | None, str], None] | None = None,
    now: datetime | None = None,
) -> ReconciledGameConfig:
    """将持久化配置中的游戏列表与当前已注册适配器对齐，仅将版本新增游戏自动合入一次。"""
    reg_list = list(dict.fromkeys(str(g).strip() for g in registered_ids if str(g).strip()))
    reg_set = set(reg_list)

    raw_enabled = list(
        dict.fromkeys(
            g for g in (str(x).strip() for x in (configured_enabled or ())) if g in reg_set
        )
    )
    raw_default = list(
        dict.fromkeys(
            g for g in (str(x).strip() for x in (configured_default or ())) if g in reg_set
        )
    )
    has_explicit_enabled = bool(raw_enabled)
    has_explicit_default = bool(raw_default)

    path = Path(state_path)
    state_existed = False
    prior_known_list: list[str] = []
    prior_known: set[str] = set()

    if path.is_file() and path.stat().st_size > 0:
        corrupt_reason = ""
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("known_games"), list):
                prior_known_list = list(
                    dict.fromkeys(
                        str(g).strip() for g in loaded["known_games"] if str(g).strip()
                    )
                )
                prior_known = set(prior_known_list)
                state_existed = True
            else:
                corrupt_reason = "JSON 结构缺少 known_games 列表"
        except Exception as exc:
            corrupt_reason = str(exc)

        if not state_existed:
            backup = _backup_corrupt_file(path)
            if on_corrupt is not None:
                try:
                    on_corrupt(path, backup, corrupt_reason)
                except Exception:
                    pass

    if state_existed:
        newly_added = [g for g in reg_list if g not in prior_known]
    else:
        if not has_explicit_enabled:
            newly_added = []
        elif set(raw_enabled) == set(_LEGACY_V2_DEFAULT_GAMES) or has_existing_runtime_data:
            inferred_prior = (
                set(_LEGACY_V2_DEFAULT_GAMES)
                | set(raw_enabled)
                | {str(g).strip() for g in push_state_games if str(g).strip() in reg_set}
            )
            newly_added = [g for g in reg_list if g not in inferred_prior]
        else:
            newly_added = []

    if has_explicit_enabled:
        final_enabled = list(raw_enabled)
        for gid in newly_added:
            if gid not in final_enabled:
                final_enabled.append(gid)
        enabled_mutated = final_enabled != raw_enabled
    else:
        final_enabled = list(reg_list)
        enabled_mutated = False

    final_enabled_set = set(final_enabled)
    if has_explicit_default:
        old_enabled_set = set(raw_enabled) if has_explicit_enabled else set(reg_list)
        final_default = [g for g in raw_default if g in final_enabled_set]
        if newly_added and set(raw_default) >= old_enabled_set:
            for gid in newly_added:
                if gid in final_enabled_set and gid not in final_default:
                    final_default.append(gid)
        if not final_default:
            final_default = list(final_enabled)
        default_mutated = final_default != raw_default
    else:
        final_default = list(final_enabled)
        default_mutated = False

    merged_known = list(dict.fromkeys([*prior_known_list, *reg_list]))
    if not state_existed or merged_known != prior_known_list:
        _atomic_write_json(
            path,
            {
                "version": 1,
                "known_games": merged_known,
                "updated_at": _now_iso(now),
            },
        )

    return ReconciledGameConfig(
        enabled_games=final_enabled,
        default_games=final_default,
        newly_added_games=newly_added,
        enabled_mutated=enabled_mutated,
        default_mutated=default_mutated,
        known_games=merged_known,
    )
