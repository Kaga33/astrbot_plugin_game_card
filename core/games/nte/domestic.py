"""异环国服开放公告。只接受已开始的新增角色棋盘，不从预告或剧情反推实装。"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urljoin

from ...aliases import normalize_key
from ...dict_cache import load_cached_dict, save_cached_dict
from ...storage import durable_write_text, file_lock

CN_TIME = timezone(timedelta(hours=8))
NEWS = "https://yh.wanmei.com/news/gamebroad/"
_NOTICE = re.compile(r"https://yh\.wanmei\.com/news/gamebroad/(\d{8})/\d+\.html")
_MAX_OPEN_DAYS = 45
_NAME = r"[\u4e00-\u9fffA-Za-z0-9·]{1,20}"
_OPEN = re.compile(
    rf"全新(?:限定)?([SA])级角色「({_NAME})」开放时间[：:]"
    r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日(?:(\d{1,2})[:：](\d{2})|(?:版本更新|维护更新|更新维护)后)"
)

# 仅录入开放后复核过同名棋盘、等级和时间的国服首发。独立于攻略与预告，绝不据此请求网址。
_HISTORY = {
    "妮夏": {"grade": "S", "notice": NEWS + "20261216/265608.html", "start": "2026-12-17T11:00:00+08:00"},
}

_BoardKey = tuple[str, str, str]


def _key(row: dict) -> _BoardKey:
    return row["name"], row["grade"], row["notice"]


@dataclass(frozen=True)
class _Opening:
    start: datetime
    row: dict
    # 次日零点只是最早复查时间，不能据此消除已记录的延期。
    review_only: bool
    scheduled: datetime | None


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


def _board_openings(page: str, url: str, now: datetime, *, delayed: bool) -> list[_Opening]:
    """保留同一棋盘的明确改期。维护后开放以公告结束时间为下限，延迟开服当日不抢跑。"""
    source = _NOTICE.fullmatch(url)
    if not source:
        return []
    try:
        posted = datetime.strptime(source[1], "%Y%m%d").date()
    except ValueError:
        return []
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
            if not 0 <= (start.date() - posted).days <= _MAX_OPEN_DAYS:
                continue
            review_only = delayed and start.date() == now.date()
            scheduled = None
            if hour is None:
                end = re.search(
                    rf"维护时间[：:](?:{y}年)?0?{int(month)}月0?{int(day)}日"
                    r"\d{1,2}[:：]\d\d[-–—~至](\d{1,2})[:：](\d\d)", text,
                )
                if not end:
                    review_only = True
                else:
                    scheduled = start.replace(hour=int(end[1]), minute=int(end[2]))
            else:
                scheduled = start.replace(hour=int(hour), minute=int(minute))
            if review_only:
                start += timedelta(days=1)
            elif scheduled is not None:
                start = scheduled
        except ValueError:
            continue
        row = {"name": name, "grade": grade, "notice": url, "start": start.isoformat()}
        result.append(_Opening(start, row, review_only, scheduled))
    return result


def released_characters(page: str, url: str, now: datetime, *, delayed: bool = False) -> list[dict]:
    """对外只提供已按国服时间开放且棋盘身份一致的新增角色。"""
    now = now.astimezone(CN_TIME)
    return [item.row for item in _board_openings(page, url, now, delayed=delayed) if item.start <= now]


def _valid_release(item: dict, now: datetime) -> bool:
    if not isinstance(item, dict):
        return False
    try:
        source = _NOTICE.fullmatch(item["notice"])
        if not source or not re.fullmatch(_NAME, item["name"]) or item["grade"] not in ("S", "A"):
            return False
        posted = datetime.strptime(source[1], "%Y%m%d").date()
        start = datetime.fromisoformat(item["start"])
        return (start <= now and 0 <= (start.astimezone(CN_TIME).date() - posted).days <= _MAX_OPEN_DAYS + 1)
    except (KeyError, ValueError, TypeError, OverflowError):
        return False


def historical_release(name: str, now: datetime | None = None) -> dict | None:
    """只按国服全名读取核实过的历史记录，沿用开放时间和官网路径校验。"""
    if not isinstance(name, str) or name not in _HISTORY:
        return None
    row = {"name": name, **_HISTORY[name]}
    return row if _valid_release(row, now or datetime.now(CN_TIME)) else None


def _delay(row: dict, until: datetime, reason: str) -> dict:
    name, grade, notice = _key(row)
    return {"name": name, "grade": grade, "notice": notice, "until": until.isoformat(), "reason": reason}


def _valid_delay(row: dict, *, verified: bool = False) -> bool:
    """到期不代表已开放。复核凭据仅用于覆盖同一条旧历史，不作为新增来源。"""
    try:
        name, grade, url = _key(row)
        source = _NOTICE.fullmatch(url)
        if not re.fullmatch(_NAME, name) or grade not in ("S", "A") or not source:
            return False
        posted = datetime.strptime(source[1], "%Y%m%d").date()
        until = datetime.fromisoformat(row["until"])
        review = datetime.fromisoformat(row.get("review_after", row["until"]))
        if (until.tzinfo is None or until > review or row["reason"] not in ("opening", "maintenance", "recheck")
                or not 0 <= (until.astimezone(CN_TIME).date() - posted).days <= _MAX_OPEN_DAYS + 1
                or (review.astimezone(CN_TIME).date() - posted).days > _MAX_OPEN_DAYS + 1):
            return False
        if verified:
            checked = datetime.fromisoformat(row["checked_at"])
            start = datetime.fromisoformat(row["start"])
            return (checked >= max(review, start) and (row["reason"] != "opening" or start >= until)
                    and 0 <= (start.astimezone(CN_TIME).date() - posted).days <= _MAX_OPEN_DAYS)
        return True
    except (KeyError, ValueError, TypeError, OverflowError):
        return False


def _backup_corrupt(path: Path) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = path.with_name(f"{path.name}.corrupt-{stamp}")
    index = 0
    while target.exists():
        index += 1
        target = path.with_name(f"{path.name}.corrupt-{stamp}-{index}")
    shutil.copy2(path, target)


def _delay_state(path: Path, originals: dict[_BoardKey, dict] | None = None) -> tuple[dict, dict, bool]:
    if path.is_symlink():
        raise ValueError("拒绝通过链接读取异环改期状态")
    if not path.exists():
        return {}, {}, False
    stored = load_cached_dict(path) or {}
    delays, verified = {}, {}
    damaged = stored.get("version") != 1 or "delays" not in stored
    for field, dest in (("delays", delays), ("verified", verified)):
        items = stored.get(field, [])
        if not isinstance(items, list):
            damaged = True
            continue
        for row in items:
            if (not _valid_delay(row, verified=field == "verified")
                    or _key(row) in delays or _key(row) in verified):
                damaged = True
                continue
            dest[_key(row)] = row
    if damaged and originals is not None:
        # 损坏时不能默许可能被暂缓的旧公告。保留可读的延期，其余回退来源等原文复核。
        _backup_corrupt(path)
        verified.clear()
        for key, row in originals.items():
            delays.setdefault(key, _delay(row, datetime.fromisoformat(row["start"]), "recheck"))
    return delays, verified, damaged


def _write_state(path: Path, delays: dict, verified: dict) -> None:
    payload = {"version": 1, "delays": list(delays.values()), "verified": list(verified.values())}
    durable_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _legacy_delays(stored: object) -> dict:
    """兼容旧版嵌在开放缓存中的历史暂缓，包括时间已过但未获官网复核的记录。"""
    delays = {}
    if not isinstance(stored, dict):
        return delays
    for name, original in _HISTORY.items():
        item = stored.get(name)
        if not isinstance(item, dict) or item.get("notice") != original["notice"]:
            continue
        try:
            until = datetime.fromisoformat(item["until"])
            start = datetime.fromisoformat(original["start"])
            reason = "maintenance" if until == start.replace(hour=0, minute=0) + timedelta(days=1) else "opening"
            row = _delay({"name": name, **original}, until, reason)
            if start < until and _valid_delay(row):
                delays[_key(row)] = row
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    return delays


def _restore_legacy(cached: dict, delays: dict, verified: dict) -> None:
    for key, old in _legacy_delays(cached.get("history_delays")).items():
        until = datetime.fromisoformat(old["until"])
        if key in verified and datetime.fromisoformat(verified[key]["checked_at"]) >= until:
            continue
        if key not in delays or datetime.fromisoformat(delays[key]["until"]) < until:
            delays[key] = old
            verified.pop(key, None)


def _blocked(key: _BoardKey, delays: dict | set) -> bool:
    """同名须同等级且有独立公告。不能靠同一公告改等级或近似姓名绕过。"""
    matching = [other for other in delays if normalize_key(other[0]) == normalize_key(key[0])]
    return bool(matching and (any(key[2] == other[2] for other in matching)
                              or all(key[:2] != other[:2] for other in matching)))


def allows_card_delivery(name: str, cache: Path) -> bool:
    """查卡、待发恢复和逐会话发送前只读复核。错误时保留原件，交由下轮探测修复。"""
    path = cache.with_name("cn_release_delays.json")
    lock = path.with_suffix(".lock")
    if path.is_symlink() or cache.is_symlink() or lock.is_symlink():
        return False
    if not path.exists() and not cache.exists() and not lock.exists():
        return True
    try:
        with file_lock(lock):
            delays, verified, damaged = _delay_state(path)
            if damaged:
                return False
            cached = load_cached_dict(cache) or {}
            if cache.exists() and not path.exists() and not isinstance(cached.get("releases"), list):
                return all(normalize_key(name) != normalize_key(target) for target in _HISTORY)
            _restore_legacy(cached, delays, verified)
            now = datetime.now(CN_TIME)
            # 时钟回拨时，同一角色不能因未来的复核凭据而提前发送。
            pending = set(delays)
            pending.update(key for key, row in verified.items() if datetime.fromisoformat(row["checked_at"]) > now)
            target = {key for key in pending if normalize_key(key[0]) == normalize_key(name)}
            if not target:
                return True
            # 同名、同等级的其他国服公告已独立核实，不受被更正的公告影响。
            known = cached.get("releases")
            rows = list(known) if isinstance(known, list) else []
            rows.append(historical_release(name, now))
            return any(_valid_release(row, now) and normalize_key(row["name"]) == normalize_key(name)
                       and not _blocked(_key(row), target) for row in rows)
    except (OSError, ValueError):
        return False


def _read_updates(
    get_text: Callable, proxy: str | None, timeout: float, now: datetime,
) -> tuple[list[str], list[_Opening], bool]:
    """保持两页目录、两篇公告的上限。缓存中的网址不能作为请求地址。"""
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
    openings = [item for url in updates for item in _board_openings(read(url), url, now, delayed=delayed)]
    return updates, openings, delayed


def _reconcile(
    now: datetime, openings: list[_Opening], delayed: bool, originals: dict[_BoardKey, dict],
    delays: dict, verified: dict, listed: set[str],
) -> tuple[dict, set[str]]:
    """先合并延期，再检查实装。并发返回的旧正文不得消除更新的延期。"""
    def hold(row: dict, until: datetime, reason: str) -> None:
        key = _key(row)
        prior = delays.get(key)
        proof = verified.get(key)
        if proof and datetime.fromisoformat(proof["checked_at"]) >= until:
            return
        # 明确的开放时刻与最早复查时间分别合并，兼容同轮改期和全服延迟、并发旧响应。
        review = until
        if prior:
            earliest = datetime.fromisoformat(prior["until"])
            review = max(review, datetime.fromisoformat(prior.get("review_after", prior["until"])))
            if prior["reason"] == "opening" and (reason != "opening" or earliest >= until):
                reason, until = "opening", earliest
            elif reason != "opening" and earliest >= until:
                return
        delays[key] = _delay(row, until, reason)
        if review > until:
            delays[key]["review_after"] = review.isoformat()
        verified.pop(key, None)

    if delayed:
        # 即使原文已移出窗口，只要同日有延迟开服公告也不能沿用同日旧缓存。
        tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        for key, row in originals.items():
            if datetime.fromisoformat(verified.get(key, row)["start"]).astimezone(CN_TIME).date() == now.date():
                hold(row, tomorrow, "maintenance")
        for row in list(delays.values()):
            if row["reason"] == "opening" and datetime.fromisoformat(row["until"]).date() == now.date():
                hold(row, tomorrow, "maintenance")

    waiting = set()
    for item in openings:
        if item.start <= now:
            continue
        key = _key(item.row)
        waiting.add(key[0])
        original = originals.get(key)
        # 全新棋盘的未来时间并非改期，也不能生成开放记录。已有目录项不能绕过国服门控。
        in_catalog = key[0] in listed and (original is not None or not _blocked(key, originals))
        if (key in delays or (in_catalog and not _blocked(key, delays))
                or (original and item.start > datetime.fromisoformat(original["start"]))):
            if item.review_only and item.scheduled is not None:
                hold(item.row, item.scheduled, "opening")
            hold(item.row, item.start, "maintenance" if item.review_only else "opening")

    live = {}
    for item in openings:
        if item.start > now:
            continue
        key = _key(item.row)
        if key in originals and item.start < datetime.fromisoformat(originals[key]["start"]):
            # 较早返回的旧正文不能把已核实的同一棋盘时间改回去。
            continue
        delay = delays.get(key)
        if delay:
            until = datetime.fromisoformat(delay["until"])
            review = datetime.fromisoformat(delay.get("review_after", delay["until"]))
            if item.review_only or now < review or (delay["reason"] == "opening" and item.start < until):
                continue
            del delays[key]
            verified[key] = {**delay, "start": item.row["start"], "checked_at": now.isoformat()}
        elif _blocked(key, delays):
            continue
        proof = verified.get(key)
        if proof and item.start < datetime.fromisoformat(proof["start"]):
            continue
        live[key[0]] = item.row
    waiting.update(key[0] for key in delays)
    waiting.update(key[0] for key, row in verified.items() if datetime.fromisoformat(row["checked_at"]) > now)
    return live, waiting


def fetch_cn_releases(
    get_text: Callable, *, proxy: str | None, timeout: float, cache: Path,
    persist: bool = False, now: datetime | None = None,
    listed: set[str] | None = None, withheld: set[str] | None = None,
) -> list[dict]:
    """两阶段都持久记录确证延期。阶段一不改已开放记录，不用延期凭据凭空生成角色。"""
    now = (now or datetime.now(CN_TIME)).astimezone(CN_TIME)
    updates, openings, delayed = _read_updates(get_text, proxy, timeout, now)
    path = cache.with_name("cn_release_delays.json")
    # 只锁本实例的本地读改写。在网络请求结束后重读，避免并发巡检或同步覆盖彼此的结果。
    with file_lock(path.with_suffix(".lock")):
        if cache.is_symlink():
            raise ValueError("拒绝通过链接读写异环公告缓存")
        cached = load_cached_dict(cache) or {}
        stored = cached.get("releases")
        known = {r["name"]: r for r in stored if _valid_release(r, now)} if isinstance(stored, list) else {}
        history = [dict(name=name, **row) for name, row in _HISTORY.items()]
        originals = {_key(row): row for row in [*history, *known.values()]}
        delays, verified, damaged = _delay_state(path, originals)
        prior = (dict(delays), dict(verified))
        if cache.exists() and not path.exists() and not isinstance(stored, list):
            # 首次升级遇到不可读的旧缓存，未知是否带有 history_delays，先复核随包历史。
            for key, row in originals.items():
                delays[key] = _delay(row, datetime.fromisoformat(row["start"]), "recheck")
        _restore_legacy(cached, delays, verified)

        live, waiting = _reconcile(now, openings, delayed, originals, delays, verified, listed or set())
        if damaged or prior != (delays, verified):
            _write_state(path, delays, verified)

        def fallback(row: dict) -> dict | None:
            key = _key(row)
            if _blocked(key, delays):
                return None
            proof = verified.get(key)
            if proof:
                if datetime.fromisoformat(proof["checked_at"]) > now:
                    return None
                if datetime.fromisoformat(row["start"]) < datetime.fromisoformat(proof["start"]):
                    return {**row, "start": proof["start"]}
            return row

        releases = {name: row for name, old in known.items() if (row := fallback(old))}
        releases.update(live)
        if persist and (releases != known or "history_delays" in cached or verified):
            try:
                if releases != known or "history_delays" in cached:
                    if cache.exists() and (not isinstance(stored, list) or len(stored) != len(known)):
                        _backup_corrupt(cache)
                    save_cached_dict(cache, {"releases": list(releases.values())}, durable=True)
                # 阶段二已保存同一棋盘的实装证据，旧版暂缓也已迁出，清理临时复核凭据。
                cleared = {_key(row) for row in releases.values()}.intersection(verified)
                if cleared:
                    for key in cleared:
                        del verified[key]
                    _write_state(path, delays, verified)
            except OSError as exc:
                print(f"[WARN] 异环国服公告缓存写入失败 ({exc})")

        # 随包历史不写入已开放缓存。另一份已核实的独立公告仍可提供同名角色。
        for name in _HISTORY:
            if name in releases:
                continue
            original = historical_release(name, now)
            row = fallback(original) if original else None
            if not row:
                continue
            if (row["notice"] in updates and _key(row) not in verified
                    and datetime.fromisoformat(row["start"]).date() == now.date()):
                continue
            releases[name] = {**row, "historical": True}
        if withheld is not None:
            withheld.update(waiting.difference(releases))
        return list(releases.values())


def merge_cn_releases(catalog: list[dict], releases: list[dict]) -> list[dict]:
    """保留已有目录 ID 和修订指纹。国服先行时没有 Prydwen 映射也能建档。"""
    merged = [dict(ch) for ch in catalog]
    by_name: dict[str, list[dict]] = {}
    for ch in merged:
        if ch.get("name"):
            by_name.setdefault(normalize_key(ch["name"]), []).append(ch)
    for r in releases:
        name, grade = r["name"], r["grade"]
        key = normalize_key(name)
        matches = by_name.get(key, [])
        if not key or grade not in ("S", "A") or len(matches) > 1:
            continue
        rarity = 5 if grade == "S" else 4
        if not matches:
            entry = {"entry_id": f"cn:{name}", "name": name, "update_at": r["start"]}
            merged.append(entry)
            by_name[key] = [entry]
        else:
            entry = matches[0]
            if (entry["name"] != name or (entry.get("rarity_grade") and entry["rarity_grade"] != grade)
                    or (entry.get("rarity") and entry["rarity"] != rarity)):
                continue
        # 各来源使用同样的身份约束。目录缺等级时也须把公告等级传给攻略核验。
        entry["rarity_grade"] = grade
        entry["rarity"] = rarity
        entry["cn_notice"] = r["notice"]
        entry["cn_released_at"] = r["start"]
        if r.get("historical"):
            entry["cn_historical"] = True
    return merged
