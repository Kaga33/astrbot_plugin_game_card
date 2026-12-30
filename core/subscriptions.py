"""多游戏会话订阅持久化、目标解析、权限校验与巡检推送状态机（零 AstrBot 依赖）。"""

from __future__ import annotations

import hashlib
import json
import threading
from functools import wraps
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .aliases import normalize_key
from .models import CatalogEntry, unique_catalog_entries
from .paths import get_runtime_paths
from .storage import atomic_write_text

_ALL_TOKENS = frozenset({"all", "全部", "所有", "全选", "*"})
_ADMIN_ROLES = frozenset({"admin", "owner", "administrator", "creator", "群主", "管理员"})
DEFAULT_MAX_NEW_PER_CYCLE = 5
MAX_PUSH_FAILURES = 3
MAX_GUIDE_AGE = timedelta(days=90)
_FINISHED = ("pushed", "partial", "failed", "skipped")
_STATUS_PRIORITY = {"pushed": 7, "partial": 6, "failed": 5, "skipped": 5,
                    "seeded": 4, "expired": 3, "ready": 2, "watching": 1, "preview": 1}
_SUB_STATUSES = frozenset(_STATUS_PRIORITY)
_LEGACY_THREE_GAMES = frozenset({"wuthering_waves", "zzz", "endfield"})
_LEGACY_FOUR_GAMES = _LEGACY_THREE_GAMES | {"nte"}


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


def _valid_session(rec: Any) -> bool:
    if not isinstance(rec, dict) or not isinstance(rec.get("games", []), list):
        return False
    ids = rec.get("ids", {})
    return isinstance(ids, dict) and all(isinstance(sid, str) and sid for sid in ids.values())


def _valid_push_record(rec: Any) -> bool:
    if not isinstance(rec, dict) or not isinstance(rec.get("deliveries", {}), dict):
        return False
    if type(rec.get("push_fail_count", 0)) is not int:
        return False
    return all(
        sid and isinstance(d, dict) and d.get("status") in ("pending", "sent", "skipped", "failed")
        and type(d.get("failures")) is int and 0 <= d["failures"] <= MAX_PUSH_FAILURES
        for sid, d in rec.get("deliveries", {}).items()
    )


def _stop_tracking(rec: dict[str, Any], ts: str, *, expired: bool = False) -> None:
    """熔断或到期会终止剩余会话，保留已经写入的成功/失败结果。"""
    rec["status"] = "expired" if expired else "seeded"
    rec["last_checked_at"] = ts
    if not expired:
        rec["suppressed"] = True
    for delivery in rec.get("deliveries", {}).values():
        if delivery["status"] == "pending":
            delivery["status"] = "skipped"


def _legacy_pending_guide(rec: dict[str, Any]) -> bool:
    missing = rec.get("missing_fields") or []
    if not isinstance(missing, list):
        return False
    # 旧版鸣潮记录具体缺项，未单独保存 guide_pending。单个图标或材料缺项不算预告档案。
    return "guide_pending" in missing or all(k in missing for k in ("weapons", "teams", "echoes", "skills"))


def _review_time(rec: dict[str, Any], entry: CatalogEntry) -> datetime | None:
    """排期与辅助请求成败无关。已核实的限制随同名记录迁移，新公告可修订。"""
    if entry.review_after:
        rec["review_after"] = entry.review_after
    # 仅因排期进入等待的角色，到点可正常复查。曾确认预告则还要等到明确解除。
    if entry.is_preview is True and rec.get("review_after"):
        rec["preview_observed"] = True
    elif entry.is_preview is False:
        rec.pop("preview_observed", None)
    return _parse_iso(rec.get("review_after"))


def _historical_release(entry: CatalogEntry, seeded_at: datetime | None, now: datetime) -> bool:
    """已有历史开放证据的补录不占本轮新品名额。仅用于完全没有旧状态的条目。"""
    if not seeded_at and (entry.raw or {}).get("cn_historical") is True:
        return True
    released = _parse_iso(entry.released_at)
    if not released or released > now:
        return False
    return (seeded_at is not None and released <= seeded_at) or now - released > MAX_GUIDE_AGE


