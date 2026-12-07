"""《异环》（Neverness to Everness / NTE）三层零 Token 混合数据源采集、词典映射与标准化拼装（零 AstrBot 依赖）。"""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

from ...bwiki import is_bwiki_retryable_error, wait_bwiki_slot
from ...dict_cache import (
    AssetLocalizer,
    is_retryable_http_error,
    load_cached_dict,
    resolve_rsc_value,
    save_cached_dict,
    seed_url_manifest_entry,
    should_redownload_asset,
    trim_portrait_file_if_needed,
    trim_transparent_image,
    update_url_manifest_entry,
    load_url_manifest,
)
from ...paths import GameRuntimePaths
from ...quality import detect_english_leak, evaluate_card_quality, has_cjk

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

SCHEMA_VERSION = 1
I18N_TERMS_PATH = Path(__file__).resolve().parent / "i18n_terms.json"

_SKILL_LEVEL_TARGETS = ("Lv.10", "Lv.9", "Lv.8", "Lv.7")
_RARITY_GRADE_MAP = {"S": 5, "A": 4, "B": 3}
_ROMAN_TYPE_MAP = {"I": "Ⅰ型", "II": "Ⅱ型", "III": "Ⅲ型", "IV": "Ⅳ型"}
_BWIKI_IGNORED_CHAR_TITLES = {"角色图鉴", "创建角色图鉴"}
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
) -> str:
    hdrs = {"User-Agent": DEFAULT_UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    opener = build_opener(proxy)
    with opener.open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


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
    payload = bwiki_get_json(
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
    return parse_bwiki_char_revisions(payload)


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
        grade = (attrs.get("1") or "S").strip().upper()
        rar_num = _RARITY_GRADE_MAP.get(grade, 5)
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
        base = dict(by_name.get(name) or {"name": name, "rarity": 5, "rarity_grade": "S"})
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
        grade = (attrs.get("1") or tds[1] or "S").strip().upper()
        rar_num = _RARITY_GRADE_MAP.get(grade, 5)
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


def parse_bwiki_cartridge_pages(payload: dict[str, Any]) -> dict[str, dict[str, str]]:
    """解析单次 titles=... 批量查询返回的卡带页 wikitext，提取 TAG 与 2/4 件套效果。"""
    pages = ((payload.get("query") or {}).get("pages")) or {}
    out: dict[str, dict[str, str]] = {}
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
        out[name or title] = {
            "name": name or title,
            "tag": tag,
            "two_pc": two_pc,
            "four_pc": four_pc,
        }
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
        batch_payload = bwiki_get_json(
            {
                "action": "query",
                "titles": "|".join(batch),
                "prop": "revisions",
                "rvprop": "content",
            },
            proxy=proxy,
            timeout=timeout,
        )
        pages_data.update(parse_bwiki_cartridge_pages(batch_payload))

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

    grade = clean_wikitext_markup(kv.get("稀有度", "")).strip().upper()
    rar_num = _RARITY_GRADE_MAP.get(grade, 5)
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
        "Basic Attack": clean_wikitext_markup(kv.get("普攻1", "")) or "普通攻击",
        "Redirect Skill": clean_wikitext_markup(kv.get("战技1", "")) or "变轨技能",
        "Ultimate": clean_wikitext_markup(kv.get("奥义1", "")) or "极轨终结",
        "Support Skill": "援护技",
    }

    combat_tags = [
        clean_cjk_name(t)
        for t in re.split(r"[,，、/]+", clean_wikitext_markup(kv.get("战斗类型", "")))
        if clean_cjk_name(t)
    ]

    return {
        "name": name,
        "rarity_grade": grade or ("S" if rar_num >= 5 else "A"),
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
    for cand in (f"{char_name}立绘", "立绘", f"{char_name}全身"):
        if cand in alt_map:
            portrait_url = alt_map[cand]
            break
    if not portrait_url:
        for k, v in alt_map.items():
            if "立绘" in k:
                portrait_url = v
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
        parsed["images"] = parse_bwiki_char_images(html, char_name=parsed.get("name") or char_name)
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


def parse_gamekee_char_detail(payload: dict[str, Any]) -> dict[str, Any]:
    """解析 GameKee 角色 content_json，提取中文技能名、1~6觉文本与共鸣效果。"""
    data = payload.get("data") or {}
    raw_cj = data.get("content_json") or "[]"
    try:
        cj = json.loads(raw_cj) if isinstance(raw_cj, str) else raw_cj
    except Exception:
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
                        if aw_name or aw_desc:
                            awakenings.append(
                                {
                                    "node": f"{idx}觉",
                                    "node_num": idx,
                                    "title": aw_name or f"觉醒节点 {idx}",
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
    return {"skills": skills, "awakenings": awakenings, "resonances": resonances}


def fetch_gamekee_char_detail(
    content_id: int,
    *,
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
    return parse_gamekee_char_detail(payload)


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

    # Fallback: extract character slugs from href links
    raw = set(re.findall(r"/neverness-to-everness/characters/([a-z0-9-]+)", html or ""))
    return [
        {"slug": s, "is_upcoming": False}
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
                if items and any("is_upcoming" in it for it in items):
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
    """将 Prydwen 已实装但 BWIKI 尚未建档的角色合入目录（过滤 is_upcoming=True）。"""
    merged = [dict(op) for op in bwiki_catalog]
    seen_norm = {norm_token(op.get("name", "")) for op in merged if norm_token(op.get("name", ""))}
    override_by_norm: dict[str, str] = {}
    for k, zh in ((terms or {}).get("character_overrides") or {}).items():
        nk = norm_token(k)
        cjk = clean_cjk_name(zh) if has_cjk(zh) else str(zh).strip()
        if nk and cjk:
            override_by_norm[nk] = cjk

    for item in prydwen_chars:
        if isinstance(item, str):
            slug = item.strip()
            is_upcoming = False
            upd = ""
        elif isinstance(item, dict):
            slug = str(item.get("slug") or "").strip()
            is_upcoming = bool(item.get("is_upcoming"))
            upd = str(item.get("updatedAt") or "")
        else:
            continue

        if not slug or is_upcoming:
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
    endgame_items: list[dict[str, str]] = []
    for li in re.findall(r"<li>(.*?)</li>", endgame_raw, flags=re.I | re.S):
        txt = clean_html_text(li).replace("\n", " ").strip()
        if ":" in txt:
            lbl, val = txt.split(":", 1)
            # Clean trailing English notes such as "before 56% from Cartridge set bonus."
            val_clean = re.sub(r"\s+(?:before|with|from|without|in)\b.*$", "", val, flags=re.I).strip()
            val_clean = re.sub(r"\s*\([^)]+\)", "", val_clean).strip()
            endgame_items.append({"label": lbl.strip(), "value": val_clean or val.strip()})

    return {
        "character": character_obj,
        "ratings": resolve_rsc_value(char_bundle.get("ratings"), rsc_lines, expect_type=list),
        "arcRecs": resolve_rsc_value(char_bundle.get("arcRecs"), rsc_lines, expect_type=list),
        "setRecs": resolve_rsc_value(char_bundle.get("setRecs"), rsc_lines, expect_type=list),
        "statsRecs": resolve_rsc_value(char_bundle.get("statsRecs"), rsc_lines, expect_type=list),
        "skillPriority": resolve_rsc_value(char_bundle.get("skillPriority"), rsc_lines, expect_type=list),
        "skills": resolve_rsc_value(char_bundle.get("skills"), rsc_lines, expect_type=list),
        "teams": resolve_rsc_value(char_bundle.get("teams"), rsc_lines, expect_type=list),
        "synergies": resolve_rsc_value(char_bundle.get("synergies"), rsc_lines, expect_type=list),
        "dupeCalcs": resolve_rsc_value(char_bundle.get("dupeCalcs"), rsc_lines, expect_type=dict),
        "endgameItems": endgame_items,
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
    if not eff_zh:
        eff_zh = f"优先装配{type_zh}驱动块以激活专属属性共鸣。" if type_zh else "按推荐形状拼接驱动块以激活核心属性。"
    return {"title": title_zh, "effect": eff_zh, "type_label": type_zh}


def translate_team_name(raw_name: str, element_zh: str, terms: dict[str, Any], idx: int = 1) -> str:
    """将 Prydwen 配队标题确定性转为纯中文标签，严禁英文残留。"""
    raw = str(raw_name or "").strip()
    if raw and has_cjk(raw) and not detect_english_leak(raw):
        return raw
    reactions: dict[str, str] = terms.get("reactions") or {}
    elements: dict[str, str] = terms.get("elements") or {}
    merged_map = {**elements, **reactions}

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
    """构建《异环》零 Token 中英实体与结构指纹词典。"""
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

    # 结构指纹索引：(rarity_grade, arc_class_zh) -> list[arc]
    arc_by_fp: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for a in bwiki_arcs:
        fp = (str(a.get("rarity_grade") or "S"), str(a.get("arc_class") or ""))
        arc_by_fp.setdefault(fp, []).append(a)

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
        "arc_by_fp": arc_by_fp,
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


def _resolve_arc_zh(
    en_name: str,
    p_arc: dict[str, Any],
    dicts: dict[str, Any],
    terms: dict[str, Any],
) -> dict[str, Any]:
    """将 Prydwen 弧盘名称映射到 BWIKI 中文弧盘条目。"""
    arc_by_name: dict[str, dict[str, Any]] = dicts.get("arc_by_name") or {}
    arc_en_to_zh: dict[str, str] = dicts.get("arc_en_to_zh") or {}
    zh_name = arc_en_to_zh.get(norm_token(en_name), "")
    if zh_name and zh_name in arc_by_name:
        res = dict(arc_by_name[zh_name])
        res["name"] = zh_name
        return res
    if zh_name:
        return {"name": zh_name}
    if p_arc:
        grade = str(p_arc.get("rarity") or "S").upper()
        cls_zh = (terms.get("arc_classes") or {}).get(str(p_arc.get("class") or ""), "")
        cands = (dicts.get("arc_by_fp") or {}).get((grade, cls_zh)) or []
        if len(cands) == 1:
            return cands[0]
    return {"name": zh_name or en_name}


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
    role_zh = b_char.get("role") or (terms.get("roles") or {}).get(str(g_char.get("role") or ""), "")
    elem_zh = b_char.get("element") or (terms.get("elements") or {}).get(str(g_char.get("element") or ""), "")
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
    if "prydwen.gg" in url:
        return "https://www.prydwen.gg/"
    return BWIKI_REFERER


def _download_image_png(
    url: str,
    dest_path: Path,
    *,
    fallback_url: str = "",
    referer: str = BWIKI_REFERER,
    proxy: str | None = None,
    timeout: float = 12.0,
    force: bool = False,
    trim_alpha: bool = False,
) -> bool:
    if not url and not fallback_url:
        return False
    if not force and dest_path.is_file() and dest_path.stat().st_size > 0:
        return True
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    opener = build_opener(proxy)
    for candidate in [u for u in (url, fallback_url) if u]:
        try:
            req = urllib.request.Request(
                candidate,
                headers={"User-Agent": DEFAULT_UA, "Referer": referer or _asset_referer(candidate)},
            )
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
            tmp_path = dest_path.with_name(f".{dest_path.name}.tmp.png")
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as im:
                if trim_alpha:
                    im = trim_transparent_image(im)
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGBA")
                im.save(tmp_path, format="PNG")
            tmp_path.replace(dest_path)
            if dest_path.is_file() and dest_path.stat().st_size > 0:
                return True
        except Exception:
            continue
    return False


def _parse_pct_float(val: Any) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)", str(val or ""))
    return float(m.group(1)) if m else 0.0


# ==================== Assembly & KB Markdown ====================


def assemble_nte_character(
    catalog_char: dict[str, Any],
    bwiki_detail: dict[str, Any] | None,
    gamekee_detail: dict[str, Any] | None,
    prydwen_data: dict[str, Any] | None,
    dicts: dict[str, Any],
    terms: dict[str, Any],
    *,
    template_hash: str = "",
    catalog_update_at: str = "",
    game_paths: GameRuntimePaths | None = None,
    proxy: str | None = None,
    url_manifest: dict[str, str] | None = None,
    failed_urls: set[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """零 Token 合并 BWIKI + GameKee + Prydwen 数据为《异环》标准 JSON 与 KB Markdown。"""
    bwiki_detail = bwiki_detail if isinstance(bwiki_detail, dict) else {}
    gamekee_detail = gamekee_detail if isinstance(gamekee_detail, dict) else {}
    prydwen_data = prydwen_data if isinstance(prydwen_data, dict) else {}

    fallback_urls: dict[str, str] = {}
    localizer = AssetLocalizer(
        game_paths,
        url_manifest=url_manifest,
        failed_urls=failed_urls,
        download_fn=lambda u, d, force=False: _download_image_png(
            u,
            d,
            fallback_url=fallback_urls.get(u, ""),
            referer=_asset_referer(u),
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
        if not raw_url or game_paths is None:
            target[field_key] = ""
            return
        primary, thumb_fb = _upgrade_bwiki_thumb_url(raw_url, prefer_full=prefer_full)
        fb = fallback_url or (thumb_fb if thumb_fb != primary else "")
        if fb and fb != primary:
            fallback_urls[primary] = fb
        localizer.bind(
            target,
            field_key,
            primary,
            rel_path,
            redownload_if_untracked=redownload_if_untracked,
        )

    char_name = str(bwiki_detail.get("name") or catalog_char.get("name") or "").strip()
    if char_name != "Exe":
        char_name = clean_cjk_name(char_name)
    sname = re.sub(r'[\\/:*?"<>|]+', "_", char_name).strip()

    p_char = prydwen_data.get("character")
    if not isinstance(p_char, dict):
        p_char = {}

    # 稀有度 (S=5 / A=4)
    p_rar_str = str(p_char.get("rarity") or "").strip().upper()
    rarity_grade = (
        bwiki_detail.get("rarity_grade")
        or catalog_char.get("rarity_grade")
        or (p_rar_str if p_rar_str in _RARITY_GRADE_MAP else "")
        or "S"
    )
    rarity = int(bwiki_detail.get("rarity") or catalog_char.get("rarity") or _RARITY_GRADE_MAP.get(rarity_grade, 5))

    # 属性与主题色键
    p_elem_en = str(p_char.get("element") or "").strip()
    element = bwiki_detail.get("element") or catalog_char.get("element") or ""
    if not element and p_elem_en:
        element = (terms.get("elements") or {}).get(p_elem_en, "")
    element_key = (terms.get("element_key_map") or {}).get(element, "chaos")

    # 定位 & 弧盘适配
    p_role_en = str(p_char.get("role") or "").strip()
    role = bwiki_detail.get("role") or catalog_char.get("role") or ""
    if not role and p_role_en:
        role = (terms.get("roles") or {}).get(p_role_en, "")
    arc_compat = bwiki_detail.get("arc_compat") or ""
    if not arc_compat and p_char.get("arcCompatibility"):
        arc_compat = (terms.get("arc_classes") or {}).get(str(p_char["arcCompatibility"]), "")

    version = str(p_char.get("release_patch") or "").strip()
    en_name = str(p_char.get("name") or "").upper()
    if not en_name:
        for k, zh in (terms.get("character_overrides") or {}).items():
            if zh == char_name and (k[:1].isupper() or " " in k):
                en_name = k.upper()
                break

    # 定位标签（最多 3 个纯中文短标签）
    role_tags: list[str] = []
    for t in bwiki_detail.get("combat_tags") or catalog_char.get("tags") or []:
        if t and has_cjk(t) and t not in role_tags:
            role_tags.append(t)
    for r_item in prydwen_data.get("ratings") or []:
        if not isinstance(r_item, dict):
            continue
        for tg in r_item.get("tags") or []:
            zh_tg = (terms.get("reactions") or {}).get(str(tg).strip(), "")
            if zh_tg and zh_tg not in role_tags:
                role_tags.append(zh_tg)
    for t in (role, f"{element}系" if element else ""):
        if t and t not in role_tags:
            role_tags.append(t)
    role_tags = role_tags[:3]

    role_comment = bwiki_detail.get("role_comment") or ""
    if not role_comment:
        role_comment = f"{char_name}为{element or '异能'}属性{role or '异能者'}，适配{arc_compat or '专属'}弧盘与异能环合体系。"

    # 图片资产（立绘优先 Prydwen fullImage 透明立绘，回退 BWIKI 立绘）
    imgs = bwiki_detail.get("images") or {}
    alt_map: dict[str, str] = imgs.get("alt_map") or {}
    p_slug = str(p_char.get("slug") or catalog_char.get("prydwen_slug") or "").strip()

    p_full_img = str(p_char.get("fullImage") or "").strip()
    if not p_full_img and p_slug:
        p_full_img = f"{PRYDWEN_CDN_BASE}/characters/{p_slug}_full.webp"
    bw_portrait = str(imgs.get("portrait_url") or "").strip()
    p_small_img = str(p_char.get("thumbnailUrl") or "").strip() or (
        f"{PRYDWEN_CDN_BASE}/characters/{p_slug}_small.webp" if p_slug else ""
    )

    portrait_url = p_full_img or bw_portrait or catalog_char.get("icon_url") or p_small_img
    portrait_fb = bw_portrait or catalog_char.get("icon_url") or p_small_img
    avatar_url = catalog_char.get("icon_url") or p_small_img or portrait_url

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
        el_cdn or el_bw,
        f"assets/shared/elem_{el_hash}.png",
        fallback_url=el_bw,
        prefer_full=True,
    )

    role_en_key = p_role_en.lower() if p_role_en in ("Damage", "Buff", "Survival") else ""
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

    gains: list[tuple[int, float, float]] = []
    for n in range(1, 7):
        t_val = _parse_pct_float(dupe_calcs.get(f"dupe_a{n}"))
        s_val = _parse_pct_float(dupe_calcs.get(f"dupe_a{n}_solo"))
        best = max(t_val, s_val)
        if best > 0:
            gains.append((n, t_val, s_val))

    rec_nodes: set[int] = set()
    if gains:
        ranked = sorted(gains, key=lambda x: max(x[1], x[2]), reverse=True)
        for n, t_val, s_val in ranked[:3]:
            if max(t_val, s_val) >= 4.0 or len(rec_nodes) < 2:
                rec_nodes.add(n)
    if not rec_nodes:
        rec_nodes = {1, 3, 6} if rarity >= 5 else {1, 2, 6}

    gk_awakenings = gamekee_detail.get("awakenings") or []
    awakenings: list[dict[str, Any]] = []
    gains_by_num = {n: (t_v, s_v) for n, t_v, s_v in gains}
    for idx in range(1, 7):
        gk_aw = gk_awakenings[idx - 1] if idx - 1 < len(gk_awakenings) else {}
        t_v, s_v = gains_by_num.get(idx, (0.0, 0.0))
        pct_hint = ""
        if t_v > 0 and s_v > 0:
            pct_hint = f"团队 +{t_v:.1f}% · 单人 +{s_v:.1f}%"
        elif t_v > 0:
            pct_hint = f"团队增益 +{t_v:.1f}%"
        elif s_v > 0:
            pct_hint = f"单人增益 +{s_v:.1f}%"

        summary = str(gk_aw.get("summary") or "").strip()
        if not summary:
            summary = pct_hint or "解锁后可在配队中按需自选切换该觉醒效果。"
        awakenings.append(
            {
                "node": f"{idx}觉",
                "node_num": idx,
                "title": str(gk_aw.get("title") or f"觉醒节点 {idx}"),
                "summary": summary,
                "gain_badge": f"+{max(t_v, s_v):.1f}%" if max(t_v, s_v) > 0 else "",
                "recommended": idx in rec_nodes,
            }
        )

    rec_str = " / ".join(f"{n}觉" for n in sorted(rec_nodes))
    awakening_summary = f"自选觉醒优先推荐：{rec_str}（已解锁节点支持战斗外自由切换；3觉、6觉额外激活共鸣加成）。"
    resonance_note = " ｜ ".join(gamekee_detail.get("resonances") or [])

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
    # 按默认定位或最高百分比保留每个弧盘最佳条目
    raw_arc_recs = [r for r in (prydwen_data.get("arcRecs") or []) if isinstance(r, dict)]
    raw_arc_recs.sort(
        key=lambda r: (
            0 if str(r.get("dupes") or "1") == "1" else 1,
            -_parse_pct_float(r.get("percentage") or r.get("percentage_solo")),
        )
    )
    for idx, ar in enumerate(raw_arc_recs):
        en_arc = str(ar.get("arc") or "").strip()
        if not en_arc or norm_token(en_arc) in seen_arcs:
            continue
        seen_arcs.add(norm_token(en_arc))
        p_arc = global_arcs_by_name.get(norm_token(en_arc)) or {}
        bw_arc = _resolve_arc_zh(en_arc, p_arc, dicts, terms)
        zh_arc = bw_arc.get("name") or en_arc
        a_grade = str(bw_arc.get("rarity_grade") or p_arc.get("rarity") or ("S" if idx == 0 else "A")).upper()
        a_rar = int(bw_arc.get("rarity") or _RARITY_GRADE_MAP.get(a_grade, 5))
        a_class = bw_arc.get("arc_class") or (terms.get("arc_classes") or {}).get(str(p_arc.get("class") or ""), "")
        pct = _parse_pct_float(ar.get("percentage") or ar.get("percentage_solo"))
        dupes_txt = str(ar.get("dupes") or "1").strip()

        if len(arc_items) == 0:
            tier_label = f"首推弧盘 · {a_grade}级"
        elif a_rar >= 5:
            tier_label = f"S级优选 · {pct:.1f}%" if pct else "S级优选"
        else:
            tier_label = f"{a_grade}级替代 · {pct:.1f}%" if pct else f"{a_grade}级替代"

        stat_lbl = translate_stat_expr(str(p_arc.get("special") or ""), terms)
        stat_val = p_arc.get("stat_val")
        stat_str = f"{stat_lbl} {stat_val}%" if (stat_lbl and stat_val and "%" not in stat_lbl) else (
            f"{stat_lbl} {stat_val}" if (stat_lbl and stat_val) else stat_lbl
        )

        note_parts: list[str] = []
        if a_class:
            note_parts.append(f"{a_class}弧盘")
        note_parts.append(f"混频{dupes_txt}")
        if pct and len(arc_items) > 0:
            note_parts.append(f"相对表现 {pct:.1f}%")
        bw_desc = str(bw_arc.get("desc") or "").strip()
        if bw_desc:
            short_desc = bw_desc.split("。", 1)[0].strip()
            if len(short_desc) > 48:
                short_desc = short_desc[:46] + "…"
            if short_desc and not detect_english_leak(short_desc):
                note_parts.append(short_desc)

        a_hash = hashlib.md5(zh_arc.encode("utf-8")).hexdigest()[:8]
        p_arc_id = p_arc.get("id")
        cdn_arc_url = f"{PRYDWEN_CDN_BASE}/weapons/{p_arc_id}.webp" if p_arc_id else ""
        bw_arc_url = str(bw_arc.get("icon_url") or "")

        arc_entry: dict[str, Any] = {
            "name": zh_arc,
            "rarity": a_rar,
            "rarity_grade": a_grade,
            "tier": tier_label,
            "atk_max": str(p_arc.get("atk") or ""),
            "main_stat": stat_str,
            "arc_class": a_class,
            "note": " · ".join(note_parts),
            "icon_local": "",
        }
        _bind_asset(
            arc_entry,
            "icon_local",
            cdn_arc_url or bw_arc_url,
            f"assets/shared/arc_{a_hash}.png",
            fallback_url=bw_arc_url,
        )
        arc_items.append(arc_entry)
        if len(arc_items) >= 4:
            break

    order_text = " > ".join(a["name"] for a in arc_items[:3]) if arc_items else "待补充"

    # 技能加点顺序
    skill_name_map: dict[str, str] = terms.get("skills") or {}
    bw_skills = bwiki_detail.get("skills_by_slot") or {}
    gk_skills = gamekee_detail.get("skills") or {}
    ordered_slots: list[str] = []

    sp_list = [s for s in (prydwen_data.get("skillPriority") or []) if isinstance(s, dict)]
    raw_prio = str(sp_list[0].get("priority") or "") if sp_list else ""
    first_line = clean_html_text(raw_prio).splitlines()[0] if raw_prio else ""
    canonical_slot_lookup = {
        "basic": "Basic Attack",
        "basic attack": "Basic Attack",
        "skill": "Redirect Skill",
        "redirect skill": "Redirect Skill",
        "ult": "Ultimate",
        "ultimate": "Ultimate",
        "support": "Support Skill",
        "support skill": "Support Skill",
    }
    if first_line:
        for tok in re.split(r"\s*(?:>=|>|=|≥)\s*", first_line):
            slot_key = canonical_slot_lookup.get(tok.strip().lower())
            if slot_key and slot_key not in ordered_slots:
                ordered_slots.append(slot_key)
    for fb_slot in ("Redirect Skill", "Ultimate", "Basic Attack", "Support Skill"):
        if fb_slot not in ordered_slots:
            ordered_slots.append(fb_slot)

    skill_priority: list[dict[str, Any]] = []
    for idx, slot_key in enumerate(ordered_slots[:4], start=1):
        slot_zh = skill_name_map.get(slot_key, slot_key)
        gk_sk = gk_skills.get(slot_key) or {}
        sk_title = str(bw_skills.get(slot_key) or gk_sk.get("name") or slot_zh).strip()
        if sk_title == "援护技" and slot_zh == "援护技":
            sk_title = f"{char_name} · 援护"
        skill_priority.append(
            {
                "slot": slot_zh,
                "name": sk_title,
                "rank": idx,
                "level_target": _SKILL_LEVEL_TARGETS[min(idx - 1, len(_SKILL_LEVEL_TARGETS) - 1)],
            }
        )
    skill_prio_text = " > ".join(s["slot"] for s in skill_priority)

    # 毕业参考面板（优先 Prydwen endgame_stats，回退 BWIKI 满级四维）
    grad_items: list[dict[str, Any]] = []
    for idx, eg in enumerate(prydwen_data.get("endgameItems") or []):
        if not isinstance(eg, dict):
            continue
        zh_lbl = translate_stat_expr(eg.get("label", ""), terms)
        val_txt = str(eg.get("value") or "").strip()
        if zh_lbl and val_txt and not detect_english_leak(zh_lbl):
            grad_items.append({"label": zh_lbl, "value": val_txt, "sub": "毕业参考面板", "highlight": idx < 2})
        if len(grad_items) >= 4:
            break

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
        if len(four_pc) > 78:
            four_pc = four_pc[:76] + "…"

        pct = _parse_pct_float(sr.get("percentage") or sr.get("percentage_solo"))
        tag_txt = (
            f"4件套首选 · {pct:.0f}%"
            if len(cart_sets) == 0 and pct
            else ("4件套首选" if len(cart_sets) == 0 else (f"备选 · {pct:.1f}%" if pct else "备选套装"))
        )
        g_set = global_sets_by_name.get(norm_token(en_set)) or {}
        p_set_id = g_set.get("id")
        cdn_set_url = f"{PRYDWEN_CDN_BASE}/sets/{p_set_id}.webp" if p_set_id else ""
        s_hash = hashlib.md5(zh_set.encode("utf-8")).hexdigest()[:8]

        set_entry: dict[str, Any] = {
            "name": zh_set,
            "tag": tag_txt,
            "two_pc": two_pc or "提升对应核心属性伤害或基础词条。",
            "four_pc": four_pc or "契合角色核心循环的 4 件套卡带。",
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
    main_stats_list: list[str] = []
    sub_stats_list: list[str] = []
    if stats_recs:
        raw_main = str(stats_recs[0].get("console_main") or "")
        for part in re.split(r"\s*(?:>>|>=|>|=)\s*", raw_main):
            zh_p = translate_stat_expr(part, terms)
            if zh_p and not detect_english_leak(zh_p) and zh_p not in main_stats_list:
                main_stats_list.append(zh_p)
        raw_subs = str(stats_recs[0].get("subs_priority") or "")
        for part in re.split(r"\s*(?:>>|>=|>|=)\s*", raw_subs):
            zh_p = translate_stat_expr(part, terms)
            if zh_p and not detect_english_leak(zh_p) and zh_p not in sub_stats_list:
                sub_stats_list.append(zh_p)

    if not main_stats_list:
        main_stats_list = [f"{element}系伤害%" if element else "属性伤害%", "暴击伤害", "暴击率", "攻击力%"]
    if not sub_stats_list:
        sub_stats_list = ["暴击率", "暴击伤害", "攻击力%", "充能效率"]

    console_spec = translate_console_spec(p_char.get("console"), terms)

    # 4 人异能环合配队方案
    global_chars_by_slug = {
        str(c.get("slug") or ""): c
        for c in (prydwen_data.get("global_characters") or [])
        if isinstance(c, dict)
    }
    team_items: list[dict[str, Any]] = []
    seen_team_keys: set[tuple[str, ...]] = set()

    def _add_team(slot_strs: list[str], tag: str, note: str) -> None:
        resolved_members: list[dict[str, Any]] = []
        sub_hints: list[str] = []
        for s_raw in slot_strs:
            cands = [x.strip() for x in str(s_raw or "").split(",") if x.strip()]
            if not cands:
                continue
            info = _resolve_char_info(cands[0], dicts, global_chars_by_slug, terms)
            m_sname = re.sub(r'[\\/:*?"<>|]+', "_", info["name"]).strip()
            m_entry: dict[str, Any] = {
                "name": info["name"],
                "role": info["role"],
                "avatar_local": "",
            }
            _bind_asset(m_entry, "avatar_local", info["avatar_url"], f"assets/chars/{m_sname}/avatar.png")
            resolved_members.append(m_entry)
            if len(cands) > 1:
                alt_names = [
                    _resolve_char_info(alt, dicts, global_chars_by_slug, terms)["name"]
                    for alt in cands[1:]
                ]
                sub_hints.append(f"{info['name']}可换{'/'.join(alt_names)}")

        resolved_members.sort(key=lambda m: 0 if m["name"] == char_name else 1)
        resolved_members = resolved_members[:4]
        if len(resolved_members) < 2:
            return
        t_key = tuple(sorted(m["name"] for m in resolved_members))
        if t_key in seen_team_keys:
            return
        seen_team_keys.add(t_key)

        full_note = note
        if sub_hints:
            full_note = f"{note}（替补：{'；'.join(sub_hints)}）"

        team_items.append(
            {
                "name": " · ".join(m["name"] for m in resolved_members),
                "tag": tag,
                "members": resolved_members,
                "note": full_note,
            }
        )

    for idx, t in enumerate(prydwen_data.get("teams") or [], start=1):
        if not isinstance(t, dict):
            continue
        slots = [str(t.get(f"slot_{i}") or "").strip() for i in range(1, 5) if t.get(f"slot_{i}")]
        tag = translate_team_name(str(t.get("name") or ""), element, terms, idx=idx)
        note = f"围绕{char_name}的异能环合与技能循环构筑的 4 人实战编队。"
        _add_team(slots, tag, note)
        if len(team_items) >= 4:
            break

    if not team_items and prydwen_data.get("synergies"):
        syn_slugs = [
            str(s.get("synergy") or "").strip()
            for s in prydwen_data["synergies"]
            if isinstance(s, dict) and s.get("synergy")
        ]
        if syn_slugs:
            _add_team([char_name, *syn_slugs[:3]], "机制协同推荐", f"基于异能环合与增益协同自动匹配的{char_name}推荐阵容。")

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
        },
        "character": {
            "name": char_name,
            "en_name": en_name,
            "title": " · ".join(x for x in (f"{element}系异能" if element else "", role, f"{arc_compat}弧盘" if arc_compat else "") if x),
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
            "avatar_local": char_assets.get("avatar_local", ""),
            "element_icon_local": char_assets.get("element_icon_local", ""),
            "role_icon_local": char_assets.get("role_icon_local", ""),
            "awakenings": awakenings,
            "awakening_summary": awakening_summary,
            "resonance_note": resonance_note,
        },
        "arcs": {
            "order_text": order_text,
            "note": f"弧盘适配类型为「{arc_compat or '对应类型'}」，匹配类型后方可激活全部调弧特效。",
            "items": arc_items,
        },
        "skills": {
            "priority_text": skill_prio_text,
            "priority": skill_priority,
            "trait_name": bwiki_detail.get("trait_name") or "",
            "trait_summary": bwiki_detail.get("trait_summary") or "",
        },
        "graduation_stats": {
            "note": "展示实战毕业面板阈值或满级基础面板参考。",
            "items": grad_items,
        },
        "cartridges": {
            "sets": cart_sets,
            "main_stats": main_stats_list[:4],
            "sub_stats": sub_stats_list[:5],
            "console_spec": console_spec,
        },
        "teams": {
            "general_note": f"4 人小队注重{element or '多'}属性异能环合触发、倾陷破韧与核心爆发轴衔接。",
            "items": team_items,
        },
        "materials": {
            "ascension": [],
            "skill_upgrade": [],
        },
    }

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

    lines = [
        f"# {ch.get('name', '')}（异环角色一图流）",
        "",
        f"- **稀有度**：{ch.get('rarity_grade', 'S')}级",
        f"- **异能属性**：{ch.get('element', '')}",
        f"- **战斗定位 / 弧盘适配**：{ch.get('role', '')} / {ch.get('arc_compat', '')}",
        "",
        "## 自选觉醒解析",
        ch.get("awakening_summary", ""),
    ]
    for aw in ch.get("awakenings") or []:
        rec = "【推荐】" if aw.get("recommended") else ""
        lines.append(f"- **{aw.get('node')} · {aw.get('title')}**{rec}：{aw.get('summary', '')}")
    if ch.get("resonance_note"):
        lines.append(f"- **共鸣加成**：{ch.get('resonance_note')}")

    lines.extend(["", "## 弧盘推荐", f"- 推荐顺序：{arcs.get('order_text', '')}"])
    for a in arcs.get("items") or []:
        lines.append(f"- **{a.get('name')}**（{a.get('tier', '')}）：{a.get('main_stat', '')} | {a.get('note', '')}")

    lines.extend(["", "## 技能加点", f"- 加点优先级：{sk.get('priority_text', '')}"])
    if sk.get("trait_summary"):
        lines.append(f"- 核心特性 **{sk.get('trait_name', '')}**：{sk.get('trait_summary')}")

    lines.extend(["", "## 空幕卡带与词条"])
    for cs in ct.get("sets") or []:
        lines.append(f"- **{cs.get('name')}**（{cs.get('tag', '')}）：2件 {cs.get('two_pc', '')} / 4件 {cs.get('four_pc', '')}")
    if ct.get("main_stats"):
        lines.append("- 空幕主词条：" + " > ".join(ct["main_stats"]))
    if ct.get("sub_stats"):
        lines.append("- 空幕副词条：" + " > ".join(ct["sub_stats"]))

    lines.extend(["", "## 4 人异能环合配队"])
    for t in tm.get("items") or []:
        lines.append(f"- **{t.get('name')}**（{t.get('tag', '')}）：{t.get('note', '')}")

    return "\n".join(lines).strip() + "\n"
