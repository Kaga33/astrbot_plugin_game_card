"""原神、星穹铁道的公开 HTTP 读取及分游戏简中词典。目录和开放证据不走旧缓存。"""
from __future__ import annotations

import re
import time
from pathlib import Path

from ..dict_cache import is_retryable_http_error, load_cached_dict, save_cached_dict
from .zzz.sources import http_get_json, http_post_json

_YATTA = {"genshin": ("gi", "chs"), "hsr": ("sr", "cn")}
_CACHE_SECONDS = 4 * 3600


def request_data(url: str, *, proxy: str | None = None, headers: dict | None = None,
                 payload: dict | None = None, timeout: float = 12, section: str = "",
                 yatta: bool = False) -> dict:
    """在超时预算内重试一次瞬态错误或空载荷，不让错误状态或空详情冒充成功。"""
    deadline = time.monotonic() + timeout
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("公开资料读取超时")
        try:
            opts = dict(headers=headers, proxy=proxy, timeout=remaining)
            result = http_get_json(url, **opts) if payload is None else http_post_json(url, payload, **opts)
        except Exception as exc:
            if attempt or not is_retryable_http_error(exc):
                raise
        else:
            ok = isinstance(result, dict) and (result.get("response") == 200 if yatta else result.get("retcode") == 0)
            data = result.get("data") if ok else None
            if isinstance(data, dict) and data and (not section or data.get(section)):
                return data
        if not attempt and deadline - time.monotonic() > 0.5:
            time.sleep(0.5)
    raise RuntimeError("公开接口返回错误状态或空资料，已停止使用本次响应")


def yatta_url(game_id: str, section: str, *, lang: str = "") -> str:
    host, default = _YATTA[game_id]
    return f"https://{host}.yatta.moe/api/v2/{lang or default}/{section}"


def _valid_items(items: object) -> bool:
    return bool(items) and isinstance(items, dict) and all(
        isinstance(row, dict) and str(row.get("id")) == key
        and isinstance(row.get("name"), str) and row["name"].strip()
        for key, row in items.items()
    )


def yatta_items(game_id: str, section: str, *, cache_dir: Path, proxy: str | None = None,
                lang: str = "") -> dict[str, dict]:
    """各栏目和语言独立刷新。只缓存完整映射，断网可继续使用上一次通过检查的词典。"""
    lang = lang or _YATTA[game_id][1]
    if section not in {"avatar", "item", "relic", "equipment", "weapon", "reliquary"} or lang not in {"chs", "cn", "en"}:
        raise ValueError("未知的资料栏目或语言")
    path = cache_dir / f"yatta_{game_id}_{section}_{lang}.json"
    previous = load_cached_dict(path)
    if not _valid_items(previous):
        previous = None
    if previous:
        try:
            if 0 <= time.time() - path.stat().st_mtime < _CACHE_SECONDS:
                return previous
        except OSError:
            pass
    try:
        data = request_data(yatta_url(game_id, section, lang=lang), proxy=proxy, yatta=True, section="items")
        items = data["items"]
        if not _valid_items(items):
            raise ValueError(f"{section} 词典条目编号或名称异常")
    except Exception:
        if previous:
            return previous
        raise
    save_cached_dict(path, items)
    return items


def fetch_profile(game_id: str, avatar_id: str, *, proxy: str | None = None) -> dict:
    if not re.fullmatch(r"\d{1,10}(?:-[a-z]{3,8})?", avatar_id):
        raise ValueError("角色编号无效")
    return request_data(yatta_url(game_id, f"avatar/{avatar_id}"), proxy=proxy, yatta=True, section="name")