def _save_preview_queue(
    node: dict, entries: Sequence[tuple[str, CatalogEntry]], pending: Sequence[str],
) -> None:
    """缺页时保留待核实角色。同名换 ID 已由本轮核验接管，不能再用旧 ID 排队。"""
    queue = list(pending)
    if node.get("pending_previews"):
        present = {normalize_key(e.name) for _, e in entries}
        for eid in node["pending_previews"]:
            prior = node["entries"].get(eid)
            if prior and not prior.get("suppressed") and normalize_key(prior.get("name")) not in present:
                queue.append(eid)
    if queue:
        node["pending_previews"] = queue
    else:
        node.pop("pending_previews", None)


def _suppress_preview_flood(node: dict, limit: int, ts: str) -> int:
    """首次建档与旧基线复核共用熔断，预算未轮到的候选也计入同批。"""
    if limit <= 0:
        return 0
    pending = set(node.get("pending_previews", []))
    batch = [
        rec for eid, rec in node["entries"].items()
        if rec.get("first_seen_at") == node.get("seeded_at") and not rec.get("suppressed")
        and (rec.get("status") == "preview"
             or (rec.get("status") == "seeded" and eid in pending and rec.get("preview_unknown")))
    ]
    if len(batch) <= limit:
        return 0
    for rec in batch:
        _stop_tracking(rec, ts)
    return len(batch)


