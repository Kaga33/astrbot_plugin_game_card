"""异环国服开放公告。只接受已开始的新增角色棋盘，不从预告或剧情反推实装。"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from html import unescape
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urljoin

from ...aliases import normalize_key
from ...dict_cache import load_cached_dict, save_cached_dict

CN_TIME = timezone(timedelta(hours=8))
NEWS = "https://yh.wanmei.com/news/gamebroad/"
_NOTICE = re.compile(r"https://yh\.wanmei\.com/news/gamebroad/(\d{8})/\d+\.html")
_NAME = r"[\u4e00-\u9fffA-Za-z0-9·]{1,20}"
_OPEN = re.compile(
    rf"全新(?:限定)?([SA])级角色「({_NAME})」开放时间[：:]"
    r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日(?:(\d{1,2})[:：](\d{2})|(?:版本更新|维护更新|更新维护)后)"
)


def _text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", "", markup)
    return re.sub(r"\s+", "", unescape(re.sub(r"<[^>]*>", "", markup)))


def _notices(index: str) -> dict[str, str]:
    notices = {}
    for href, body in re.findall(r"""(?is)<a\b[^>]*\bhref=["']([^"']+)["'][^>]*>(.*?)</a>""", index):
        url = urljoin(NEWS, href)
        title = re.search(r"(?is)<h2\b[^>]*>(.*?)</h2>", body)
        if title and _NOTICE.fullmatch(url):
            notices[url] = _text(title[1])
    return notices


def released_characters(page: str, url: str, now: datetime, *, delayed: bool = False) -> list[dict]:
    """按公告年月推断跨年开放日。维护后开放以公告结束时间为下限，延迟开服当日不抢跑。"""
    source = _NOTICE.fullmatch(url)
    if not source:
        return []
    try:
        posted = datetime.strptime(source[1], "%Y%m%d").date()
    except ValueError:
        return []
    now = now.astimezone(CN_TIME)
    text = _text(page)
    result = []
    for m in _OPEN.finditer(text):
        grade, name, year, month, day, hour, minute = m.groups()
        # 对齐同一个角色区块的棋盘说明，杜绝把复刻、陪跑或剧情角色算作新增。
        block = re.split(r"●|全新(?:限定)?[SA]级(?:角色|弧盘)", text[m.end():m.end() + 450])[0]
        if not re.search(rf"棋盘说明[：:]可通过「[^」]+」(?:限定)?棋盘获得{grade}级角色「{re.escape(name)}」", block):
            continue
        try:
            y = int(year) if year else posted.year + int(int(month) < posted.month)
            start = datetime(y, int(month), int(day), tzinfo=CN_TIME)
            if not 0 <= (start.date() - posted).days <= 45:
                continue
            if hour is None:
                end = re.search(
                    rf"维护时间[：:](?:{y}年)?0?{int(month)}月0?{int(day)}日"
                    r"\d{1,2}[:：]\d\d[-–—~至](\d{1,2})[:：](\d\d)", text,
                )
                if (delayed and start.date() == now.date()) or not end:
                    start += timedelta(days=1)
                else:
                    start = start.replace(hour=int(end[1]), minute=int(end[2]))
            else:
                start = start.replace(hour=int(hour), minute=int(minute))
        except ValueError:
            continue
        if start <= now:
            result.append({"name": name, "grade": grade, "notice": url, "start": start.isoformat()})
    return result


def _valid_release(item: dict, now: datetime) -> bool:
    if not isinstance(item, dict):
        return False
    try:
        return bool(
            re.fullmatch(_NAME, item["name"]) and item["grade"] in ("S", "A")
            and _NOTICE.fullmatch(item["notice"]) and datetime.fromisoformat(item["start"]) <= now
        )
    except (KeyError, ValueError, TypeError):
        return False


def fetch_cn_releases(
    get_text: Callable, *, proxy: str | None, timeout: float, cache: Path,
    persist: bool = False, now: datetime | None = None,
) -> list[dict]:
    """至多两页目录、两篇更新公告。阶段一只读，阶段二持久化已验证的开放记录。"""
    now = (now or datetime.now(CN_TIME)).astimezone(CN_TIME)
    stored = (load_cached_dict(cache) or {}).get("releases")
    known = {r["name"]: r for r in stored if _valid_release(r, now)} if isinstance(stored, list) else {}
    releases = dict(known)

    def read(url: str) -> str:
        try:
            return get_text(url, proxy=proxy, timeout=min(timeout, 6.0))
        except (OSError, HTTPException, ValueError):
            return ""

    index = read(NEWS + "index.html")
    notices = _notices(index)
    if "index1.html" in index:
        notices.update(_notices(read(NEWS + "index1.html")))
    delayed = any("延迟开服" in title and f"/{now:%Y%m%d}/" in url for url, title in notices.items())
    versions = [url for url, title in notices.items() if re.fullmatch(r"《异环》\d+\.\d+版本.*更新公告", title)]
    maintenance = [url for url, title in notices.items() if re.fullmatch(r"《异环》\d+月\d+日停服维护公告", title)]
    # 两篇预算内保留最近的版本公告，避免连续热修挤掉下半期棋盘。
    updates = sorted(versions + maintenance)[-2:]
    if versions and max(versions) not in updates:
        updates[0] = max(versions)
    for url in updates:
        for row in released_characters(read(url), url, now, delayed=delayed):
            releases[row["name"]] = row
    if persist and releases != known:
        try:
            save_cached_dict(cache, {"releases": list(releases.values())})
        except OSError as exc:
            print(f"[WARN] 异环国服公告缓存写入失败 ({exc})")
    return list(releases.values())


def merge_cn_releases(catalog: list[dict], releases: list[dict]) -> list[dict]:
    """保留已有目录 ID 和修订指纹。国服先行时没有 Prydwen 映射也能建档。"""
    merged = [dict(ch) for ch in catalog]
    by_name = {normalize_key(ch["name"]): ch for ch in merged if ch.get("name")}
    for r in releases:
        name, grade = r["name"], r["grade"]
        key = normalize_key(name)
        if not key:
            continue
        if key not in by_name:
            entry = {
                "entry_id": f"cn:{name}", "name": name, "rarity_grade": grade,
                "rarity": 5 if grade == "S" else 4, "update_at": r["start"],
            }
            merged.append(entry)
            by_name[key] = entry
        by_name[key]["cn_notice"] = r["notice"]
        by_name[key]["cn_released_at"] = r["start"]
    return merged
