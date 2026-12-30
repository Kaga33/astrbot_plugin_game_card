"""《异环》公开数据源采集、词典映射与标准化拼装。"""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

from ...aliases import normalize_key, safe_filename
from ...bwiki import is_bwiki_retryable_error, iter_bwiki_pages, wait_bwiki_slot
from ...dict_cache import (
    AssetLocalizer,
    first_asset_url,
    is_retryable_http_error,
    load_cached_dict,
    resolve_rsc_value,
    save_cached_dict,
    trim_transparent_image,
)
from ...paths import GameRuntimePaths
from ...storage import staging_file
from ...quality import detect_english_leak, evaluate_card_quality, has_cjk, valid_team_members
from . import cn_guide, everness
from .profile import BASE_URL as NTE_DB_URL, SKILL_SLOTS
from .station import STATION

BWIKI_API_URL = "https://wiki.biligame.com/yh/api.php"
BWIKI_REFERER = "https://wiki.biligame.com/yh/"

GAMEKEE_API_BASE = "https://www.gamekee.com"
GAMEKEE_REFERER = "https://www.gamekee.com/yh/"
GAMEKEE_HEADERS = {
    "Referer": GAMEKEE_REFERER,
    "game-alias": "yh",
    "game-id": "50442",
}

PRYDWEN_TIER_URL = "https://www.prydwen.gg/neverness-to-everness/tier-list"
PRYDWEN_CHARS_URL = "https://www.prydwen.gg/neverness-to-everness/characters"
PRYDWEN_ARCS_URL = "https://www.prydwen.gg/neverness-to-everness/arcs"
PRYDWEN_CHAR_URL = "https://www.prydwen.gg/neverness-to-everness/characters/{slug}"
PRYDWEN_CDN_BASE = "https://cdn.prydwen.gg/images/nte"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SCHEMA_VERSION = 2
I18N_TERMS_PATH = Path(__file__).resolve().parent / "i18n_terms.json"

_RARITY_GRADE_MAP = {"S": 5, "A": 4, "B": 3}
_ROMAN_TYPE_MAP = {"I": "Ⅰ型", "II": "Ⅱ型", "III": "Ⅲ型", "IV": "Ⅳ型"}
_BWIKI_IGNORED_CHAR_TITLES = {"角色图鉴", "创建角色图鉴"}


def _known_grade(*values: Any) -> str:
    for value in values:
        grade = str(value or "").strip().upper().removesuffix("级")
        if grade in _RARITY_GRADE_MAP:
            return grade
    return ""


_REACTION_CLEANUP_MAP = (
    ("Blossom", "创生"),
    ("Overprint", "覆纹"),
    ("Scorch", "浊燃"),
    ("Nova", "黯星"),
    ("Stain", "侵染"),
    ("Remora", "延滞"),
    ("Charge", "盈蓄"),
    ("Hexed", "失谐"),
)


def load_i18n_terms(path: Path = I18N_TERMS_PATH) -> dict[str, Any]:
    """加载《异环》静态中英术语与实体映射表。"""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clean_cjk_name(text: str) -> str:
    """移除中文字符之间的多余空格并裁剪空白。"""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", cleaned)


def norm_token(text: str) -> str:
    """将中英文名称归一化为仅含小写字母、数字与汉字的检索键。"""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", clean_cjk_name(text).lower())


def clean_html_text(raw_html: str) -> str:
    """去除 HTML 标签并合并多余空白。"""
    if not raw_html:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", str(raw_html), flags=re.I)
    text = re.sub(r"</(p|div|li|tr|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def clean_wikitext_markup(text: str) -> str:
    """清洗 BWIKI Wikitext 模板与链接标记，输出干净纯文本。"""
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    for _ in range(4):
        updated = re.sub(r"\{\{(?:颜色|color)\|[^|{}]+\|([^{}]+)\}\}", r"\1", s, flags=re.I)
        updated = re.sub(r"\{\{(?:异常|状态|图标|link)\|([^{}|]+)(?:\|[^{}]+)?\}\}", r"\1", updated, flags=re.I)
        updated = re.sub(r"\[\[[^|\[\]]+\|([^\[\]]+)\]\]", r"\1", updated)
        updated = re.sub(r"\[\[([^\[\]]+)\]\]", r"\1", updated)
        if updated == s:
            break
        s = updated
    s = re.sub(r"\{\{\{[^}]*\}\}\}", "", s)
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = s.replace("'''", "").replace("''", "")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _clean_reaction_terms_in_zh(text: str) -> str:
    """将 BWIKI 中文技能/卡带描述中偶发残留的英文环合词替换为中文。"""
    out = str(text or "")
    for en_word, zh_word in _REACTION_CLEANUP_MAP:
        out = re.sub(rf"(?<![A-Za-z]){re.escape(en_word)}(?![A-Za-z])", zh_word, out, flags=re.I)
    return re.sub(r"\s+", " ", out).strip()


def build_opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
    """构造支持可选代理的 urllib opener。"""
    if proxy and str(proxy).strip():
        p = str(proxy).strip()
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": p, "https": p}))
    return urllib.request.build_opener()


def http_get_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 20.0,
    body: bytes | None = None,
    max_bytes: int | None = None,
    cookie_jar=None,
) -> str:
    hdrs = {"User-Agent": DEFAULT_UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs)
    opener = build_opener(proxy)
    if cookie_jar is not None:
        opener.add_handler(urllib.request.HTTPCookieProcessor(cookie_jar))
    with opener.open(req, timeout=timeout) as resp:
        if max_bytes is None:
            return resp.read().decode("utf-8", errors="replace")
        payload = resp.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise ValueError("公开数据超过长度限制")
        return payload.decode("utf-8")


def bwiki_get_json(
    params: dict[str, Any],
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
    min_interval: float = 1.6,
) -> dict[str, Any]:
    """带全局线程安全节流与 HTTP 567/429 指数退避的 BWIKI 异环请求封装。"""
    query = urllib.parse.urlencode({**params, "format": "json"})
    url = f"{BWIKI_API_URL}?{query}"

    last_exc: Exception | None = None
    for attempt in range(4):
        wait_bwiki_slot(min_interval)
        try:
            raw = http_get_text(
                url,
                headers={"Referer": BWIKI_REFERER},
                proxy=proxy,
                timeout=timeout,
            )
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            last_exc = exc
            if is_bwiki_retryable_error(exc):
                time.sleep(3.0 * (2**attempt))
                continue
            raise

    if last_exc:
        raise last_exc
    return {}


# ==================== Layer A1: BWIKI 异环 ====================


def _is_valid_bwiki_char_page(title: str, ns: int = 0) -> bool:
    if ns != 0:
        return False
    t = clean_cjk_name(title)
    if not t or t in _BWIKI_IGNORED_CHAR_TITLES:
        return False
    if ":" in t or t.startswith(("创建", "测试", "模板", "预设")):
        return False
    return True


def parse_bwiki_char_revisions(payload: dict[str, Any]) -> dict[str, dict[str, str]]:
    """解析 Category:角色 generator+revisions JSON，过滤非角色模板/维护页。"""
    pages = ((payload.get("query") or {}).get("pages")) or {}
    out: dict[str, dict[str, str]] = {}
    for page in pages.values():
        if not isinstance(page, dict):
            continue
        title = clean_cjk_name(page.get("title") or "")
        ns = int(page.get("ns") or 0)
        if not _is_valid_bwiki_char_page(title, ns=ns):
            continue
        revs = page.get("revisions") or []
        rev0 = revs[0] if revs and isinstance(revs[0], dict) else {}
        revid = str(rev0.get("revid") or "")
        ts = str(rev0.get("timestamp") or "")
        upd = f"{revid}:{ts}" if (revid or ts) else ""
        out[title] = {
            "pageid": str(page.get("pageid") or ""),
            "revid": revid,
            "timestamp": ts,
            "update_at": upd,
        }
    return out


def fetch_bwiki_char_revisions(*, proxy: str | None = None, timeout: float = 20.0) -> dict[str, dict[str, str]]:
    pages = iter_bwiki_pages(
        bwiki_get_json,
        {
            "action": "query",
            "generator": "categorymembers",
            "gcmtitle": "Category:角色",
            "gcmlimit": "100",
            "prop": "revisions",
            "rvprop": "ids|timestamp",
        },
        proxy=proxy,
        timeout=timeout,
    )
    records = {}
    for page in pages:
        records.update(parse_bwiki_char_revisions(page))
    return records


def _extract_img_url_from_tag(tag_html: str) -> str:
    """从 HTML 片段的第一个 <img> 标签优先提取 2x srcset 或 src。"""
    m_img = re.search(r"<img\b[^>]*>", tag_html or "", re.S)
    img_tag = m_img.group(0) if m_img else (tag_html or "")
    m_srcset = re.search(r'srcset="([^"]+)"', img_tag)
    if m_srcset:
        parts = [p.strip().split()[0] for p in m_srcset.group(1).split(",") if p.strip()]
        if parts:
            return parts[-1]
    m_src = re.search(r'src="([^"]+)"', img_tag)
    return m_src.group(1) if m_src else ""


def _upgrade_bwiki_thumb_url(url: str, *, prefer_full: bool = False) -> tuple[str, str]:
    """将小尺寸 BWIKI 缩略图升级为原图直链，并返回 (首选URL, 回退URL)。"""
    raw = str(url or "").strip()
    if not raw:
        return "", ""
    if raw.startswith("//"):
        raw = f"https:{raw}"
    if "/images/yh/thumb/" in raw:
        m = re.match(r"^(https?://[^/]+/images/yh)/thumb/([0-9a-f]/[0-9a-f]{2}/[^/]+)/\d+px-[^/]+$", raw)
        if m:
            full_url = f"{m.group(1)}/{m.group(2)}"
            if prefer_full:
                return full_url, raw
            px_m = re.search(r"/(\d+)px-", raw)
            if px_m and int(px_m.group(1)) <= 70:
                return full_url, raw
    return raw, raw


def _clean_bwiki_file_prefix(text: str) -> str:
    cleaned = re.sub(r"^文件:[^\r\n]+?\.(?:png|jpg|jpeg|webp)\s*", "", str(text or "").strip(), flags=re.I)
    return clean_cjk_name(cleaned)