def _review_entry(
    rec: dict[str, Any], entry: CatalogEntry, *, first: datetime | None, now: datetime,
    seeded_at: str, review_baseline: bool,
) -> str:
    """根据同一角色的预告、开放与目录修订变化决定本轮状态，保留会话记录。"""
    status = rec.get("status", "seeded")
    if status not in _SUB_STATUSES:
        return "seeded"
    if status in _FINISHED or rec.get("suppressed"):
        return status
    if status in ("seeded", "expired") and (rec.get("pushed_at") or rec.get("deliveries")):
        return status
    scheduled = _review_time(rec, entry)
    if scheduled and now < scheduled:
        return "preview"
    if status in ("seeded", "expired"):
        original = first and rec.get("first_seen_at") == seeded_at
        migration = review_baseline and (original or status == "expired")
        unknown = original and (migration or rec.get("preview_unknown"))
        if unknown and entry.is_preview is not None:
            rec.pop("preview_unknown", None)
        elif unknown:
            rec["preview_unknown"] = True
        released = _parse_iso(entry.released_at)
        if entry.is_preview and (migration or unknown):
            return "preview"
        # 旧基线可能在预告期内建立，直至开池后才升级。仅恢复当时已见的预告。
        if first and scheduled and first < scheduled <= now and now - scheduled <= MAX_GUIDE_AGE:
            if entry.is_preview is not False:
                return "preview"
            rec["watch_started_at"] = _now_iso(now)
            return "watching"
        if first and released and first < released <= now and now - released <= MAX_GUIDE_AGE:
            rec["watch_started_at"] = _now_iso(now)
            return "watching"
        if (migration and status == "expired" and first and now - first <= MAX_GUIDE_AGE
                and _legacy_pending_guide(rec)):
            return "watching"
        return status

    if entry.is_preview or (status == "preview" and entry.is_preview is None):
        return "preview"
    revision_changed = entry.update_at and entry.update_at != rec.get("update_at")
    if status == "preview" or (status == "ready" and revision_changed):
        rec["watch_started_at"] = _now_iso(now)
        return "watching"
    return status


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

    # 先识别包含空格的完整别名，避免将 Honkai Star Rail 拆成三个未知参数。
    for adapter in adapter_list:
        for alias in (adapter.display_name, *adapter.aliases):
            words = alias.split()
            if len(words) > 1:
                pattern = r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?!\w)"
                raw = re.sub(pattern, adapter.game_id, raw, flags=re.I)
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
                        and all(_valid_session(rec) for rec in loaded["sessions"].values())):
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
                "ids": {**rec.get("ids", {}), **{gid: uuid4().hex for gid in added}},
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
                    "ids": {g: sid for g, sid in rec.get("ids", {}).items() if g in remaining},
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
    def subscription_id(self, umo: str, game_id: str) -> str:
        """一个会话每次重新订阅都使用新编号。旧版订阅沿用稳定编号，避免重启丢失重试进度。"""
        rec = self._data["sessions"].get(umo)
        if not rec or game_id not in rec.get("games", []):
            return ""
        sid = rec.get("ids", {}).get(game_id)
        if sid:
            return sid
        return hashlib.sha256(f"{game_id}\0{umo}".encode()).hexdigest()

    @_locked
    def subscribers_by_id(self, game_id: str) -> dict[str, str]:
        return {self.subscription_id(umo, game_id): umo for umo in self.list_subscribers(game_id)}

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
    current_ready_count: int = 0
    waiting_preview_ids: set[str] = field(default_factory=set)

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
                                and isinstance(node.get("pending_previews", []), list)
                                and all(isinstance(eid, str) for eid in node.get("pending_previews", []))
                                and all(_valid_push_record(rec) for rec in node.get("entries", {}).values())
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
    def preview_candidates(
        self, game_id: str, entries: Sequence[CatalogEntry], *, preview_revision: int = 0,
    ) -> tuple[list[CatalogEntry], frozenset[str]]:
        """返回按待查顺序排列的候选和缺标记时仍需等待的 ID，兼容同名换 ID。"""
        node = self._game_node(game_id)
        known = node["entries"]
        by_name = {normalize_key(rec.get("name") or ""): eid for eid, rec in known.items()}
        pending = node.get("pending_previews", [])
        order = {eid: i for i, eid in enumerate(pending)}
        upgrade = preview_revision and node.get("preview_revision") != preview_revision
        candidates = []
        held = set()
        for entry in entries:
            eid = entry.entry_id
            prior = eid if eid in known else by_name.get(normalize_key(entry.name))
            rec = known.get(prior, {})
            status = rec.get("status")
            if (rec.get("suppressed") or status in _FINISHED
                    or (status in ("seeded", "expired") and (rec.get("pushed_at") or rec.get("deliveries")))):
                continue
            # 目录可在换 ID 或修订不变时后补角标。未终结条目每轮先由适配器本地筛查。
            recheck = (upgrade and status == "seeded") or (
                preview_revision and status in ("watching", "ready")
            )
            if (not node.get("preview_reviewed") or status in (None, "preview")
                    or rec.get("review_pending") or prior in order
                    or ((recheck or rec.get("preview_unknown")) and entry.raw)):
                candidates.append((order.get(prior, len(pending)), entry))
                if (prior in order or rec.get("preview_observed")
                        or (status == "preview" and not rec.get("review_after")
                            and not rec.get("review_pending"))):
                    held.add(eid)
        candidates.sort(key=lambda pair: pair[0])
        return [entry for _, entry in candidates], frozenset(held)

    @_locked
    def seed_baseline(
        self,
        game_id: str,
        entries: Sequence[CatalogEntry],
        *,
        now: datetime | None = None,
        preview_reviewed: bool = True,
        max_new_per_cycle: int = DEFAULT_MAX_NEW_PER_CYCLE,
    ) -> int:
        """首轮只记状态。确认预告的条目等标记解除后再查攻略。"""
        valid_entries = _unique_entries(entries)
        if not valid_entries:
            return 0

        ts = _now_iso(now)
        node = self._game_node(game_id)
        entry_map = node["entries"]
        dt_now = _parse_iso(ts)
        for eid, entry in valid_entries:
            entry_map[eid] = rec = {
                "entry_id": eid,
                "name": entry.name,
                "status": "seeded",
                "update_at": str(entry.update_at or ""),
                "first_seen_at": ts,
                "last_checked_at": ts,
                "pushed_at": "",
                "missing_fields": [],
            }
            scheduled = _review_time(rec, entry)
            if entry.is_preview or (scheduled and dt_now < scheduled):
                rec["status"] = "preview"
            elif entry.is_preview is None:
                rec["preview_unknown"] = True
        node["baseline_seeded"] = True
        node["preview_reviewed"] = preview_reviewed
        node["seeded_at"] = ts
        node["last_probe_at"] = ts
        _suppress_preview_flood(node, max_new_per_cycle, ts)
        self.save()
        return len(entry_map)

    def _sanitize_flood_backlog(
        self,
        game_id: str,
        *,
        max_allowed: int = DEFAULT_MAX_NEW_PER_CYCLE,
        include_watching: bool = True,
        watch_since: datetime | None = None,
        catalog: Sequence[CatalogEntry] | None = None,
        now: datetime | None = None,
    ) -> int:
        """去重并折叠异常批量残留的 ready/watching 记录，防止重启后继续刷屏。"""
        ts = _now_iso(now)
        node = self._game_node(game_id)
        entry_map = node["entries"]
        mutated = _deduplicate_entries_by_name(entry_map)
        suppressed = 0

        if max_allowed > 0:
            # 同批异常仍按整批熔断。跨批次积压只统计本轮能复核的角色，换 ID 前先按姓名核对。
            present = {normalize_key(e.name) for e in catalog} if catalog is not None else None
            cohort_counts: dict[str, int] = {}
            for rec in entry_map.values():
                if not isinstance(rec, dict):
                    continue
                if rec.get("status") not in ("watching", "ready", "preview", "expired", *_FINISHED):
                    continue
                fsa = str(rec.get("first_seen_at") or "").strip()
                if fsa:
                    cohort_counts[fsa] = cohort_counts.get(fsa, 0) + 1

            target_statuses = ("ready", "watching", "preview") if include_watching else ("ready",)
            for rec in entry_map.values():
                if not isinstance(rec, dict) or rec.get("status") not in target_statuses:
                    continue
                fsa = str(rec.get("first_seen_at") or "").strip()
                if fsa and cohort_counts.get(fsa, 0) > max_allowed:
                    _stop_tracking(rec, ts)
                    suppressed += 1
                    mutated = True

            ready_recs = [
                rec
                for rec in entry_map.values()
                if isinstance(rec, dict) and rec.get("status") == "ready"
                and (present is None or normalize_key(rec.get("name") or "") in present)
            ]
            if len(ready_recs) > max_allowed:
                for rec in ready_recs:
                    _stop_tracking(rec, ts)
                suppressed += len(ready_recs)
                mutated = True

            if include_watching:
                watching_recs = []
                for rec in entry_map.values():
                    if rec.get("status") != "watching":
                        continue
                    started = _parse_iso(rec.get("watch_started_at") or rec.get("first_seen_at"))
                    if watch_since and started and started < watch_since:
                        continue  # 跨批次低频观察不构成单轮积压，异常同批记录已由上方熔断。
                    watching_recs.append(rec)
                if len(watching_recs) > max_allowed:
                    for rec in watching_recs:
                        _stop_tracking(rec, ts)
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
        catalog: Sequence[CatalogEntry] | None = None,
        now: datetime | None = None,
    ) -> int:
        """清理异常积压的待推送 ready 记录。"""
        return self._sanitize_flood_backlog(
            game_id,
            max_allowed=max_ready,
            include_watching=False,
            catalog=catalog,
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
        preview_reviewed: bool = True,
        pending_previews: Sequence[str] = (),
        preview_revision: int = 0,
        review_schedule: Mapping[tuple[str, str], str] | None = None,
    ) -> CatalogDiff:
        """比对阶段一探测目录与持久化状态，产出待同步/复检/更新条目列表。"""
        dt_now = now or datetime.now(timezone.utc).astimezone()
        if dt_now.tzinfo is None:
            dt_now = dt_now.replace(tzinfo=timezone.utc)
        ts = _now_iso(dt_now)
        node = self._game_node(game_id)

        valid_entries = _unique_entries(entries)

        if not valid_entries:
            return CatalogDiff(
                game_id=game_id,
                is_first_seed=not bool(node.get("baseline_seeded")),
            )

        upgrade = preview_revision and node.get("preview_revision") != preview_revision
        if preview_reviewed:
            if preview_revision:
                node["preview_revision"] = preview_revision
            _save_preview_queue(node, valid_entries, pending_previews)
        if not node.get("baseline_seeded") or not node.get("entries"):
            seeded_count = self.seed_baseline(
                game_id,
                [entry for _, entry in valid_entries],
                now=dt_now,
                preview_reviewed=preview_reviewed,
                max_new_per_cycle=max_new_per_cycle,
            )
            return CatalogDiff(
                game_id=game_id,
                is_first_seed=True,
                baseline_seeded_count=seeded_count,
            )

        ttl = timedelta(days=max(1, int(watch_ttl_days)))
        anomaly_reseeded = self._sanitize_flood_backlog(
            game_id,
            max_allowed=max_new_per_cycle,
            include_watching=True,
            watch_since=dt_now - ttl,
            catalog=entries,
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
        pending_ids = set(pending_previews)
        historical_ids: set[str] = set()
        seeded_at = _parse_iso(node.get("seeded_at"))
        slow_checks: list[tuple[datetime, CatalogEntry]] = []
        review_baseline = not node.get("preview_reviewed")
        current_ready_count = 0
        if review_baseline or upgrade:
            # 升级首轮非空目录也可能缺页。未出现的旧条目保留一次独立的复查机会。
            for rec in entry_map.values():
                status = rec.get("status")
                if not rec.get("suppressed") and (
                    status == "seeded" or (review_baseline and status == "expired")
                    or (upgrade and status in ("watching", "ready"))
                ):
                    rec["review_pending"] = True

        for eid, entry in valid_entries:
            existing = entry_map.get(eid)
            if not isinstance(existing, dict):
                norm_name = normalize_key(entry.name)
                old_eid = by_norm_name.get(norm_name) if norm_name else None
                if old_eid and old_eid != eid and isinstance(entry_map.get(old_eid), dict):
                    rec = entry_map.pop(old_eid)
                    # 升级首轮恰逢换 ID 时，旧记录还没有排期。先按原 ID 和全名查证。
                    if review_schedule and rec.get("name") == entry.name:
                        scheduled_at = review_schedule.get((old_eid, entry.name))
                        if scheduled_at:
                            rec["review_after"] = scheduled_at
                    rec["entry_id"] = eid
                    rec["name"] = entry.name or rec.get("name", "")
                    entry_map[eid] = rec
                    by_norm_name[norm_name] = eid
                    existing = rec

            if not isinstance(existing, dict):
                candidate_new.append((eid, entry))
                if _historical_release(entry, seeded_at, dt_now):
                    historical_ids.add(eid)
                continue

            if normalize_key(existing.get("name") or "") != normalize_key(entry.name):
                # 不将历史 ID 的资格或会话重试转给另一个角色。
                continue
            first = _parse_iso(existing.get("first_seen_at"))
            status = existing["status"] = _review_entry(
                existing, entry, first=first, now=dt_now, seeded_at=node.get("seeded_at", ""),
                review_baseline=existing.pop("review_pending", False) or review_baseline,
            )

            if eid in pending_ids and status in ("ready", "watching"):
                if preview_reviewed:
                    existing["status"] = "preview"
                else:
                    # 全批失败时不能推断普通角色有角标。保留原状态和会话，复核后恢复。
                    existing["review_pending"] = True
            elif status == "ready":
                current_ready_count += 1
            elif status == "watching":
                started = _parse_iso(existing.get("watch_started_at")) or first or dt_now
                age = dt_now - started
                if age > max(ttl, MAX_GUIDE_AGE):
                    _stop_tracking(existing, ts, expired=True)
                    expired_ids.append(eid)
                elif age > ttl:
                    last = _parse_iso(existing.get("last_checked_at")) or started
                    changed = entry.update_at and entry.update_at != existing.get("update_at")
                    if changed or dt_now - last >= timedelta(days=1):
                        slow_checks.append((last, entry))
                else:
                    existing["last_checked_at"] = ts
                    watching_entries.append(entry)
            elif status in ("seeded", *_FINISHED) and eid not in pending_ids:
                if entry.update_at and entry.update_at != existing.get("update_at"):
                    updated_entries.append(entry)

        surge = max_new_per_cycle > 0 and len(candidate_new) - len(historical_ids) > max_new_per_cycle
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
            scheduled = _review_time(entry_map[eid], entry)
            if eid in historical_ids:
                entry_map[eid]["status"] = "seeded"
            elif surge:
                _stop_tracking(entry_map[eid], ts)
                anomaly_reseeded += 1
            elif (entry.is_preview or eid in pending_ids or not preview_reviewed
                  or (scheduled and dt_now < scheduled)):
                # 新条目与辅助目录同时出现故障时，先保留资格，待核实再启动阶段二。
                entry_map[eid]["status"] = "preview"
                if not preview_reviewed and not entry.is_preview:
                    entry_map[eid]["review_pending"] = True
            else:
                new_entries.append(entry)

        # 后续临时故障不能撤销已经完成的基线复核，否则会重新激活旧角色。
        node["preview_reviewed"] = preview_reviewed or bool(node.get("preview_reviewed"))
        anomaly_reseeded += _suppress_preview_flood(node, max_new_per_cycle, ts)

        if max_new_per_cycle > 0 and len(watching_entries) > max_new_per_cycle:
            for entry in watching_entries:
                weid = str(entry.entry_id or entry.name).strip()
                wrec = entry_map.get(weid)
                if isinstance(wrec, dict):
                    _stop_tracking(wrec, ts)
                    anomaly_reseeded += 1
            watching_entries.clear()

        # 只用剩余名额轮流复查一人。未轮到的记录不重置计时。
        if slow_checks:
            used = len(new_entries) + len(watching_entries) + current_ready_count
            if max_new_per_cycle <= 0 or used < max_new_per_cycle:
                _, entry = min(slow_checks, key=lambda pair: pair[0])
                watching_entries.append(entry)
                entry_map[str(entry.entry_id or entry.name).strip()]["last_checked_at"] = ts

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
            current_ready_count=current_ready_count,
            waiting_preview_ids=pending_ids | {
                eid for eid, rec in entry_map.items() if rec.get("status") == "preview"
            },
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
    def pending_deliveries(
        self, game_id: str, entry_id: str, subscription_ids: Sequence[str], *, enabled: bool,
    ) -> list[str]:
        """首次分发固定本次订阅范围。后续只缩减范围，退订、关推送或无订阅均不补发。"""
        rec = self._game_node(game_id)["entries"].get(entry_id)
        if not rec or rec.get("status") != "ready" or rec.get("review_pending"):
            return []
        ts = _now_iso()
        changed = False
        active = set(subscription_ids) if enabled else set()
        if "deliveries" not in rec:
            # 旧版只在全部失败时保留 ready。沿用剩余尝试次数，不迁移历史 pushed 为会话成功。
            failures = min(MAX_PUSH_FAILURES, max(0, int(rec.pop("push_fail_count", 0))))
            rec["deliveries"] = {
                sid: {"status": "pending" if failures < MAX_PUSH_FAILURES else "failed",
                      "failures": failures}
                for sid in subscription_ids if sid
            }
            changed = True
        pending = []
        for sid, delivery in rec["deliveries"].items():
            if delivery["status"] != "pending":
                continue
            if sid in active:
                pending.append(sid)
            else:
                delivery["status"] = "skipped"
                changed = True
        if changed or not pending:
            self._finish_delivery_round(rec, ts)
            self.save()
        return pending

    @staticmethod
    def _finish_delivery_round(rec: dict[str, Any], ts: str) -> None:
        states = {d["status"] for d in rec["deliveries"].values()}
        rec["last_checked_at"] = ts
        if "pending" in states:
            return
        if "sent" in states:
            rec["status"] = "pushed" if states == {"sent"} else "partial"
            rec["pushed_at"] = ts
        else:
            rec["status"] = "failed" if "failed" in states else "skipped"

    @_locked
    def record_delivery(
        self, game_id: str, entry_id: str, subscription_id: str, *, result: str,
    ) -> int:
        """每个会话执行完立即保存结果。返回该会话累计失败次数。"""
        rec = self._game_node(game_id)["entries"].get(entry_id)
        delivery = (rec or {}).get("deliveries", {}).get(subscription_id)
        if not delivery or delivery["status"] != "pending" or rec["status"] != "ready":
            return 0
        if result == "failed":
            delivery["failures"] += 1
            if delivery["failures"] >= MAX_PUSH_FAILURES:
                delivery["status"] = "failed"
        elif result in ("sent", "skipped"):
            delivery["status"] = result
        else:
            raise ValueError("未知会话推送结果")
        self._finish_delivery_round(rec, _now_iso())
        self.save()
        return delivery["failures"]

    @_locked
    def delivery_counts(self, game_id: str, subscription_id: str) -> dict[str, int]:
        """只统计这次订阅有明确记录的发送结果，不从旧版角色总数推断会话送达。"""
        counts = dict.fromkeys(("pending", "sent", "failed", "skipped"), 0)
        for rec in self._game_node(game_id)["entries"].values():
            delivery = rec.get("deliveries", {}).get(subscription_id)
            if delivery:
                counts[delivery["status"]] += 1
        return counts

    @_locked
    def get_pending_ready_items(self, game_id: str) -> list[dict[str, Any]]:
        """返回仍有推送资格的 ready 记录，等待复核的角色暂不进入待发。"""
        node = self._game_node(game_id)
        entries = node.get("entries") or {}
        return [
            dict(rec)
            for rec in entries.values()
            if isinstance(rec, dict) and rec.get("status") == "ready" and not rec.get("review_pending")
        ]

    @_locked
    def list_tracked_games(self) -> list[str]:
        """返回 push_state 中已记录的所有游戏 ID。"""
        return [str(g) for g in (self._data.get("games") or {}).keys() if g]

    @_locked
    def get_game_summary(self, game_id: str) -> dict[str, Any]:
        """汇总指定游戏的基线状态与各状态条目计数。"""
        node = self._game_node(game_id)
        counts = dict.fromkeys(_SUB_STATUSES, 0)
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

    prior_registered = prior_known & reg_set
    if state_existed:
        # 空清单或已全部移除的旧 ID 不能证明本版所有游戏都是新增项。
        newly_added = [g for g in reg_list if g not in prior_known] if prior_registered else []
    else:
        if not has_explicit_enabled:
            newly_added = []
        elif set(raw_enabled) in (_LEGACY_THREE_GAMES, _LEGACY_FOUR_GAMES) or has_existing_runtime_data:
            inferred_prior = (
                _LEGACY_THREE_GAMES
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
        # 启用列表留空时，旧版的“全部”只含当时已注册的游戏。定制订阅子集不扩展。
        old_enabled_set = set(raw_enabled) if has_explicit_enabled else prior_registered
        final_default = [g for g in raw_default if g in final_enabled_set]
        if newly_added and old_enabled_set and set(raw_default) >= old_enabled_set:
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
