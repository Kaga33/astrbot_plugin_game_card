"""阶段一查名只保留目录姓名和英文标识。后台巡检始终独立探测最新目录。"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from pathlib import Path

from .aliases import MatchResult
from .models import CatalogEntry, unique_catalog_entries


CatalogNames = tuple[list[str], dict[str, str]]
_Key = tuple[Path, str, str | None]
HIT_TTL = 600.0
MISS_TTL = 60.0


class SyncCooldown(Exception):
    """在线查卡限流，调用方可按剩余秒数重试。"""

    def __init__(self, seconds: int):
        self.seconds = seconds
        super().__init__(f"在线同步触发过于频繁，请在 {seconds} 秒后再试")


def catalog_names(entries: Sequence[CatalogEntry]) -> CatalogNames:
    names, english = [], {}
    for entry in unique_catalog_entries(entries):
        name = entry.name.strip()
        names.append(name)
        raw = entry.raw if isinstance(entry.raw, dict) else {}
        alias = str(raw.get("en_name") or raw.get("prydwen_slug") or "").strip()
        if alias:
            english[name] = alias
    return names, english


class CatalogCache:
    """供多线程 HTTP 服务复用。按数据目录、游戏和代理隔离，同时到达的请求共用一次探测。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[_Key, tuple[float, CatalogNames]] = {}
        self._inflight: dict[_Key, Future[CatalogNames]] = {}

    def lookup(
        self, key: _Key, probe: Callable[[], CatalogNames], match: Callable[[CatalogNames], MatchResult],
    ) -> MatchResult:
        with self._lock:
            now = time.monotonic()
            for stale in [k for k, (ts, _) in self._cache.items() if now - ts >= HIT_TTL]:
                self._cache.pop(stale)
            cached = self._cache.get(key)
            if cached:
                result = match(cached[1])
                if result.canonical or result.ambiguous or now - cached[0] < MISS_TTL:
                    return result
            future = self._inflight.get(key)
            owner = future is None
            if owner:
                future = self._inflight[key] = Future()
        if owner:
            try:
                names = probe()
                with self._lock:
                    if names[0]:
                        self._cache[key] = (time.monotonic(), names)
                    else:
                        self._cache.pop(key, None)
                future.set_result(names)
            except BaseException as exc:
                if isinstance(exc, (ValueError, RuntimeError)):
                    # 适配器会在返回前主动拒绝重复 ID 或不完整目录，不能再使用历史命中。
                    with self._lock:
                        self._cache.pop(key, None)
                future.set_exception(exc)
                raise
            finally:
                with self._lock:
                    self._inflight.pop(key, None)
        return match(future.result())