def parse_bwiki_char_index(html: str) -> list[dict[str, Any]]:
    """解析 BWIKI《角色图鉴》prop=text HTML，提取角色基础属性与头像。"""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in re.finditer(r'<tr\b[^>]*class="divsort"([^>]*)>(.*?)</tr>', html or "", re.S):
        attrs_str, inner = m.group(1), m.group(2)
        attrs = dict(re.findall(r'data-param(\d+)="([^"]*)"', attrs_str))
        tds = [re.sub(r"\s+", " ", clean_html_text(td)).strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", inner, re.S)]
        m_title = re.search(r'title="([^"]+)"', inner)
        raw_name = m_title.group(1) if m_title else (tds[1] if len(tds) > 1 else "")
        name = clean_cjk_name(raw_name)
        if not name or name in seen or not _is_valid_bwiki_char_page(name):
            continue
        seen.add(name)
        grade = _known_grade(attrs.get("1"))
        rar_num = _RARITY_GRADE_MAP.get(grade, 0)
        role = clean_cjk_name(attrs.get("2") or (tds[4] if len(tds) > 4 else ""))
        element = clean_cjk_name(attrs.get("3") or "")
        tags_raw = tds[5] if len(tds) > 5 else ""
        tags = [clean_cjk_name(t) for t in re.split(r"[,，、/]+", tags_raw) if clean_cjk_name(t)]
        img_url = _extract_img_url_from_tag(inner)
        items.append(
            {
                "name": name,
                "rarity_grade": grade,
                "rarity": rar_num,
                "role": role,
                "element": element,
                "tags": tags,
                "icon_url": img_url,
            }
        )
    return items


def fetch_bwiki_char_index(*, proxy: str | None = None, timeout: float = 20.0) -> list[dict[str, Any]]:
    data = bwiki_get_json(
        {"action": "parse", "page": "角色图鉴", "prop": "text"},
        proxy=proxy,
        timeout=timeout,
    )
    html = ((data.get("parse") or {}).get("text") or {}).get("*", "")
    return parse_bwiki_char_index(html)


def fetch_bwiki_catalog(*, proxy: str | None = None, timeout: float = 20.0) -> list[dict[str, Any]]:
    """阶段一目录合并：结合 Category:角色 修订指纹与《角色图鉴》基础面板。"""
    revs = fetch_bwiki_char_revisions(proxy=proxy, timeout=timeout)
    try:
        idx_list = fetch_bwiki_char_index(proxy=proxy, timeout=timeout)
    except Exception:
        idx_list = []

    by_name: dict[str, dict[str, Any]] = {it["name"]: dict(it) for it in idx_list}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    for name, rev in revs.items():
        base = dict(by_name.get(name) or {"name": name, "rarity": 0, "rarity_grade": ""})
        base["entry_id"] = rev.get("pageid") or name
        base["update_at"] = rev.get("update_at") or ""
        merged.append(base)
        seen.add(name)

    for it in idx_list:
        if it["name"] not in seen:
            entry = dict(it)
            entry.setdefault("entry_id", it["name"])
            entry.setdefault("update_at", "")
            merged.append(entry)

    return merged


def parse_bwiki_arcs_index(html: str) -> list[dict[str, Any]]:
    """解析 BWIKI《弧盘图鉴》prop=text HTML，提取弧盘中文名、稀有度、适配类型与描述。"""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in re.finditer(r'<tr\b[^>]*class="divsort"([^>]*)>(.*?)</tr>', html or "", re.S):
        attrs_str, inner = m.group(1), m.group(2)
        attrs = dict(re.findall(r'data-param(\d+)="([^"]*)"', attrs_str))
        tds = [re.sub(r"\s+", " ", clean_html_text(td)).strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", inner, re.S)]
        if len(tds) < 4:
            continue
        m_title = re.search(r'<a[^>]*title="([^"]+)"', inner)
        name = _clean_bwiki_file_prefix(m_title.group(1) if m_title else tds[0])
        if not name or name in seen:
            continue
        seen.add(name)
        grade = _known_grade(attrs.get("1"), tds[1])
        rar_num = _RARITY_GRADE_MAP.get(grade, 0)
        arc_class = clean_cjk_name(attrs.get("2") or "")
        effect_tag = clean_cjk_name(tds[2])
        desc = _clean_reaction_terms_in_zh(tds[3])
        img_url = _extract_img_url_from_tag(inner)
        items.append(
            {
                "name": name,
                "rarity_grade": grade,
                "rarity": rar_num,
                "arc_class": arc_class,
                "effect_tag": effect_tag,
                "desc": desc,
                "icon_url": img_url,
            }
        )
    return items


def fetch_bwiki_arcs_index(*, proxy: str | None = None, timeout: float = 20.0) -> list[dict[str, Any]]:
    data = bwiki_get_json(
        {"action": "parse", "page": "弧盘图鉴", "prop": "text"},
        proxy=proxy,
        timeout=timeout,
    )
    html = ((data.get("parse") or {}).get("text") or {}).get("*", "")
    return parse_bwiki_arcs_index(html)


def parse_bwiki_cartridge_index(html: str) -> list[dict[str, str]]:
    """解析 BWIKI《卡带图鉴》HTML，提取全部卡带条目名与属性归属。"""
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for tr in re.findall(r"<tr\b[^>]*>.*?</tr>", html or "", re.S):
        tds = [re.sub(r"\s+", " ", clean_html_text(td)).strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) < 4:
            continue
        m_title = re.search(r'<a[^>]*title="([^"]+)"', tr)
        name = _clean_bwiki_file_prefix(m_title.group(1) if m_title else tds[1])
        if not name or name in seen:
            continue
        seen.add(name)
        items.append(
            {
                "name": name,
                "element": clean_cjk_name(tds[3] if len(tds) > 3 else ""),
                "icon_url": _extract_img_url_from_tag(tr),
            }
        )
    return items


def _split_cartridge_2_4_effects(raw_desc: str) -> tuple[str, str]:
    """将卡带描述拆分为 (2件套效果, 4件套效果) 纯中文文本。"""
    cleaned = clean_wikitext_markup(raw_desc)
    cleaned = _clean_reaction_terms_in_zh(cleaned)
    if not cleaned:
        return "", ""
    m = re.search(
        r"2\s*件套?(?:效果)?\s*[:：]?\s*(.+?)\s*4\s*件套?(?:效果)?\s*[:：]?\s*(.+)$",
        cleaned,
        flags=re.S,
    )
    if m:
        two_pc = re.sub(r"\s+", " ", m.group(1)).strip(" ；;。") + "。"
        four_pc = re.sub(r"\s+", " ", m.group(2)).strip(" ；;。") + "。"
        return two_pc, four_pc
    return "", cleaned


def parse_bwiki_cartridge_pages(
    payload: dict[str, Any], *, into: dict[str, dict[str, str]] | None = None,
) -> dict[str, dict[str, str]]:
    """将卡带效果加入跨分页、跨查询批次的同一索引，确保页面标题始终优先于别名。"""
    pages = ((payload.get("query") or {}).get("pages")) or {}
    out = {} if into is None else into
    for page in pages.values():
        if not isinstance(page, dict):
            continue
        title = clean_cjk_name(page.get("title") or "")
        revs = page.get("revisions") or []
        wt = revs[0].get("*", "") if revs and isinstance(revs[0], dict) else ""
        if not title or not wt:
            continue
        m_name = re.search(r"^\|\s*卡带名\s*=\s*(.+)$", wt, flags=re.M)
        m_tag = re.search(r"^\|\s*TAG\s*=\s*(.+)$", wt, flags=re.M)
        m_desc = re.search(r"^\|\s*描述\s*=\s*(.+)$", wt, flags=re.M)
        name = clean_cjk_name(clean_wikitext_markup(m_name.group(1))) if m_name else title
        tag = clean_wikitext_markup(m_tag.group(1)).strip() if m_tag else ""
        two_pc, four_pc = _split_cartridge_2_4_effects(m_desc.group(1) if m_desc else "")
        detail = {"name": name or title, "tag": tag, "two_pc": two_pc, "four_pc": four_pc}
        # 索引按页面标题链接。模板中的别名不能抢占其他卡带的同名页面。
        out[title] = detail
        if name:
            out.setdefault(name, detail)
    return out


def fetch_bwiki_cartridges_index(*, proxy: str | None = None, timeout: float = 20.0) -> dict[str, dict[str, Any]]:
    data = bwiki_get_json(
        {"action": "parse", "page": "卡带图鉴", "prop": "text"},
        proxy=proxy,
        timeout=timeout,
    )
    html = ((data.get("parse") or {}).get("text") or {}).get("*", "")
    idx_rows = parse_bwiki_cartridge_index(html)
    titles = [r["name"] for r in idx_rows if r.get("name")]
    if not titles:
        return {}

    pages_data: dict[str, dict[str, str]] = {}
    for i in range(0, len(titles), 30):
        batch = titles[i : i + 30]
        pages = iter_bwiki_pages(
            bwiki_get_json,
            {
                "action": "query",
                "titles": "|".join(batch),
                "prop": "revisions",
                "rvprop": "content",
            },
            proxy=proxy,
            timeout=timeout,
        )
        for page in pages:
            parse_bwiki_cartridge_pages(page, into=pages_data)

    out: dict[str, dict[str, Any]] = {}
    for row in idx_rows:
        name = row["name"]
        detail = pages_data.get(name) or {}
        out[name] = {
            "name": name,
            "element": row.get("element", ""),
            "tag": detail.get("tag", ""),
            "two_pc": detail.get("two_pc", ""),
            "four_pc": detail.get("four_pc", ""),
            "icon_url": row.get("icon_url", ""),
        }
    return out


def fetch_bwiki_dictionaries(
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
    cache_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """拉取 BWIKI 异环弧盘与卡带词典，支持分项缓存回退与双缺失 Fail-Fast。"""
    cached = load_cached_dict(cache_path) if cache_path is not None else None
    cached_arcs = (cached or {}).get("arcs") if isinstance((cached or {}).get("arcs"), list) else []
    cached_carts = (cached or {}).get("cartridges") if isinstance((cached or {}).get("cartridges"), dict) else {}

    arcs: list[dict[str, Any]] = []
    carts: dict[str, dict[str, Any]] = {}
    fetched_any = False

    try:
        arcs = fetch_bwiki_arcs_index(proxy=proxy, timeout=timeout)
        if arcs:
            fetched_any = True
    except Exception as exc:
        print(f"[WARN] BWIKI NTE arcs index failed: {exc}")
    if not arcs:
        arcs = list(cached_arcs)

    try:
        carts = fetch_bwiki_cartridges_index(proxy=proxy, timeout=timeout)
        if carts:
            fetched_any = True
    except Exception as exc:
        print(f"[WARN] BWIKI NTE cartridges index failed: {exc}")
    if not carts:
        carts = dict(cached_carts)

    if cache_path is not None and fetched_any:
        try:
            save_cached_dict(cache_path, {"arcs": arcs, "cartridges": carts})
        except Exception as exc:
            print(f"[WARN] Save NTE BWIKI dictionary cache failed: {exc}")

    if not arcs or not carts:
        missing = [name for name, val in (("arcs", arcs), ("cartridges", carts)) if not val]
        raise RuntimeError(
            f"BWIKI 异环关键词典缺失（{', '.join(missing)}）且无可用本地缓存，中止同步以防产出英文残次卡片"
        )
    return arcs, carts


def _extract_char_template_fields(wikitext: str) -> dict[str, str]:
    """按行首 |key= 切分 {{角色图鉴|...}} 模板，保留跨行技能描述。"""
    fields: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []
    in_template = False

    for line in (wikitext or "").splitlines():
        stripped = line.strip()
        if not in_template:
            if stripped.startswith("{{角色图鉴"):
                in_template = True
            continue
        if stripped == "}}" and current_key is not None:
            fields[current_key] = "\n".join(buf).strip()
            break
        m_kv = re.match(r"^\|([^=|{}]+)=(.*)$", line)
        if m_kv:
            if current_key is not None:
                fields[current_key] = "\n".join(buf).strip()
            current_key = m_kv.group(1).strip()
            buf = [m_kv.group(2).rstrip()]
        elif current_key is not None:
            buf.append(line)

    if current_key is not None and current_key not in fields:
        fields[current_key] = "\n".join(buf).strip()
    return fields


def parse_bwiki_char_wikitext(wikitext: str) -> dict[str, Any]:
    """解析 BWIKI 异环角色页 {{角色图鉴}} Wikitext，提取档案、四维与技能名。"""
    kv = _extract_char_template_fields(wikitext)
    if not kv:
        return {}

    grade = _known_grade(clean_wikitext_markup(kv.get("稀有度", "")))
    rar_num = _RARITY_GRADE_MAP.get(grade, 0)
    name = clean_cjk_name(clean_wikitext_markup(kv.get("名称") or kv.get("姓名") or ""))

    story_raw = clean_wikitext_markup(kv.get("人物故事", ""))
    story_lines = [ln for ln in story_raw.splitlines() if ln]
    role_comment = story_lines[0] if story_lines else ""
    if len(role_comment) > 95:
        role_comment = role_comment[:93] + "…"

    trait_name = clean_wikitext_markup(kv.get("特性1", ""))
    trait_desc = clean_wikitext_markup(kv.get("特性1效果", "")).replace("\n", " ")
    trait_lines = [ln for ln in clean_wikitext_markup(kv.get("特性1效果", "")).splitlines() if ln]
    trait_summary = trait_lines[0] if trait_lines else trait_desc
    if len(trait_summary) > 95:
        trait_summary = trait_summary[:93] + "…"

    skills_by_slot = {
        "Basic Attack": clean_wikitext_markup(kv.get("普攻1", "")),
        "Redirect Skill": clean_wikitext_markup(kv.get("战技1", "")),
        "Ultimate": clean_wikitext_markup(kv.get("奥义1", "")),
    }

    combat_tags = [
        clean_cjk_name(t)
        for t in re.split(r"[,，、/]+", clean_wikitext_markup(kv.get("战斗类型", "")))
        if clean_cjk_name(t)
    ]

    return {
        "name": name,
        "rarity_grade": grade,
        "rarity": rar_num,
        "element": clean_cjk_name(clean_wikitext_markup(kv.get("属性", ""))),
        "role": clean_cjk_name(clean_wikitext_markup(kv.get("类型", ""))),
        "arc_compat": clean_cjk_name(clean_wikitext_markup(kv.get("弧盘适配", ""))),
        "combat_tags": combat_tags,
        "role_comment": role_comment,
        "skills_by_slot": skills_by_slot,
        "trait_name": trait_name,
        "trait_summary": trait_summary,
        "max_stats": {
            "hp": clean_wikitext_markup(kv.get("最高生命", "")),
            "atk": clean_wikitext_markup(kv.get("最高攻击", "")),
            "pdef": clean_wikitext_markup(kv.get("最高物理防御", "")),
            "mdef": clean_wikitext_markup(kv.get("最高法术防御", "")),
        },
    }


def parse_bwiki_char_images(html: str, char_name: str = "") -> dict[str, Any]:
    """从 BWIKI 异环角色页 prop=text HTML 中提取立绘与属性图标。"""
    alt_map: dict[str, str] = {}
    for m in re.finditer(r'<img[^>]*alt="([^"]*)"[^>]*>', html or "", re.S):
        tag = m.group(0)
        raw_alt = re.sub(r"\.(?:png|jpg|jpeg|webp)$", "", str(m.group(1) or "").strip(), flags=re.I).strip()
        src = _extract_img_url_from_tag(tag)
        if not raw_alt or not src:
            continue
        key = clean_cjk_name(raw_alt)
        if key and key not in alt_map:
            alt_map[key] = src

    portrait_url = ""
    for cand in (f"{char_name}立绘", f"{char_name}全身", "立绘"):
        if cand in alt_map:
            portrait_url = alt_map[cand]
            break

    return {
        "alt_map": alt_map,
        "portrait_url": portrait_url,
    }


def fetch_bwiki_char_detail(
    char_name: str,
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """单次请求获取 BWIKI 异环角色页 Wikitext 与渲染 HTML。"""
    page_title = char_name
    for _ in range(2):
        data = bwiki_get_json(
            {"action": "parse", "page": page_title, "prop": "wikitext|text"},
            proxy=proxy,
            timeout=timeout,
        )
        parse_obj = data.get("parse") or {}
        wt = (parse_obj.get("wikitext") or {}).get("*", "")
        html = (parse_obj.get("text") or {}).get("*", "")
        if not wt:
            return {}
        redir = re.match(r"#重定向\s*\[\[([^\]]+)\]\]", wt.strip())
        if redir:
            page_title = redir.group(1).strip()
            continue
        parsed = parse_bwiki_char_wikitext(wt)
        identities = {clean_cjk_name(s) for s in (parsed.get("name"), parse_obj.get("title")) if s}
        if not parsed or identities != {clean_cjk_name(char_name)}:
            return {}
        parsed["name"] = clean_cjk_name(char_name)
        parsed["images"] = parse_bwiki_char_images(html, char_name=parsed["name"])
        return parsed
    return {}


# ==================== Layer A2: GameKee 异环增强 ====================


def _gamekee_text_of(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        parts: list[str] = []
        if isinstance(node.get("text"), str):
            parts.append(node["text"])
        for k in ("children", "data"):
            if k in node:
                parts.append(_gamekee_text_of(node[k]))
        return "".join(parts)
    if isinstance(node, list):
        return "".join(_gamekee_text_of(x) for x in node)
    return ""


def parse_gamekee_entry_index(payload: dict[str, Any]) -> dict[str, dict[str, int]]:
    """解析 GameKee /v1/wiki/entry 树，映射自机角色与卡带 content_id。"""
    entries = ((payload.get("data") or {}).get("entry_list")) or []
    chars_by_name: dict[str, int] = {}
    cartridges_by_name: dict[str, int] = {}

    def _walk_chars(nodes: list[dict[str, Any]]) -> None:
        for n in nodes:
            if not isinstance(n, dict):
                continue
            name = clean_cjk_name(n.get("name") or "")
            cid = int(n.get("content_id") or 0)
            if cid > 0 and name:
                if name in ("零（女主）", "零（男主）", "零"):
                    chars_by_name.setdefault("异能者·零", cid)
                else:
                    chars_by_name[name] = cid
            if n.get("child"):
                _walk_chars(n["child"])

    def _walk_carts(nodes: list[dict[str, Any]]) -> None:
        for n in nodes:
            if not isinstance(n, dict):
                continue
            name = clean_cjk_name(str(n.get("name") or "").strip("「」"))
            cid = int(n.get("content_id") or 0)
            if cid > 0 and name:
                cartridges_by_name[name] = cid
            if n.get("child"):
                _walk_carts(n["child"])

    for top in entries:
        if not isinstance(top, dict):
            continue
        tname = clean_cjk_name(top.get("name") or "")
        kids = top.get("child") or []
        if tname == "角色图鉴":
            for sub in kids:
                if isinstance(sub, dict) and clean_cjk_name(sub.get("name") or "") == "自机角色":
                    _walk_chars(sub.get("child") or [])
        elif tname == "空幕图鉴":
            for sub in kids:
                if isinstance(sub, dict) and "卡带" in str(sub.get("name") or ""):
                    _walk_carts(sub.get("child") or [])

    return {"chars_by_name": chars_by_name, "cartridges_by_name": cartridges_by_name}


def fetch_gamekee_entry_index(
    *,
    proxy: str | None = None,
    timeout: float = 15.0,
    cache_path: Path | None = None,
) -> dict[str, dict[str, int]]:
    """拉取 GameKee 异环目录索引，失败时回退缓存（单源异常不中断）。"""
    cached = load_cached_dict(cache_path) if cache_path is not None else None
    try:
        raw = http_get_text(
            f"{GAMEKEE_API_BASE}/v1/wiki/entry",
            headers=GAMEKEE_HEADERS,
            proxy=proxy,
            timeout=timeout,
        )
        payload = json.loads(raw)
        if isinstance(payload, dict) and payload.get("code") == 0:
            parsed = parse_gamekee_entry_index(payload)
            if parsed.get("chars_by_name"):
                if cache_path is not None:
                    save_cached_dict(cache_path, parsed)
                return parsed
    except Exception as exc:
        print(f"[WARN] GameKee NTE entry index failed: {exc}")
    if isinstance(cached, dict) and cached.get("chars_by_name"):
        return cached
    return {"chars_by_name": {}, "cartridges_by_name": {}}


def parse_gamekee_char_detail(payload: dict[str, Any], *, expected_name: str = "") -> dict[str, Any]:
    """解析 GameKee 角色 content_json，提取中文技能名、1~6觉文本与共鸣效果。"""
    data = payload.get("data") or {}
    raw_cj = data.get("content_json") or "[]"
    title = clean_cjk_name(data.get("title") or "")
    if expected_name and expected_name != title:
        return {}
    # 新页可能复制了其他角色的完整招式、觉醒和共鸣，即使标题、头像都正确。
    try:
        cj = json.loads(raw_cj) if isinstance(raw_cj, str) else raw_cj
    except Exception:
        return {}
    if re.search(r"未完成|待补充|待完善|施工中", str(data.get("summary") or "") + str(cj)):
        return {}

    skills: dict[str, dict[str, str]] = {}
    awakenings: list[dict[str, Any]] = []
    resonances: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "skill-info":
                sdata = node.get("data") or {}
                title = clean_cjk_name(_gamekee_text_of(sdata.get("title")))
                slist = sdata.get("skillList") or []
                if title == "常规技能":
                    for item in slist:
                        if not isinstance(item, dict):
                            continue
                        raw_nm = re.sub(r"\s+", " ", _gamekee_text_of(item.get("name"))).strip()
                        clean_nm = re.sub(r"\s*(?:[AEQ]-「[^」]+」|QTE)$", "", raw_nm).strip()
                        slot_key = ""
                        if "普通攻击" in raw_nm or "A-" in raw_nm:
                            slot_key = "Basic Attack"
                        elif "变轨" in raw_nm or "E-" in raw_nm:
                            slot_key = "Redirect Skill"
                        elif "极轨" in raw_nm or "Q-" in raw_nm:
                            slot_key = "Ultimate"
                        elif "QTE" in raw_nm or "援护" in raw_nm:
                            slot_key = "Support Skill"
                        if slot_key and clean_nm:
                            skills[slot_key] = {"name": clean_nm}
                elif title == "觉醒效果":
                    for idx, item in enumerate(slist[:6], start=1):
                        if not isinstance(item, dict):
                            continue
                        aw_name = clean_cjk_name(_gamekee_text_of(item.get("name")))
                        aw_desc = re.sub(r"\s+", " ", _gamekee_text_of(item.get("desc"))).strip()
                        aw_desc = _clean_reaction_terms_in_zh(aw_desc).rstrip(":")
                        if len(aw_desc) > 78:
                            aw_desc = aw_desc[:76] + "…"
                        if aw_name and aw_desc:
                            awakenings.append(
                                {
                                    "node": f"{idx}觉",
                                    "node_num": idx,
                                    "title": aw_name,
                                    "summary": aw_desc,
                                }
                            )
                elif title == "共鸣效果":
                    for idx, item in enumerate(slist[:2]):
                        if not isinstance(item, dict):
                            continue
                        r_name = clean_cjk_name(_gamekee_text_of(item.get("name")))
                        r_desc = re.sub(r"\s+", " ", _gamekee_text_of(item.get("desc"))).strip()
                        prefix = "3觉共鸣" if idx == 0 else "6觉共鸣"
                        if r_desc:
                            if len(r_desc) > 70:
                                r_desc = r_desc[:68] + "…"
                            resonances.append(f"{prefix}({r_name})：{r_desc}" if r_name else f"{prefix}：{r_desc}")
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for x in node:
                _walk(x)

    _walk(cj)
    if not (skills or awakenings or resonances):
        return {}
    if title:
        text = str((skills, awakenings, resonances))
        names = (load_i18n_terms().get("character_overrides") or {}).values()
        if any(name != title and len(name) >= 2 and name in text for name in names):
            return {}
    return {"name": title, "skills": skills, "awakenings": awakenings, "resonances": resonances}


def fetch_gamekee_char_detail(
    content_id: int,
    *,
    expected_name: str = "",
    proxy: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    if not content_id:
        return {}
    raw = http_get_text(
        f"{GAMEKEE_API_BASE}/v1/content/detail/{content_id}",
        headers=GAMEKEE_HEADERS,
        proxy=proxy,
        timeout=timeout,
    )
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("code") != 0:
        return {}
    return parse_gamekee_char_detail(payload, expected_name=expected_name)


def parse_gamekee_cartridge_detail(payload: dict[str, Any]) -> dict[str, str]:
    """解析 GameKee 卡带页 content_json，提取 2件/4件 中文套装效果。"""
    data = payload.get("data") or {}
    raw_cj = data.get("content_json") or "[]"
    try:
        cj = json.loads(raw_cj) if isinstance(raw_cj, str) else raw_cj
    except Exception:
        return {}
    full_txt = _clean_reaction_terms_in_zh(_gamekee_text_of(cj))
    m = re.search(r"2\s*件[套效果]*\s*[:：]\s*(.+?)\s*4\s*件[套效果]*\s*[:：]\s*(.+)$", full_txt)
    if not m:
        return {}
    return {
        "two_pc": re.sub(r"\s+", " ", m.group(1)).strip(" ；;。") + "。",
        "four_pc": re.sub(r"\s+", " ", m.group(2)).strip(" ；;。") + "。",
    }


def fetch_gamekee_cartridge_detail(
    content_id: int,
    *,
    proxy: str | None = None,
    timeout: float = 15.0,
) -> dict[str, str]:
    if not content_id:
        return {}
    raw = http_get_text(
        f"{GAMEKEE_API_BASE}/v1/content/detail/{content_id}",
        headers=GAMEKEE_HEADERS,
        proxy=proxy,
        timeout=timeout,
    )
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("code") != 0:
        return {}
    return parse_gamekee_cartridge_detail(payload)


# ==================== Layer B: Prydwen NTE RSC ====================


def _extract_rsc_payload_text(html: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html or "", re.S)
    parts: list[str] = []
    for chunk in chunks:
        try:
            parts.append(json.loads(f'"{chunk}"'))
        except Exception:
            parts.append(chunk)
    return "".join(parts)


def _iter_rsc_json_roots(html: str) -> tuple[dict[str, str], list[Any]]:
    full_rsc = _extract_rsc_payload_text(html)
    rsc_lines: dict[str, str] = {}
    parsed_roots: list[Any] = []
    for line in full_rsc.split("\n"):
        if ":" not in line:
            continue
        lid, rest = line.split(":", 1)
        rsc_lines[lid.strip()] = rest
        if len(rest) > 120 and rest.startswith(("[", "{")):
            try:
                parsed_roots.append(json.loads(rest))
            except Exception:
                continue
    return rsc_lines, parsed_roots


def parse_prydwen_nte_catalog(html: str) -> list[dict[str, Any]]:
    """从 Prydwen NTE tier-list 或 characters 页解析全量角色列表及 is_upcoming 状态。"""
    rsc_lines, parsed_roots = _iter_rsc_json_roots(html)
    found: list[dict[str, Any]] = []

    def _walk(node: Any) -> bool:
        if isinstance(node, dict):
            chars = node.get("characters")
            if isinstance(chars, list) and len(chars) >= 1 and isinstance(chars[0], dict) and "slug" in chars[0]:
                for item in chars:
                    resolved = resolve_rsc_value(item, rsc_lines, expect_type=dict)
                    slug = str(resolved.get("slug") or "").strip()
                    if not slug or re.match(r"^\d{10,}-", slug):
                        continue
                    found.append(resolved)
                return True
            for v in node.values():
                if _walk(v):
                    return True
        elif isinstance(node, list):
            for v in node:
                if _walk(v):
                    return True
        return False

    for root in parsed_roots:
        if _walk(root):
            break

    if found:
        return found

    # 链接只能辅助匹配已由其他来源确认的名字，不能证明实装。
    raw = set(re.findall(r"/neverness-to-everness/characters/([a-z0-9-]+)", html or ""))
    return [
        {"slug": s}
        for s in sorted(s for s in raw if not re.match(r"^\d{10,}-", s))
    ]


def fetch_prydwen_nte_catalog(*, proxy: str | None = None, timeout: float = 20.0) -> list[dict[str, Any]]:
    for url in (PRYDWEN_TIER_URL, PRYDWEN_CHARS_URL):
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                html = http_get_text(
                    url,
                    headers={"Referer": "https://www.prydwen.gg/"},
                    proxy=proxy,
                    timeout=timeout,
                )
                items = parse_prydwen_nte_catalog(html)
                if items and any(type(it.get("is_upcoming")) is bool for it in items):
                    return items
                if url == PRYDWEN_CHARS_URL and items:
                    return items
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if is_retryable_http_error(exc) and attempt < 2:
                    time.sleep(1.5 * (2**attempt))
                    continue
                break
        if last_exc is not None and url == PRYDWEN_CHARS_URL:
            raise last_exc
    return []


def merge_prydwen_catalog_entries(
    bwiki_catalog: list[dict[str, Any]],
    prydwen_chars: Sequence[dict[str, Any] | str],
    terms: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """只允许 Prydwen 明确标为已实装的角色独立入目录。"""
    merged = [dict(op) for op in bwiki_catalog]
    seen_norm = {norm_token(op.get("name", "")) for op in merged if norm_token(op.get("name", ""))}
    override_by_norm: dict[str, str] = {}
    for k, zh in ((terms or {}).get("character_overrides") or {}).items():
        nk = norm_token(k)
        cjk = clean_cjk_name(zh) if has_cjk(zh) else str(zh).strip()
        if nk and cjk:
            override_by_norm[nk] = cjk

    for item in prydwen_chars:
        if not isinstance(item, dict) or item.get("is_upcoming") is not False:
            continue
        slug = str(item.get("slug") or "").strip()
        upd = str(item.get("updatedAt") or "")
        if not re.fullmatch(r"[a-z0-9-]+", slug):
            continue
        zh_name = override_by_norm.get(norm_token(slug), "")
        if not zh_name:
            continue
        zn = norm_token(zh_name)
        if zn in seen_norm:
            continue
        seen_norm.add(zn)
        merged.append(
            {
                "entry_id": f"prydwen:{slug}",
                "name": zh_name,
                "prydwen_slug": slug,
                "rarity": 0,
                "rarity_grade": "",
                "element": "",
                "role": "",
                "icon_url": f"{PRYDWEN_CDN_BASE}/characters/{slug}_small.webp",
                "update_at": upd,
            }
        )
    return merged


def parse_prydwen_nte_arcs(html: str) -> list[dict[str, Any]]:
    """从 Prydwen /arcs 页面 RSC 载荷提取全量弧盘数值与属性。"""
    rsc_lines, parsed_roots = _iter_rsc_json_roots(html)
    arcs: list[dict[str, Any]] = []

    def _walk(node: Any) -> bool:
        if isinstance(node, list) and len(node) >= 10 and isinstance(node[0], dict) and "atk" in node[0] and "class" in node[0]:
            for item in node:
                resolved = resolve_rsc_value(item, rsc_lines, expect_type=dict)
                if resolved.get("name"):
                    arcs.append(resolved)
            return True
        if isinstance(node, dict):
            for v in node.values():
                if _walk(v):
                    return True
        elif isinstance(node, list):
            for v in node:
                if _walk(v):
                    return True
        return False

    for root in parsed_roots:
        if _walk(root):
            break
    return arcs


def fetch_prydwen_nte_arcs(
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
    cache_path: Path | None = None,
) -> list[dict[str, Any]]:
    cached = load_cached_dict(cache_path) if cache_path is not None else None
    cached_list = (cached or {}).get("arcs") if isinstance((cached or {}).get("arcs"), list) else []
    for attempt in range(3):
        try:
            html = http_get_text(
                PRYDWEN_ARCS_URL,
                headers={"Referer": "https://www.prydwen.gg/"},
                proxy=proxy,
                timeout=timeout,
            )
            arcs = parse_prydwen_nte_arcs(html)
            if arcs:
                if cache_path is not None:
                    save_cached_dict(cache_path, {"arcs": arcs})
                return arcs
            if attempt < 2:
                time.sleep(1.5 * (2**attempt))
                continue
        except Exception as exc:
            if is_retryable_http_error(exc) and attempt < 2:
                time.sleep(1.5 * (2**attempt))
                continue
            print(f"[WARN] Prydwen NTE arcs index failed: {exc}")
            break
    return list(cached_list)


def _primary_stats(rows: list[dict]) -> dict:
    return next((row for row in rows if row.get("name") == "Default"), rows[0] if rows else {})


def _endgame_items(raw: str, stats: list[dict]) -> list[dict[str, str]]:
    """分套面板顺序不一定与词条表一致。只有同名、唯一的一组能和当前配装一起展示。"""
    parts = re.split(r"<h[1-6]\b[^>]*>(.*?)</h[1-6]>", raw, flags=re.I | re.S)
    build = ""
    if len(parts) > 1:
        build = _primary_stats(stats).get("name")
        matches = [part for title, part in zip(parts[1::2], parts[2::2])
                   if clean_html_text(title).rstrip(":：").strip() == build]
        if not build or len(matches) != 1:
            return []
        raw = matches[0]
    items = {}
    # 外层列表是面板阈值，嵌套列表只是该数值的计算明细，不能并入阈值。
    for li in re.findall(r"<li>(.*?)(?:<(?:ul|ol)>.*?</(?:ul|ol)>\s*)?</li>", raw, flags=re.I | re.S):
        text = clean_html_text(li).replace("\n", " ").strip()
        if ":" in text:
            label, value = text.split(":", 1)
            clean = re.sub(r"\s+(?:before|with|from|without|in)\b.*$", "", value, flags=re.I).strip()
            clean = re.sub(r"\s*\([^)]+\)", "", clean).strip()
            label, value = label.strip(), clean or value.strip()
            if items.setdefault(label, value) != value:
                return []
    return [{"label": label, "value": value, **({"build": build} if build else {})}
            for label, value in items.items()]


def parse_prydwen_nte_rsc(html: str) -> dict[str, Any]:
    """纯离线解析 Prydwen NTE 角色详情页 SSR/RSC 载荷。"""
    rsc_lines, parsed_roots = _iter_rsc_json_roots(html)
    if not parsed_roots:
        return {}

    global_data: dict[str, Any] = {}
    char_bundle: dict[str, Any] = {}

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if not global_data and "characters" in node and "arcs" in node and "sets" in node:
                global_data.update(node)
            if not char_bundle and "arcRecs" in node and "setRecs" in node:
                char_bundle.update(node)
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    for root in parsed_roots:
        _walk(root)

    if not char_bundle:
        return {}

    character_obj = resolve_rsc_value(char_bundle.get("character"), rsc_lines, expect_type=dict)
    if "console" in character_obj:
        character_obj = dict(character_obj)
        character_obj["console"] = resolve_rsc_value(character_obj.get("console"), rsc_lines, expect_type=dict)

    endgame_raw = str(resolve_rsc_value(character_obj.get("endgame_stats"), rsc_lines) or "")
    raw_stats = resolve_rsc_value(char_bundle.get("statsRecs"), rsc_lines)
    stats = [row for row in raw_stats if isinstance(row, dict)] if isinstance(raw_stats, list) else []
    stats = [r for r in stats if not r.get("character") or r["character"] == character_obj.get("slug")]

    return {
        "character": character_obj,
        "ratings": resolve_rsc_value(char_bundle.get("ratings"), rsc_lines, expect_type=list),
        "arcRecs": resolve_rsc_value(char_bundle.get("arcRecs"), rsc_lines, expect_type=list),
        "setRecs": resolve_rsc_value(char_bundle.get("setRecs"), rsc_lines, expect_type=list),
        "statsRecs": stats,
        "statsRecsEmpty": raw_stats == [],
        "skillPriority": resolve_rsc_value(char_bundle.get("skillPriority"), rsc_lines, expect_type=list),
        "skills": resolve_rsc_value(char_bundle.get("skills"), rsc_lines, expect_type=list),
        "teams": resolve_rsc_value(char_bundle.get("teams"), rsc_lines, expect_type=list),
        "synergies": resolve_rsc_value(char_bundle.get("synergies"), rsc_lines, expect_type=list),
        "dupeCalcs": resolve_rsc_value(char_bundle.get("dupeCalcs"), rsc_lines, expect_type=dict),
        "endgameItems": _endgame_items(endgame_raw, stats),
        "global_characters": resolve_rsc_value(global_data.get("characters"), rsc_lines, expect_type=list),
        "global_arcs": resolve_rsc_value(global_data.get("arcs"), rsc_lines, expect_type=list),
        "global_sets": resolve_rsc_value(global_data.get("sets"), rsc_lines, expect_type=list),
    }


def fetch_prydwen_nte_character(
    slug: str,
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    url = PRYDWEN_CHAR_URL.format(slug=slug)
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            html = http_get_text(
                url,
                headers={"Referer": "https://www.prydwen.gg/"},
                proxy=proxy,
                timeout=timeout,
            )
            parsed = parse_prydwen_nte_rsc(html)
            if parsed:
                return parsed
            raise RuntimeError(f"Prydwen NTE RSC payload empty for {slug}")
        except Exception as exc:
            last_exc = exc
            retryable = is_retryable_http_error(exc) or "RSC payload empty" in str(exc)
            if retryable and attempt < 3:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return {}


# ==================== Zero-Token Translation & Dictionaries ====================


def translate_stat_expr(expr: str, terms: dict[str, Any]) -> str:
    """确定性词条表达式翻译（最长键优先、忽略大小写替换），零 LLM Token。"""
    text = str(expr or "").strip()
    if not text:
        return ""
    stat_map: dict[str, str] = terms.get("stats") or {}
    text = re.sub(r"\s*>=\s*", " ≥ ", text)
    text = re.sub(r"\s*>>\s*", " >> ", text)
    text = re.sub(r"\s*>\s*", " > ", text)
    text = re.sub(r"\s*=\s*", " = ", text)
    text = re.sub(r"\(\s*Until\s+([^)]+)\)", r"(达\1)", text, flags=re.I)
    for en_p, zh_p in (
        ("or", "或"),
        ("if needed", "按需"),
        ("in statscreen", "面板"),
        ("in combat", "局内"),
    ):
        text = re.sub(r"(?<![A-Za-z])" + re.escape(en_p) + r"(?![A-Za-z])", zh_p, text, flags=re.I)
    for en_key in sorted(stat_map.keys(), key=len, reverse=True):
        zh_val = stat_map[en_key]
        pattern = re.compile(r"(?<![A-Za-z])" + re.escape(en_key) + r"(?![A-Za-z%])", re.I)
        text = pattern.sub(zh_val, text)
    return re.sub(r"\s+", " ", text).strip()


def translate_console_spec(console_obj: dict[str, Any] | None, terms: dict[str, Any]) -> dict[str, str]:
    """将 Prydwen 空幕驱动特化（console）确定性翻译为纯中文。"""
    if not isinstance(console_obj, dict) or not console_obj:
        return {}
    raw_name = clean_html_text(str(console_obj.get("name") or ""))
    raw_eff = clean_html_text(str(console_obj.get("effect") or "")).replace("\n", " ")

    m_type = re.search(r"Type\s+(I{1,3}|IV)", raw_name or raw_eff, flags=re.I)
    type_zh = _ROMAN_TYPE_MAP.get(m_type.group(1).upper(), "") if m_type else ""
    title_zh = f"{type_zh}驱动特化" if type_zh else "空幕驱动特化"

    eff_zh = ""
    if raw_eff:
        m_inc = re.search(
            r"Increases\s+(.+?)\s+(?:bonus\s+)?by\s+(\d+(?:\.\d+)?%?)\s+for\s+each\s+Type\s+(I{1,3}|IV)\s+Module\s+equipped",
            raw_eff,
            flags=re.I,
        )
        if m_inc:
            stat_zh = translate_stat_expr(m_inc.group(1), terms)
            val = m_inc.group(2)
            mod_zh = _ROMAN_TYPE_MAP.get(m_inc.group(3).upper(), type_zh or "指定")
            if not detect_english_leak(stat_zh):
                eff_zh = f"每装备 1 个{mod_zh}驱动，{stat_zh}提升 {val}。"
    return {"title": title_zh, "effect": eff_zh, "type_label": type_zh} if eff_zh else {}


def translate_team_name(raw_name: str, element_zh: str, terms: dict[str, Any], idx: int = 1) -> str:
    """将 Prydwen 配队标题确定性转为纯中文标签，严禁英文残留。"""
    raw = str(raw_name or "").strip()
    if raw and has_cjk(raw) and not detect_english_leak(raw):
        return raw
    reactions: dict[str, str] = terms.get("reactions") or {}
    elements: dict[str, str] = terms.get("elements") or {}
    merged_map = {"Hyper": "单核主力", **elements, **reactions}

    tokens_zh: list[str] = []
    # Match longest tokens in raw string
    remaining = raw
    for en_k in sorted(merged_map.keys(), key=len, reverse=True):
        if re.search(rf"(?<![A-Za-z]){re.escape(en_k)}(?![A-Za-z])", remaining, flags=re.I):
            zh_v = merged_map[en_k]
            if zh_v not in tokens_zh:
                tokens_zh.append(zh_v)
            remaining = re.sub(rf"(?<![A-Za-z]){re.escape(en_k)}(?![A-Za-z])", " ", remaining, flags=re.I)

    if tokens_zh:
        joined = "".join(t for t in tokens_zh if t != "队")
        if joined:
            return f"{joined}队" if not joined.endswith("队") else joined
    return f"{element_zh}环合队" if idx == 1 and element_zh else f"推荐配队 #{idx}"


def build_nte_dictionaries(
    bwiki_catalog: list[dict[str, Any]],
    bwiki_arcs: list[dict[str, Any]],
    bwiki_cartridges: dict[str, dict[str, Any]],
    prydwen_arcs: list[dict[str, Any]] | None = None,
    terms: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建《异环》中英实体词典。"""
    terms = terms or {}
    char_by_name = {c["name"]: c for c in bwiki_catalog if c.get("name")}
    arc_by_name: dict[str, dict[str, Any]] = {}
    for a in bwiki_arcs:
        if not isinstance(a, dict) or not a.get("name"):
            continue
        arc_by_name[a["name"]] = a
        # 兼容“极速之棉”/“极速之绵”用字差异
        if "棉" in a["name"]:
            arc_by_name.setdefault(a["name"].replace("棉", "绵"), a)

    prydwen_arc_by_name: dict[str, dict[str, Any]] = {}
    for pa in prydwen_arcs or []:
        if isinstance(pa, dict) and pa.get("name"):
            prydwen_arc_by_name[norm_token(pa["name"])] = pa

    char_en_to_zh: dict[str, str] = {}
    for k, zh in (terms.get("character_overrides") or {}).items():
        char_en_to_zh[norm_token(k)] = clean_cjk_name(zh) if has_cjk(zh) else str(zh).strip()

    arc_en_to_zh: dict[str, str] = {}
    for k, zh in (terms.get("arc_overrides") or {}).items():
        arc_en_to_zh[norm_token(k)] = clean_cjk_name(zh)

    set_en_to_zh: dict[str, str] = {}
    for k, zh in (terms.get("cartridge_sets") or {}).items():
        set_en_to_zh[norm_token(k)] = clean_cjk_name(zh)
    for cname, cdata in (bwiki_cartridges or {}).items():
        tag = str(cdata.get("tag") or "").strip()
        if tag and not tag.startswith("{{{"):
            set_en_to_zh.setdefault(norm_token(tag), clean_cjk_name(cname))

    return {
        "char_by_name": char_by_name,
        "arc_by_name": arc_by_name,
        "prydwen_arc_by_name": prydwen_arc_by_name,
        "cartridges_by_name": bwiki_cartridges or {},
        "char_en_to_zh": char_en_to_zh,
        "arc_en_to_zh": arc_en_to_zh,
        "set_en_to_zh": set_en_to_zh,
    }


def resolve_prydwen_slug(
    char_name: str,
    catalog_entry: dict[str, Any],
    prydwen_chars: Sequence[dict[str, Any] | str],
    terms: dict[str, Any],
) -> str:
    """根据角色中文名在 Prydwen 目录匹配对应 slug。"""
    slugs = [
        str(x.get("slug") if isinstance(x, dict) else x).strip()
        for x in prydwen_chars
        if (x.get("slug") if isinstance(x, dict) else x)
    ]
    if not slugs:
        return ""
    slug_set = set(slugs)
    direct = str((catalog_entry or {}).get("prydwen_slug") or "").strip()
    if direct and direct in slug_set:
        return direct
    target = clean_cjk_name(char_name)
    for k, zh in (terms.get("character_overrides") or {}).items():
        zh_c = clean_cjk_name(zh) if has_cjk(zh) else str(zh).strip()
        if zh_c == target:
            cand = k.lower().replace(" ", "-")
            if cand in slug_set:
                return cand
    norm_slugs = {norm_token(s): s for s in slugs}
    for k, zh in (terms.get("character_overrides") or {}).items():
        zh_c = clean_cjk_name(zh) if has_cjk(zh) else str(zh).strip()
        if zh_c == target and norm_token(k) in norm_slugs:
            return norm_slugs[norm_token(k)]
    return ""


def _resolve_char_info(
    slug_or_name: str,
    dicts: dict[str, Any],
    global_chars_by_slug: dict[str, dict[str, Any]],
    terms: dict[str, Any],
) -> dict[str, Any]:
    raw = str(slug_or_name or "").strip()
    g_char = global_chars_by_slug.get(raw) or {}
    en_name = str(g_char.get("name") or raw).strip()

    char_en_to_zh: dict[str, str] = dicts.get("char_en_to_zh") or {}
    zh_name = (
        char_en_to_zh.get(norm_token(raw))
        or char_en_to_zh.get(norm_token(en_name))
        or clean_cjk_name(raw)
    )
    b_char = (dicts.get("char_by_name") or {}).get(zh_name) or {}
    # 配队中的同名角色按原推荐条目的属性/定位取值，避免滞后的目录覆盖已实装资料。
    role_zh = (terms.get("roles") or {}).get(str(g_char.get("role") or ""), "") or b_char.get("role") or ""
    elem_zh = (terms.get("elements") or {}).get(str(g_char.get("element") or ""), "") or b_char.get("element") or ""
    role_txt = " · ".join(x for x in (elem_zh, role_zh) if x) or "协同异能者"
    slug_for_img = str(g_char.get("slug") or (raw if raw.isascii() else ""))
    avatar_url = (
        b_char.get("icon_url")
        or str(g_char.get("thumbnailUrl") or "")
        or (f"{PRYDWEN_CDN_BASE}/characters/{slug_for_img}_small.webp" if slug_for_img else "")
    )
    return {"name": zh_name, "role": role_txt, "avatar_url": avatar_url}


# ==================== Asset Localization Helpers ====================


def _asset_referer(url: str) -> str:
    if url.startswith(everness.ASSETS):
        return everness.SITE + "/"
    if url.startswith(STATION + "/"):
        return STATION + "/"
    if url.startswith(NTE_DB_URL + "/"):
        return NTE_DB_URL + "/"
    if "prydwen.gg" in url:
        return "https://www.prydwen.gg/"
    return BWIKI_REFERER


def _download_image_png(
    url: str,
    dest_path: Path,
    *,
    proxy: str | None = None,
    timeout: float = 12.0,
    force: bool = False,
    trim_alpha: bool = False,
) -> bool:
    if not url:
        return False
    if not force and dest_path.is_file() and dest_path.stat().st_size > 0:
        return True
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    opener = build_opener(proxy)
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA, "Referer": _asset_referer(url)})
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
            break
        except Exception as exc:
            if attempt == 2 or not is_retryable_http_error(exc):
                return False
            time.sleep(0.5 * 2**attempt)
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            if trim_alpha:
                im = trim_transparent_image(im)
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA")
            with staging_file(dest_path) as tmp_path:
                im.save(tmp_path, format="PNG")
        return True
    except Exception:
        return False


def _parse_pct_float(val: Any) -> float:
    m = re.search(r"(-?\d+(?:\.\d+)?)", str(val or ""))
    return float(m.group(1)) if m else 0.0


def _awakening_comparison(nodes: list[dict], calcs: dict) -> str:
    """同一排只显示一套测算，团队与个人增益不逐格取较大值。"""
    available = {node["node_num"]: node for node in nodes}
    summaries = []
    for suffix, label in (("", "团队"), ("_solo", "个人")):
        gains = {}
        for i in available:
            raw = str(calcs.get(f"dupe_a{i}{suffix}", "")).strip()
            if re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", raw):
                gains[i] = float(raw.rstrip("%"))
        ranked = sorted((i for i in gains if gains[i] > 0), key=gains.get, reverse=True)
        best = [i for i in ranked if len(ranked) <= 3 or gains[i] >= gains[ranked[2]]]
        if not best:
            continue
        if not summaries:
            for i, node in available.items():
                node["recommended"] = i in best
                node["gain_badge"] = (f"{gains[i]:+.1f}%" if gains[i] else "持平") if i in gains else ""
        kind = f"图中为{label}增益，优先 " if not summaries else f"{label}优先 "
        summaries.append(kind + "、".join(available[i]["node"] for i in best))
    return "　·　".join(summaries)


def _priority_groups(raw: str, translate: Callable[[str], str]) -> list[list[str]]:
    """保留同一优先级的选项，避免 A = B 在切词时变成 A > B。"""
    groups = []
    seen: set[str] = set()
    for group in re.split(r">=|>>|>|≥", raw):
        options = []
        for token in group.split("="):
            value = translate(token.strip(" \t*"))
            if value and value not in seen and not detect_english_leak(value):
                seen.add(value)
                options.append(value)
        if options:
            groups.append(options)
    return groups


# ==================== Assembly & KB Markdown ====================


def assemble_nte_character(
    catalog_char: dict[str, Any],
    bwiki_detail: dict[str, Any] | None,
    gamekee_detail: dict[str, Any] | None,
    prydwen_data: dict[str, Any] | None,
    dicts: dict[str, Any],
    terms: dict[str, Any],
    *,
    profile: dict[str, Any] | None = None,
    domestic_guide: dict[str, Any] | None = None,
    lookup_arc: Callable[[str, str], dict] | None = None,
    template_hash: str = "",
    catalog_update_at: str = "",
    game_paths: GameRuntimePaths | None = None,
    proxy: str | None = None,
    url_manifest: dict[str, str] | None = None,
    failed_urls: set[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """合并同一角色的简中资料、BWIKI、GameKee 及 Prydwen 推荐。"""
    bwiki_detail = bwiki_detail if isinstance(bwiki_detail, dict) else {}
    gamekee_detail = gamekee_detail if isinstance(gamekee_detail, dict) else {}
    prydwen_data = prydwen_data if isinstance(prydwen_data, dict) else {}

    fallbacks: list[tuple[dict, str, str, str, str]] = []
    localizer = AssetLocalizer(
        game_paths,
        url_manifest=url_manifest,
        failed_urls=failed_urls,
        download_fn=lambda u, d, force=False: _download_image_png(
            u,
            d,
            proxy=proxy,
            force=force,
            trim_alpha=(d.name == "portrait.png"),
        ),
    )

    def _bind_asset(
        target: dict[str, Any],
        field_key: str,
        raw_url: str,
        rel_path: str,
        *,
        fallback_url: str = "",
        prefer_full: bool = False,
        redownload_if_untracked: bool | None = None,
    ) -> None:
        raw_url, fallback_url = first_asset_url(raw_url), first_asset_url(fallback_url)
        if not raw_url:
            raw_url, fallback_url = fallback_url, ""
        if not raw_url or game_paths is None:
            target[field_key] = ""
            return
        primary, thumb_fb = _upgrade_bwiki_thumb_url(raw_url, prefer_full=prefer_full)
        fb = fallback_url or (thumb_fb if thumb_fb != primary else "")
        if fb and fb != primary:
            fallbacks.append((target, field_key, primary, fb, rel_path))
        # 旧版这五类素材曾由下载器内部回退。如今即使备用地址消失，旧指纹仍可能命中。
        verify_source = field_key in {"portrait_local", "avatar_local", "element_icon_local"} or (
            field_key == "icon_local" and rel_path.startswith(("assets/shared/arc_", "assets/shared/cart_"))
        )
        localizer.bind(
            target,
            field_key,
            primary,
            rel_path,
            redownload_if_untracked=redownload_if_untracked,
            verify_source=verify_source,
        )

    char_name = clean_cjk_name(catalog_char.get("name") or bwiki_detail.get("name") or "")
    profile = profile or {}
    if profile and profile.get("name") != char_name:
        raise ValueError("角色档案与目录不一致")
    if bwiki_detail.get("name") and clean_cjk_name(bwiki_detail["name"]) != char_name:
        bwiki_detail = {}
    if profile or (gamekee_detail.get("name") and gamekee_detail["name"] != char_name):
        gamekee_detail = {}
    sname = safe_filename(char_name)

    p_char = prydwen_data.get("character")
    if not isinstance(p_char, dict):
        p_char = {}
    p_name = (dicts.get("char_en_to_zh") or {}).get(norm_token(p_char.get("slug") or ""))
    if p_name and p_name != char_name:
        raise ValueError("Prydwen 角色与目录不一致")
    if p_char.get("is_upcoming") or domestic_guide:
        # 只保留同一角色的立绘和基础标识，不拼接两套独立测算的推荐和百分比。
        prydwen_data = {"character": p_char} if p_char else {}

    # 稀有度 (S=5 / A=4)
    rarity_grade = _known_grade(
        profile.get("rarity_grade"), bwiki_detail.get("rarity_grade"),
        catalog_char.get("rarity_grade"), p_char.get("rarity"),
    )
    rarity = int(_RARITY_GRADE_MAP.get(rarity_grade) or bwiki_detail.get("rarity") or catalog_char.get("rarity") or 0)

    # 属性与主题色键
    p_elem_en = str(p_char.get("element") or "").strip()
    element = profile.get("element") or bwiki_detail.get("element") or catalog_char.get("element") or ""
    if not element and p_elem_en:
        element = (terms.get("elements") or {}).get(p_elem_en, "")
    element_key = (terms.get("element_key_map") or {}).get(element, "")

    # 定位 & 弧盘适配
    p_role_en = str(p_char.get("role") or "").strip()
    tags = profile.get("tags") or []
    role = (tags[0] if tags else "") or bwiki_detail.get("role") or catalog_char.get("role") or ""
    if not role and p_role_en:
        role = (terms.get("roles") or {}).get(p_role_en, "")
    arc_compat = profile.get("arc_compat") or (domestic_guide or {}).get("arc_class") or bwiki_detail.get("arc_compat") or ""
    if not arc_compat and p_char.get("arcCompatibility"):
        arc_compat = (terms.get("arc_classes") or {}).get(str(p_char["arcCompatibility"]), "")

    version = str(profile.get("version") or (domestic_guide or {}).get("version") or p_char.get("release_patch") or "").strip()
    en_name = str(profile.get("en_name") or p_char.get("name") or "").upper()
    if not en_name:
        for k, zh in (terms.get("character_overrides") or {}).items():
            if zh == char_name and (k[:1].isupper() or " " in k):
                en_name = k.upper()
                break

    # 定位标签（最多 3 个纯中文短标签）
    role_tags: list[str] = []
    for t in tags + (bwiki_detail.get("combat_tags") or catalog_char.get("tags") or []):
        if t and t not in (role, element, f"{element}系") and has_cjk(t) and t not in role_tags:
            role_tags.append(t)
    for r_item in prydwen_data.get("ratings") or []:
        if not isinstance(r_item, dict):
            continue
        for tg in r_item.get("tags") or []:
            zh_tg = (terms.get("reactions") or {}).get(str(tg).strip(), "")
            if zh_tg and zh_tg not in role_tags:
                role_tags.append(zh_tg)
    role_tags = role_tags[:3]

    role_comment = profile.get("description") or bwiki_detail.get("role_comment") or ""

    # 图片资产（立绘优先 Prydwen fullImage 透明立绘，回退 BWIKI 立绘）
    imgs = bwiki_detail.get("images") or {}
    alt_map: dict[str, str] = imgs.get("alt_map") or {}
    p_slug = str(p_char.get("slug") or catalog_char.get("prydwen_slug") or "").strip()

    p_full_img = first_asset_url(p_char.get("fullImage"))
    if not p_full_img and p_slug:
        p_full_img = f"{PRYDWEN_CDN_BASE}/characters/{p_slug}_full.webp"
    bw_portrait = str(imgs.get("portrait_url") or "").strip()
    p_small_img = first_asset_url(p_char.get("thumbnailUrl")) or (
        f"{PRYDWEN_CDN_BASE}/characters/{p_slug}_small.webp" if p_slug else ""
    )

    portrait_url = p_full_img or profile.get("portrait") or bw_portrait
    portrait_fb = profile.get("portrait") or bw_portrait
    avatar_url = profile.get("avatar") or catalog_char.get("icon_url") or p_small_img or portrait_url

    char_assets: dict[str, Any] = {}
    _bind_asset(
        char_assets,
        "portrait_local",
        portrait_url,
        f"assets/chars/{sname}/portrait.png",
        fallback_url=portrait_fb,
    )
    _bind_asset(
        char_assets,
        "portrait_bg_local",
        profile.get("background") if profile.get("background") != portrait_url else "",
        f"assets/chars/{sname}/portrait_background.png",
        fallback_url=profile.get("background_fallback") or "",
    )
    _bind_asset(
        char_assets,
        "avatar_local",
        avatar_url,
        f"assets/chars/{sname}/avatar.png",
        fallback_url=p_small_img,
    )

    el_cdn = f"{PRYDWEN_CDN_BASE}/icons/element_{element_key}.webp" if element_key else ""
    el_bw = alt_map.get(f"{element}小图标", "") or alt_map.get(element, "")
    el_hash = hashlib.md5((element or element_key or "none").encode("utf-8")).hexdigest()[:8]
    _bind_asset(
        char_assets,
        "element_icon_local",
        profile.get("element_icon") or el_cdn or el_bw,
        f"assets/shared/elem_{el_hash}.png",
        fallback_url=el_cdn if profile.get("element_icon") else el_bw,
        prefer_full=True,
    )

    role_en_key = next((key.lower() for key, value in (terms.get("roles") or {}).items()
                        if value == role and key in ("Damage", "Buff", "Survival")), "")
    role_cdn = f"{PRYDWEN_CDN_BASE}/icons/role_{role_en_key}.webp" if role_en_key else ""
    role_hash = hashlib.md5((role or role_en_key or "none").encode("utf-8")).hexdigest()[:8]
    _bind_asset(
        char_assets,
        "role_icon_local",
        role_cdn,
        f"assets/shared/role_{role_hash}.png",
        prefer_full=True,
    )

    # 6 阶自选觉醒与共鸣效果
    dupe_calcs = prydwen_data.get("dupeCalcs")
    if not isinstance(dupe_calcs, dict):
        dupe_calcs = {}

    # 只展示已校验的节点。缺来源时不生成“觉醒节点 N”或猜测推荐位。
    awakenings: list[dict[str, Any]] = []
    for raw_aw in profile.get("awakenings") or gamekee_detail.get("awakenings") or []:
        idx = raw_aw["node_num"]
        aw = {**raw_aw, "gain_badge": "", "recommended": False}
        _bind_asset(aw, "icon_local", aw.pop("icon_url", ""), f"assets/chars/{sname}/awakening_{idx}.png")
        awakenings.append(aw)

    awakening_summary = _awakening_comparison(awakenings, dupe_calcs)
    resonances = []
    for effect in profile.get("resonances") or []:
        item = dict(effect)
        _bind_asset(item, "icon_local", item.pop("icon_url", ""), f"assets/chars/{sname}/resonance_{item['node_num']}.png")
        resonances.append(item)
    resonance_note = " ｜ ".join(
        [f"{r['node']} · {r['title']}　{r['summary']}" for r in resonances]
        or gamekee_detail.get("resonances") or []
    )

    # 弧盘推荐（武器）
    global_arcs_by_name: dict[str, dict[str, Any]] = {
        norm_token(a.get("name") or ""): a
        for a in (prydwen_data.get("global_arcs") or [])
        if isinstance(a, dict) and a.get("name")
    }
    for norm_k, pa in (dicts.get("prydwen_arc_by_name") or {}).items():
        global_arcs_by_name.setdefault(norm_k, pa)

    arc_items: list[dict[str, Any]] = []
    seen_arcs: set[str] = set()
    # 比例只在同定位下有可比性。默认配置缺失时沿用首个实际配置。
    raw_arc_recs = [r for r in (prydwen_data.get("arcRecs") or []) if isinstance(r, dict)]
    if raw_arc_recs:
        build = "Default" if any(r.get("type") == "Default" for r in raw_arc_recs) else raw_arc_recs[0].get("type")
        raw_arc_recs = [r for r in raw_arc_recs if r.get("type") == build]
    arc_icon = profile.get("arc_icon") or ""
    raw_arc_recs.sort(key=lambda r: -_parse_pct_float(r.get("percentage") or r.get("percentage_solo")))
    for ar in raw_arc_recs:
        en_arc = str(ar.get("arc") or "").strip()
        if not en_arc or norm_token(en_arc) in seen_arcs:
            continue
        seen_arcs.add(norm_token(en_arc))
        p_arc = global_arcs_by_name.get(norm_token(en_arc)) or {}
        # 同等级同类型也可能是不同弧盘，未知英文名不能靠稀有度猜译。
        zh_arc = (dicts.get("arc_en_to_zh") or {}).get(norm_token(en_arc), "")
        if not has_cjk(zh_arc) or detect_english_leak(zh_arc):
            continue
        bw_arc = (dicts.get("arc_by_name") or {}).get(zh_arc) or {}
        a_grade = _known_grade(p_arc.get("rarity"), bw_arc.get("rarity_grade"))
        a_rar = int(_RARITY_GRADE_MAP.get(a_grade) or bw_arc.get("rarity") or 0)
        pct = _parse_pct_float(ar.get("percentage") or ar.get("percentage_solo"))
        dupes_txt = str(ar.get("dupes") or "").strip()
        try:
            arc = lookup_arc(zh_arc, dupes_txt) if lookup_arc else {}
        except Exception as exc:
            print(f"  -> [WARN] NTE DB 弧盘 {zh_arc} 加载失败，沿用已核实词典信息 ({exc})")
            arc = {}
        a_class = (arc.get("arc_class") or (terms.get("arc_classes") or {}).get(str(p_arc.get("class") or ""), "")
                   or bw_arc.get("arc_class") or "")
        if a_class == arc_compat and not arc_icon:
            arc_icon = arc.get("class_icon") or ""

        if len(arc_items) == 0:
            tier_label = f"首推弧盘 · {a_grade}级" if a_grade else "首推弧盘"
        elif a_rar >= 5:
            tier_label = f"S级优选 · {pct:.1f}%" if pct else "S级优选"
        else:
            tier_label = (f"{a_grade}级替代" if a_grade else "替代弧盘") + (f" · {pct:.1f}%" if pct else "")

        stat_lbl = translate_stat_expr(str(p_arc.get("special") or ""), terms)
        stat_val = p_arc.get("stat_val")
        if detect_english_leak(stat_lbl):
            stat_lbl = ""
        percent = "%" in stat_lbl or stat_lbl in {"暴击率", "暴击伤害", "充能效率", "治疗加成", "护盾强化"}
        unit = "%" if percent and "%" not in str(stat_val) else ""
        stat_str = f"{stat_lbl.rstrip('%')} {stat_val}{unit}" if stat_lbl and stat_val else stat_lbl

        note_parts: list[str] = []
        if a_class:
            note_parts.append(f"{a_class}弧盘")
        if dupes_txt.isdigit():
            note_parts.append(f"混频{dupes_txt}")
        bw_desc = str(arc.get("desc") or (bw_arc.get("desc") if dupes_txt == "1" else "") or "").strip()
        if re.search(r"\b(?:just|only) (?:functions as )?a stat stick\b", str(ar.get("comment") or ""), re.I):
            note_parts.append("主要取其面板属性")
        if bw_desc and not detect_english_leak(bw_desc):
            note_parts.append(bw_desc)

        a_hash = hashlib.md5(zh_arc.encode("utf-8")).hexdigest()[:8]
        p_arc_id = p_arc.get("id")
        cdn_arc_url = f"{PRYDWEN_CDN_BASE}/weapons/{p_arc_id}.webp" if p_arc_id else ""
        bw_arc_url = str(bw_arc.get("icon_url") or "")

        arc_entry: dict[str, Any] = {
            "name": zh_arc,
            "rarity": a_rar,
            "rarity_grade": a_grade,
            "tier": tier_label,
            **({"comparison_pct": pct} if arc_items and pct > 0 else {}),
            "atk_max": str(p_arc.get("atk") or ""),
            "main_stat": stat_str,
            "arc_class": a_class,
            "note": " · ".join(note_parts),
            "icon_local": "",
        }
        _bind_asset(
            arc_entry,
            "icon_local",
            arc.get("icon_url") or cdn_arc_url or bw_arc_url,
            f"assets/shared/arc_{a_hash}.png",
            fallback_url=cdn_arc_url if arc.get("icon_url") else bw_arc_url,
        )
        arc_items.append(arc_entry)
        if len(arc_items) >= 4:
            break

    order_text = " > ".join(a["name"] for a in arc_items[:3])
    _bind_asset(char_assets, "arc_icon_local", arc_icon, f"assets/shared/arc_type_{safe_filename(arc_compat)}.png")

    # 技能加点顺序
    skill_name_map: dict[str, str] = terms.get("skills") or {}
    bw_skills = bwiki_detail.get("skills_by_slot") or {}
    gk_skills = gamekee_detail.get("skills") or {}
    slot_zh = {s: skill_name_map[s] for s in SKILL_SLOTS.values() if s in skill_name_map}
    aliases = {key.lower(): value for key, value in skill_name_map.items() if value in slot_zh.values()}
    sp_list = [s for s in (prydwen_data.get("skillPriority") or []) if isinstance(s, dict)]
    lines = clean_html_text(sp_list[0].get("priority") or "").splitlines() if sp_list else []
    groups = _priority_groups(lines[0] if lines else "", lambda t: aliases.get(t.lower(), ""))
    ranks = {label: n for n, group in enumerate(groups, start=1) for label in group}
    skill_prio_text = " > ".join(" = ".join(group) for group in groups)
    skill_priority = []
    for slot, label in slot_zh.items():
        sk = dict((profile.get("skills") or {}).get(slot) or {})
        title = sk.get("name") or bw_skills.get(slot) or (gk_skills.get(slot) or {}).get("name") or ""
        title = re.sub(rf"^{re.escape(label)}(?:\s*[：:·]\s*|$)", "", title).strip()
        if detect_english_leak(title):
            title = ""
        if not title and label not in ranks and not sk:
            continue
        sk.update({"slot": label, "name": title, "rank": ranks.get(label), "level_target": sk.get("level_target", "")})
        _bind_asset(sk, "icon_local", sk.pop("icon_url", ""), f"assets/chars/{sname}/skill_{slot.replace(' ', '_')}.png")
        skill_priority.append(sk)
    skill_priority.sort(key=lambda s: s["rank"] or 99)

    passives = []
    for idx, raw in enumerate(profile.get("passives") or [], start=1):
        passive = dict(raw)
        _bind_asset(passive, "icon_local", passive.pop("icon_url", ""), f"assets/chars/{sname}/passive_{idx}.png")
        passives.append(passive)
    if len(lines) > 1 and "Passive 2 > Passive 1" in lines[1]:
        passives.reverse()
    materials = dict(profile.get("materials") or {"ascension": [], "skill_upgrade": []})
    for section in ("ascension", "skill_upgrade"):
        materials[section] = [dict(m) for m in materials.get(section) or []]
        for idx, material in enumerate(materials[section]):
            _bind_asset(material, "icon_local", material.pop("icon_url", ""),
                        f"assets/chars/{sname}/{section}_{idx}.png")

    # 实战参考缺失时，明确标出基础面板，避免与毕业目标混用。
    grad_items: list[dict[str, Any]] = []
    for idx, eg in enumerate(prydwen_data.get("endgameItems") or []):
        if not isinstance(eg, dict):
            continue
        condition = ""
        if eg.get("build"):
            arc_name = (dicts.get("arc_en_to_zh") or {}).get(norm_token(eg["build"]))
            if not arc_name or not any(a["name"] == arc_name for a in arc_items):
                continue
            condition = f"弧盘 · {arc_name}"
        zh_lbl = translate_stat_expr(eg.get("label", ""), terms)
        val_txt = str(eg.get("value") or "").strip()
        if zh_lbl and val_txt and not detect_english_leak(zh_lbl) and not detect_english_leak(val_txt):
            grad_items.append({"label": zh_lbl, "value": val_txt, "sub": condition, "highlight": idx < 2})

    if not grad_items:
        for label, value in (profile.get("base_stats") or {}).items():
            grad_items.append({"label": label, "value": value, "sub": "80 级基础面板", "highlight": False})
    max_stats = bwiki_detail.get("max_stats") or {}
    if not grad_items and any(max_stats.values()):
        for lbl, key, hi in (
            ("满级生命", "hp", False),
            ("满级攻击", "atk", True),
            ("满级物防", "pdef", False),
            ("满级法防", "mdef", False),
        ):
            val = str(max_stats.get(key) or "").strip()
            if val:
                grad_items.append({"label": lbl, "value": val, "sub": "BWIKI 基础面板", "highlight": hi})

    # 空幕卡带套装与词条方向
    carts_by_name: dict[str, dict[str, Any]] = dicts.get("cartridges_by_name") or {}
    set_en_to_zh: dict[str, str] = dicts.get("set_en_to_zh") or {}
    global_sets_by_name = {
        norm_token(s.get("name") or ""): s
        for s in (prydwen_data.get("global_sets") or [])
        if isinstance(s, dict) and s.get("name")
    }
    fallback_effs: dict[str, dict[str, str]] = terms.get("cartridge_effects_fallback") or {}

    cart_sets: list[dict[str, Any]] = []
    seen_sets: set[str] = set()
    sorted_set_recs = sorted(
        [sr for sr in (prydwen_data.get("setRecs") or []) if isinstance(sr, dict)],
        key=lambda r: -_parse_pct_float(r.get("percentage") or r.get("percentage_solo")),
    )
    for sr in sorted_set_recs:
        en_set = str(sr.get("set") or "").strip()
        if not en_set or norm_token(en_set) in seen_sets:
            continue
        seen_sets.add(norm_token(en_set))
        zh_set = set_en_to_zh.get(norm_token(en_set), "")
        if not zh_set:
            continue
        bw_set = carts_by_name.get(zh_set) or {}
        # 兼容“缇娅的夜间酒馆”与 BWIKI“缇娜的夜间酒馆”
        if not bw_set and zh_set == "缇娅的夜间酒馆":
            bw_set = carts_by_name.get("缇娜的夜间酒馆") or {}
        fb_set = fallback_effs.get(zh_set) or fallback_effs.get(bw_set.get("name", "")) or {}

        two_pc = str(bw_set.get("two_pc") or fb_set.get("two_pc") or "").strip()
        four_pc = str(bw_set.get("four_pc") or fb_set.get("four_pc") or "").strip()
        pct = _parse_pct_float(sr.get("percentage") or sr.get("percentage_solo"))
        tag_txt = (
            f"4件套首选 · {pct:.0f}%"
            if len(cart_sets) == 0 and pct
            else ("4件套首选" if len(cart_sets) == 0 else (f"备选 · {pct:.1f}%" if pct else "备选套装"))
        )
        # 不同定位的对比基准可各为 100%，只在原文明确区分适用定位时标注。
        comment = str(sr.get("comment") or "")
        if re.search(r"perform better for [^.]*\bmain dps\b", comment, re.I):
            tag_txt = "主力输出 · 4件套"
        elif re.search(r"perform better for [^.]*\bsub dps\b", comment, re.I):
            tag_txt = ("浊燃" if "Scorch" in comment else "") + "副输出 · 4件套"
        g_set = global_sets_by_name.get(norm_token(en_set)) or {}
        p_set_id = g_set.get("id")
        cdn_set_url = f"{PRYDWEN_CDN_BASE}/sets/{p_set_id}.webp" if p_set_id else ""
        s_hash = hashlib.md5(zh_set.encode("utf-8")).hexdigest()[:8]

        set_entry: dict[str, Any] = {
            "name": zh_set,
            "tag": tag_txt,
            "two_pc": two_pc,
            "four_pc": four_pc,
            "icon_local": "",
        }
        _bind_asset(
            set_entry,
            "icon_local",
            cdn_set_url or str(bw_set.get("icon_url") or ""),
            f"assets/shared/cart_{s_hash}.png",
            fallback_url=str(bw_set.get("icon_url") or ""),
        )
        cart_sets.append(set_entry)
        if len(cart_sets) >= 2:
            break

    stats_recs = [x for x in (prydwen_data.get("statsRecs") or []) if isinstance(x, dict)]
    primary = _primary_stats(stats_recs)

    def _stats(field: str) -> list[str]:
        groups = _priority_groups(str(primary.get(field) or ""), lambda token: translate_stat_expr(token, terms))
        return [" = ".join(group) for group in groups]

    main_stats_list = _stats("console_main")
    sub_stats_list = _stats("subs_priority")

    console_spec = profile.get("console_spec") or translate_console_spec(
        p_char.get("console") if not p_char.get("is_upcoming") else None, terms,
    )

    # 4 人异能环合配队方案
    global_chars_by_slug = {
        str(c.get("slug") or ""): c
        for c in (prydwen_data.get("global_characters") or [])
        if isinstance(c, dict)
    }
    team_items: list[dict[str, Any]] = []
    seen_team_keys: set[tuple[str, ...]] = set()

    def _add_team(slot_strs: list[str], tag: str) -> None:
        resolved_members: list[dict[str, Any]] = []
        substitutes: list[tuple[str, list[str]]] = []
        for s_raw in slot_strs:
            cands = [x.strip() for x in str(s_raw or "").split(",") if x.strip()]
            if not cands:
                return
            if p_slug in cands:
                cands.remove(p_slug)
                cands.insert(0, p_slug)
            info = _resolve_char_info(cands[0], dicts, global_chars_by_slug, terms)
            if detect_english_leak(info["name"]):
                return
            resolved_members.append(info)
            if len(cands) > 1:
                alt_names = [
                    _resolve_char_info(alt, dicts, global_chars_by_slug, terms)["name"]
                    for alt in cands[1:]
                ]
                if info["name"] != char_name:
                    substitutes.append((info["name"], alt_names))

        if not valid_team_members(char_name, resolved_members):
            return
        resolved_members.sort(key=lambda m: 0 if m["name"] == char_name else 1)
        t_key = tuple(sorted(m["name"] for m in resolved_members))
        if t_key in seen_team_keys or (catalog_char.get("cn_notice") and len(t_key) != 4):
            return
        seen_team_keys.add(t_key)
        occupied = {normalize_key(m["name"]) for m in resolved_members}
        sub_hints = []
        for member_name, options in substitutes:
            choices = {}
            for name in options:
                key = normalize_key(name)
                if key and key not in occupied and not detect_english_leak(name):
                    choices.setdefault(key, name)
            if choices:
                sub_hints.append(f"{member_name}可换{'/'.join(choices.values())}")
        for member in resolved_members:
            path = f"assets/chars/{safe_filename(member['name'])}/avatar.png"
            _bind_asset(member, "avatar_local", member.pop("avatar_url"), path)

        team_items.append(
            {
                "name": " · ".join(m["name"] for m in resolved_members),
                "tag": tag,
                "members": resolved_members,
                "note": "；".join(sub_hints),
            }
        )

    for idx, t in enumerate(prydwen_data.get("teams") or [], start=1):
        if not isinstance(t, dict):
            continue
        slots = [str(t.get(f"slot_{i}") or "").strip() for i in range(1, 5) if t.get(f"slot_{i}")]
        tag = translate_team_name(str(t.get("name") or ""), element, terms, idx=idx)
        _add_team(slots, tag)
        if len(team_items) >= 4:
            break

    if not team_items and not catalog_char.get("cn_notice") and prydwen_data.get("synergies"):
        syn_slugs = [
            str(s.get("synergy") or "").strip()
            for s in prydwen_data["synergies"]
            if isinstance(s, dict) and s.get("synergy")
        ]
        if syn_slugs:
            _add_team([char_name, *syn_slugs[:3]], "协同角色")

    cn_sections = cn_guide.build_sections(
        domestic_guide, dicts, terms, nodes=awakenings, skills=skill_priority, avatar_url=avatar_url,
        lookup_arc=lookup_arc, bind=_bind_asset,
    ) if domestic_guide else {}

    # 主图失败后按目标路径单独回退，同一 URL 在另一槽位下载成功时仍保留原图。
    localizer.flush(save_manifest=(url_manifest is None))
    for target, field, primary, fallback, rel_path in fallbacks:
        if (rel_path, primary) in localizer.failed_jobs:
            localizer.bind(target, field, fallback, rel_path, redownload_if_untracked=True)
    localizer.flush(save_manifest=(url_manifest is None))

    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    card_json: dict[str, Any] = {
        "meta": {
            "game_id": "nte",
            "entry_id": str(catalog_char.get("entry_id") or char_name),
            "catalog_update_at": catalog_update_at or catalog_char.get("update_at") or "",
            "template_hash": template_hash,
            "schema_version": SCHEMA_VERSION,
            "fetched_at": fetched_at,
            "profile_name": profile.get("name") or gamekee_detail.get("name") or bwiki_detail.get("name") or "",
            "profile_sources": [label for label, used in (
                ("异环官网", catalog_char.get("cn_notice")),
                ("NTE DB", profile and (not profile.get("station") or profile.get("arc_icon"))),
                ("异环信息站", profile.get("station") or profile.get("station_supplement") or profile.get("rate_source")),
                ("Everness", profile.get("everness_id")),
                ("BWIKI", bwiki_detail or (carts_by_name and (cart_sets or domestic_guide))),
                ("GAMEKEE", gamekee_detail), ("PRYDWEN", prydwen_data),
            ) if used],
            **({"nte_rate_pending": True} if profile.get("rate_pending") else {}),
            **({"prydwen_stats_empty": True} if prydwen_data.get("statsRecsEmpty")
               and p_char.get("is_upcoming") is False
               and catalog_char.get("entry_id") == f"prydwen:{p_char.get('slug')}" else {}),
            **({"cn_notice": catalog_char["cn_notice"]} if catalog_char.get("cn_notice") else {}),
            **({"everness_id": profile["everness_id"]} if profile.get("everness_id") else {}),
        },
        "character": {
            "name": char_name,
            "en_name": en_name,
            "title": profile.get("title") or " · ".join(x for x in (f"{element}系异能" if element else "", role) if x),
            "version": version,
            "rarity": rarity,
            "rarity_grade": rarity_grade,
            "element": element,
            "element_key": element_key,
            "role": role,
            "arc_compat": arc_compat,
            "role_tags": role_tags,
            "role_comment": role_comment,
            "portrait_local": char_assets.get("portrait_local", ""),
            "portrait_bg_local": char_assets.get("portrait_bg_local", ""),
            "show_bg_splash": bool(char_assets.get("portrait_bg_local") and char_assets.get("portrait_local")),
            "avatar_local": char_assets.get("avatar_local", ""),
            "element_icon_local": char_assets.get("element_icon_local", ""),
            "role_icon_local": char_assets.get("role_icon_local", ""),
            "arc_icon_local": char_assets.get("arc_icon_local", ""),
            "awakenings": awakenings,
            "awakening_summary": awakening_summary,
            "resonances": resonances,
            "resonance_note": resonance_note,
        },
        "arcs": {
            "order_text": order_text,
            "note": f"弧盘适配类型为「{arc_compat}」，匹配类型后方可激活全部调弧特效。" if arc_compat else "",
            "items": arc_items,
        },
        "skills": {
            "priority_text": skill_prio_text,
            "priority": skill_priority,
            "passives": passives,
            "trait_name": bwiki_detail.get("trait_name") or "",
            "trait_summary": bwiki_detail.get("trait_summary") or "",
        },
        "graduation_stats": {
            "note": "展示实战毕业面板阈值或满级基础面板参考。",
            "items": grad_items,
        },
        "cartridges": {
            "sets": cart_sets,
            "main_stats": main_stats_list,
            "sub_stats": sub_stats_list,
            "console_spec": console_spec,
        },
        "teams": {
            "general_note": "",
            "items": team_items,
        },
        "materials": materials,
    }

    for section, fields in cn_sections.items():
        card_json[section].update(fields)
    if catalog_char.get("cn_notice"):
        card_json["meta"]["cn_guide_revision"] = cn_guide.revision(char_name)
    if domestic_guide and game_paths:
        # 角色自己的头像不能证明队友素材可用。整组缺失时继续补查，单个装饰图缺失不触发反复联网。
        groups = (skill_priority, awakenings, card_json["arcs"]["items"], card_json["cartridges"]["sets"])
        missing_team = any(
            not any(m.get("avatar_local") for m in team["members"] if m["name"] != char_name)
            for team in card_json["teams"]["items"]
        )
        if (not grad_items or not char_assets.get("portrait_local") or missing_team
                or any(not any(row.get("icon_local") for row in group) for group in groups)):
            card_json["meta"]["cn_assets_pending"] = True
    quality_issues = evaluate_card_quality("nte", card_json)
    card_json["meta"]["quality_issues"] = quality_issues
    card_json["meta"]["degraded"] = bool(quality_issues)

    kb_md = build_nte_kb_markdown(card_json)
    return card_json, kb_md


def build_nte_kb_markdown(card_json: dict[str, Any]) -> str:
    """生成可供知识库检索的《异环》角色攻略 Markdown。"""
    ch = card_json.get("character") or {}
    arcs = card_json.get("arcs") or {}
    sk = card_json.get("skills") or {}
    ct = card_json.get("cartridges") or {}
    tm = card_json.get("teams") or {}
    meta = card_json.get("meta") or {}
    guide = meta.get("cn_guide") or {}

    lines = [
        f"# {ch.get('name', '')}（异环角色一图流）",
        "",
        "国服角色档案 · 攻略资料待补全" if meta.get("guide_pending") else "",
        f"- **稀有度**：{ch['rarity_grade']}级" if ch.get("rarity_grade") else "",
        f"- **异能属性**：{ch.get('element', '')}",
        f"- **战斗定位 / 弧盘适配**：{ch.get('role', '')} / {ch.get('arc_compat', '')}",
        ch.get("role_comment", ""),
    ]
    if ch.get("awakenings") or ch.get("resonance_note"):
        lines.extend(["", "## 自选觉醒解析", ch.get("awakening_summary", "")])
    for aw in ch.get("awakenings") or []:
        rec = "【推荐】" if aw.get("recommended") else ""
        lines.append(f"- **{aw.get('node')} · {aw.get('title')}** {aw.get('gain_badge', '')}{rec}：{aw.get('summary', '')}")
    if ch.get("resonance_note"):
        lines.append(f"- **共鸣加成**：{ch.get('resonance_note')}")

    bench = guide.get("benchmark")
    if bench:
        lineup = "、".join(f"{n}（{r}，{a}）" for n, r, a in zip(bench["team"], bench["roles"], bench["arcs"]))
        collapse = "计入" if bench["include_collapse"] else "未计入"
        lines.extend([
            "", "### 觉醒测算条件",
            f"- 异环战力云 V{bench['version']}，每轮 {bench['cycle']} 秒，{collapse}倾陷估算。",
            f"- 全员 {bench['level']} 级，弧盘混频 {bench['arc_rank']}。{lineup}。",
            f"- {ch['name']}携带{bench['set']}，主词条选{bench['main_stat']}。",
            f"- 零觉队伍秒伤 {bench['baseline']:,.2f}。每次仅开启一个节点，未计入生存收益和额外共鸣。",
            "- 单项模拟队伍秒伤为 " + "、".join(
                f"{r['number']}觉 {r['dps']:,.2f}" for r in bench["nodes"]
            ) + "。",
        ])
    if arcs.get("items"):
        lines.extend(["", "## 弧盘推荐", f"- 推荐顺序：{arcs.get('order_text', '')}"])
        if arcs.get("note"):
            lines.append("- " + arcs["note"])
    for a in arcs.get("items") or []:
        attack = f"满级攻击 {a['atk_max']} · " if a.get("atk_max") else ""
        lines.append(f"- **{a.get('name')}**（{a.get('tier', '')}）{attack}{a.get('main_stat', '')} | {a.get('note', '')}")

    if sk.get("priority_text"):
        lines.extend(["", "## 技能加点", f"- 加点优先级：{sk['priority_text']}"])
    elif sk.get("priority") or sk.get("passives") or sk.get("trait_summary"):
        lines.extend(["", "## 异能技能说明"])
    if sk.get("advice"):
        lines.append("- " + sk["advice"])
    if sk.get("rotation"):
        lines.append("- **推荐手法** " + sk["rotation"])
    for skill in (sk.get("priority") or []) + (sk.get("passives") or []):
        label = " · ".join(x for x in (skill.get("slot", "被动"), skill.get("name"), skill.get("level_target")) if x)
        lines.append(f"- **{label}** {skill.get('summary', '')}".rstrip())
    if sk.get("trait_summary"):
        lines.append(f"- 核心特性 **{sk.get('trait_name', '')}**：{sk.get('trait_summary')}")

    stats = (card_json.get("graduation_stats") or {}).get("items") or []
    if stats:
        lines.extend(["", "## 面板参考"])
        lines.extend(f"- {s['label']} {s['value']} {s.get('sub', '')}".rstrip() for s in stats)
    sets = [cs for cs in ct.get("sets") or [] if isinstance(cs, dict) and cs.get("name")]
    if sets or ct.get("main_stats") or ct.get("sub_stats") or ct.get("note") or (ct.get("console_spec") or {}).get("effect"):
        lines.extend(["", "## 空幕卡带与词条"])
    for cs in sets:
        lines.append(f"- **{cs.get('name')}**（{cs.get('tag', '')}）：2件 {cs.get('two_pc', '')} / 4件 {cs.get('four_pc', '')}")
    if ct.get("main_stats"):
        lines.append("- 空幕主词条：" + " > ".join(ct["main_stats"]))
    if ct.get("sub_stats"):
        lines.append("- 空幕副词条：" + " > ".join(ct["sub_stats"]))
    if ct.get("note"):
        lines.append("- " + ct["note"])
    if ct.get("console_spec"):
        spec = ct["console_spec"]
        lines.append(f"- **{spec.get('title', '')}** {spec.get('effect', '')}")

    if tm.get("items"):
        lines.extend(["", "## 4 人异能环合配队"])
    for t in tm.get("items") or []:
        lines.append(f"- **{t.get('name')}**（{t.get('tag', '')}）{t.get('note', '')}")

    materials = card_json.get("materials") or {}
    for key, title in (("ascension", "角色突破材料"), ("skill_upgrade", "技能升级材料")):
        if materials.get(key):
            lines.extend(["", f"## {title}", materials.get(f"{key}_note", "")])
            lines.extend(f"- {material['name']} × {material['count']}" for material in materials[key])

    if guide.get("references"):
        lines.extend(["", "## 国服攻略出处", f"国服 {guide['version']}，复核于 {guide['checked']}。"])
        lines.extend(f"- [{ref['label']}]({ref['url']})" for ref in guide["references"])
        if meta.get("overrides_applied"):
            lines.append("已应用本地修订。以上来源仅对应修订前的资料。")
    return "\n".join(lines).strip() + "\n"
