"""BWIKI 共享线程安全限速器与 HTTP 重试判定工具（零 AstrBot 依赖）。"""

from __future__ import annotations

import threading
import time
import urllib.error
from collections.abc import Callable, Iterator
from typing import Any

_BWIKI_LOCK = threading.Lock()
_LAST_BWIKI_REQUEST_TS = 0.0
_RETRYABLE_STATUS_CODES = frozenset({429, 503, 567})


def wait_bwiki_slot(min_interval: float = 1.6) -> None:
    """按全局最小间隔为当前线程预留 BWIKI 请求时间槽并休眠等待。"""
    global _LAST_BWIKI_REQUEST_TS
    interval = max(0.0, float(min_interval))
    with _BWIKI_LOCK:
        now = time.monotonic()
        target = max(now, _LAST_BWIKI_REQUEST_TS + interval) if _LAST_BWIKI_REQUEST_TS > 0.0 else now
        _LAST_BWIKI_REQUEST_TS = target
    delay = target - now
    if delay > 0.0:
        time.sleep(delay)


def reset_bwiki_rate_limiter() -> None:
    """重置全局 BWIKI 限速状态（供单元测试隔离使用）。"""
    global _LAST_BWIKI_REQUEST_TS
    with _BWIKI_LOCK:
        _LAST_BWIKI_REQUEST_TS = 0.0


def is_bwiki_retryable_error(exc: Exception) -> bool:
    """优先依据 HTTPError.code 判断 BWIKI 异常是否可退避重试。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _RETRYABLE_STATUS_CODES
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code in _RETRYABLE_STATUS_CODES:
        return True
    msg = str(exc)
    return any(tok in msg for tok in ("HTTP Error 567", "HTTP Error 429", "HTTP Error 503"))


def iter_bwiki_pages(
    fetch: Callable[..., dict], params: dict[str, str], *, proxy: str | None, timeout: float,
) -> Iterator[dict[str, Any]]:
    """按 MediaWiki continuation 逐页查询，沿用调用方限速和重试。异常中止，避免落盘截断结果。"""
    cursor = {}
    seen: set[tuple] = set()
    for _ in range(50):
        page = fetch({**params, **cursor}, proxy=proxy, timeout=timeout)
        if not isinstance(page, dict) or "error" in page or not isinstance(page.get("query"), dict):
            raise ValueError("BWIKI 查询失败或响应不完整")
        yield page
        if "continue" not in page:
            return
        cursor = page["continue"]
        if (not isinstance(cursor, dict) or not cursor
                or any(k not in {"continue", "gcmcontinue", "rvcontinue"}
                       or not isinstance(v, str) or not v for k, v in cursor.items())):
            raise ValueError("BWIKI 分页标记无效")
        key = tuple(sorted(cursor.items()))
        if key in seen:
            raise ValueError("BWIKI 分页标记重复")
        seen.add(key)
    raise ValueError("BWIKI 分页超过上限")
