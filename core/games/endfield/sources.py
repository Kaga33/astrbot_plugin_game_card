"""《明日方舟：终末地》三层零 Token 混合数据源采集、中英词典映射与标准化拼装（零 AstrBot 依赖）。"""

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
from typing import Any, TypeVar

from ...bwiki import is_bwiki_retryable_error, wait_bwiki_slot
from ...dict_cache import (
    AssetLocalizer,
    is_retryable_http_error,
    load_cached_dict,
    load_url_manifest,
    resolve_rsc_value,
    save_cached_dict,
    save_url_manifest,
    seed_url_manifest_entry,
    should_redownload_asset,
    trim_transparent_image,
    update_url_manifest_entry,
)
from ...paths import GameRuntimePaths
from ...quality import evaluate_card_quality, has_cjk

BWIKI_API_URL = "https://wiki.biligame.com/zmd/api.php"
BWIKI_REFERER = "https://wiki.biligame.com/zmd/"
PRYDWEN_CHARS_URL = "https://www.prydwen.gg/arknights-endfield/characters"
PRYDWEN_CHAR_URL = "https://www.prydwen.gg/arknights-endfield/characters/{slug}"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SCHEMA_VERSION = 4
I18N_TERMS_PATH = Path(__file__).resolve().parent / "i18n_terms.json"

_RARITY_COLOR_MAP = {
    "6星": 6,
    "5星": 5,
    "4星": 4,
    "橙色": 6,
    "金色": 6,
    "紫色": 5,
    "蓝色": 4,
    "绿色": 3,
    "白色": 2,
}
_MATERIAL_RARITY_KEYWORDS = [
    (6, ["晶核", "微粒", "纯晶", "至晶", "血菌", "D96钢样品四", "超距辉映管", "快子遴捡晶格", "三相纳米片"]),
    (5, ["协议圆盘组", "高级作战记录", "高级认知载体", "重红柱状菌", "受蚀玉化叶"]),
    (4, ["协议圆盘", "中级作战记录", "中红柱状菌", "轻红柱状菌", "中级认知载体"]),
    (3, ["折金票", "初级作战记录", "初级认知载体"]),
]


def _rarity(*values: Any) -> int:
    """仅采纳可辨认的星级或品质，0 和未知标签不阻挡后续来源。"""
    for value in values:
        label = str(value or "").strip()
        if label in _RARITY_COLOR_MAP:
            return _RARITY_COLOR_MAP[label]
        if match := re.fullmatch(r"([1-6])\s*[星★]?", label):
            return int(match[1])
    return 0


def load_i18n_terms(path: Path = I18N_TERMS_PATH) -> dict[str, Any]:
    """加载终末地静态中英术语与实体映射表。"""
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

    # 递归剥离常见着色/异常模板，如 {{颜色|橙|失衡}} -> 失衡，{{异常|破防}} -> 破防
    for _ in range(4):
        updated = re.sub(r"\{\{(?:颜色|color)\|[^|{}]+\|([^{}]+)\}\}", r"\1", s, flags=re.I)
        updated = re.sub(r"\{\{(?:异常|状态|图标|link)\|([^{}|]+)(?:\|[^{}]+)?\}\}", r"\1", updated, flags=re.I)
        updated = re.sub(r"\[\[[^|\[\]]+\|([^\[\]]+)\]\]", r"\1", updated)
        updated = re.sub(r"\[\[([^\[\]]+)\]\]", r"\1", updated)
        if updated == s:
            break
        s = updated

    # 兜底移除残留花括号模板标记
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = s.replace("'''", "").replace("''", "")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    return "\n".join(ln for ln in lines if ln)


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
    """带全局线程安全节流与 HTTP 567/429 指数退避的 BWIKI MediaWiki API 请求封装。"""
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


# ==================== Layer A: BWIKI Endfield ====================


def parse_bwiki_operator_revisions(payload: dict[str, Any]) -> dict[str, dict[str, str]]:
    """解析 Category:干员 generator+revisions JSON，提取 pageid/revid/timestamp 指纹。"""
    pages = ((payload.get("query") or {}).get("pages")) or {}
    out: dict[str, dict[str, str]] = {}
    for page in pages.values():
        if not isinstance(page, dict):
            continue
        title = clean_cjk_name(page.get("title") or "")
        if not title:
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


def fetch_bwiki_operator_revisions(*, proxy: str | None = None, timeout: float = 20.0) -> dict[str, dict[str, str]]:
    payload = bwiki_get_json(
        {
            "action": "query",
            "generator": "categorymembers",
            "gcmtitle": "Category:干员",
            "gcmlimit": "100",
            "prop": "revisions",
            "rvprop": "ids|timestamp",
        },
        proxy=proxy,
        timeout=timeout,
    )
    return parse_bwiki_operator_revisions(payload)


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
    """将小尺寸 BWIKI 缩略图升级为高清/原图链接，并返回 (首选URL, 回退URL)。"""
    raw = str(url or "").strip()
    if not raw:
        return "", ""
    if "/images/zmd/thumb/" in raw:
        m = re.match(r"^(https?://[^/]+/images/zmd)/thumb/([0-9a-f]/[0-9a-f]{2}/[^/]+)/\d+px-[^/]+$", raw)
        if m:
            full_url = f"{m.group(1)}/{m.group(2)}"
            if prefer_full:
                return full_url, raw
            # 小图（20px/30px）放大或使用原图
            px_m = re.search(r"/(\d+)px-", raw)
            if px_m and int(px_m.group(1)) <= 70:
                return full_url, raw
    return raw, raw


def parse_bwiki_operator_index(html: str) -> list[dict[str, Any]]:
    """解析 BWIKI《干员图鉴》prop=text HTML，提取干员基础属性与头像。"""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in re.finditer(r'<div class="zmd-icon divsort"([^>]*)>(.*?)</div>', html or "", re.S):
        attrs_str, inner = m.group(1), m.group(2)
        attrs = dict(re.findall(r'data-param(\d+)="([^"]*)"', attrs_str))
        m_title = re.search(r'title="([^"]+)"', inner)
        if not m_title:
            continue
        name = clean_cjk_name(m_title.group(1))
        if not name or name in seen:
            continue
        seen.add(name)
        rar_str = attrs.get("1", "")
        rar_num = _rarity(rar_str)
        m_av = re.search(r'<img[^>]*alt="[^"]*头像[^"]*"[^>]*>', inner)
        img_url = _extract_img_url_from_tag(m_av.group(0) if m_av else inner)
        items.append(
            {
                "name": name,
                "rarity_str": rar_str,
                "rarity": rar_num,
                "op_class": attrs.get("2", ""),
                "element": attrs.get("3", ""),
                "tags": [t.strip() for t in re.split(r"[、,，]+", attrs.get("4", "")) if t.strip()],
                "faction": attrs.get("5", ""),
                "weapon_type": attrs.get("11", ""),
                "main_stat": attrs.get("12", ""),
                "sub_stat": attrs.get("13", ""),
                "icon_url": img_url,
            }
        )
    return items


def fetch_bwiki_operator_index(*, proxy: str | None = None, timeout: float = 20.0) -> list[dict[str, Any]]:
    data = bwiki_get_json(
        {"action": "parse", "page": "干员图鉴", "prop": "text"},
        proxy=proxy,
        timeout=timeout,
    )
    html = ((data.get("parse") or {}).get("text") or {}).get("*", "")
    return parse_bwiki_operator_index(html)


def fetch_bwiki_catalog(*, proxy: str | None = None, timeout: float = 20.0) -> list[dict[str, Any]]:
    """阶段一目录合并：结合 Category:干员 修订指纹与《干员图鉴》属性面板。"""
    revs = fetch_bwiki_operator_revisions(proxy=proxy, timeout=timeout)
    try:
        idx_list = fetch_bwiki_operator_index(proxy=proxy, timeout=timeout)
    except Exception:
        idx_list = []

    by_name: dict[str, dict[str, Any]] = {it["name"]: dict(it) for it in idx_list}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    for name, rev in revs.items():
        base = dict(by_name.get(name) or {"name": name, "rarity": 0})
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


def merge_prydwen_catalog_entries(
    bwiki_catalog: list[dict[str, Any]],
    prydwen_slugs: Sequence[str],
    terms: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """将 Prydwen 已收录但 BWIKI 尚未建档的干员合并进目录（纯增量、不改变既有顺序）。"""
    merged = [dict(op) for op in bwiki_catalog]
    seen_norm = {norm_token(op.get("name", "")) for op in merged if norm_token(op.get("name", ""))}
    override_by_norm: dict[str, str] = {}
    for k, zh in ((terms or {}).get("character_overrides") or {}).items():
        nk = norm_token(k)
        cjk = clean_cjk_name(zh)
        if nk and cjk:
            override_by_norm[nk] = cjk

    for slug in prydwen_slugs:
        s = str(slug or "").strip()
        if not s:
            continue
        zh_name = override_by_norm.get(norm_token(s), "")
        if not zh_name:
            continue
        zn = norm_token(zh_name)
        if zn in seen_norm:
            continue
        seen_norm.add(zn)
        merged.append(
            {
                "entry_id": f"prydwen:{s}",
                "name": zh_name,
                "prydwen_slug": s,
                "rarity": 0,
                "element": "",
                "op_class": "",
                "weapon_type": "",
                "icon_url": "",
                "update_at": "",
            }
        )
    return merged


def parse_bwiki_weapons_index(html: str) -> list[dict[str, Any]]:
    """解析 BWIKI《武器图鉴》prop=text HTML（使用 data-param1 行选择器覆盖全部 77 把武器）。"""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in re.finditer(r"<tr[^>]*data-param1=[^>]*>.*?</tr>", html or "", re.S):
        tr = m.group(0)
        tds = [
            re.sub(r"\s+", " ", clean_html_text(td)).strip()
            for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        ]
        if len(tds) < 7:
            continue
        name = clean_cjk_name(tds[1])
        if not name or name in seen:
            continue
        seen.add(name)
        rar_str = tds[2]
        quality = re.search(r'\bdata-param1="([^"]+)"', tr.partition(">")[0])
        rar_num = _rarity(rar_str, quality[1] if quality else "")
        stat3_full = tds[6]
        essence_prefix = stat3_full.split("·", 1)[0].strip() if "·" in stat3_full else stat3_full
        img_url = _extract_img_url_from_tag(tr)
        items.append(
            {
                "name": name,
                "rarity_str": rar_str,
                "rarity": rar_num,
                "weapon_type": tds[3],
                "stat1": tds[4],
                "stat2": tds[5],
                "stat3": stat3_full,
                "essence_prefix": essence_prefix,
                "icon_url": img_url,
            }
        )
    return items


def fetch_bwiki_weapons_index(*, proxy: str | None = None, timeout: float = 20.0) -> list[dict[str, Any]]:
    data = bwiki_get_json(
        {"action": "parse", "page": "武器图鉴", "prop": "text"},
        proxy=proxy,
        timeout=timeout,
    )
    html = ((data.get("parse") or {}).get("text") or {}).get("*", "")
    return parse_bwiki_weapons_index(html)


def _clean_bwiki_gear_piece_name(raw_name: str, set_name: str = "") -> str:
    """清理 BWIKI《装备图鉴》中残缺图片导致的文件名残留与重复套装后缀。"""
    text = re.sub(
        r"^文件:[^\r\n]+?\.(?:png|jpg|jpeg|webp)\s*",
        "",
        str(raw_name or "").strip(),
        flags=re.I,
    ).strip()
    name = clean_cjk_name(text)
    cleaned_set = clean_cjk_name(set_name)
    if cleaned_set and name.startswith(cleaned_set) and name.endswith(cleaned_set) and len(name) > len(cleaned_set) * 2:
        name = name[: -len(cleaned_set)].strip()
    return name


def parse_bwiki_gear_index(html: str) -> dict[str, Any]:
    """解析 BWIKI《装备图鉴》prop=text HTML，提取套装中文效果与全部散件装备信息。"""
    sets_by_name: dict[str, dict[str, Any]] = {}
    pieces_by_name: dict[str, dict[str, Any]] = {}

    for m in re.finditer(r"<tr[^>]*data-param1=[^>]*>.*?</tr>", html or "", re.S):
        tr = m.group(0)
        tds = [
            re.sub(r"\s+", " ", clean_html_text(td)).strip()
            for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        ]
        if len(tds) < 10:
            continue
        rar_str = tds[1]
        slot = tds[2]
        set_name = clean_cjk_name(tds[3])
        piece_name = _clean_bwiki_gear_piece_name(tds[0], set_name)
        main_stat = tds[5]
        attrs = [x for x in (tds[6], tds[7], tds[8]) if x and x != "-"]
        set_eff = re.sub(r"^3件套组效果[:：]\s*", "", tds[9]).strip()
        img_url = _extract_img_url_from_tag(tr)

        if piece_name:
            pieces_by_name[piece_name] = {
                "name": piece_name,
                "rarity": _rarity(rar_str),
                "slot": slot,
                "set_name": set_name,
                "main_stat": main_stat,
                "attrs": attrs,
                "icon_url": img_url,
            }
        if set_name:
            entry = sets_by_name.setdefault(
                set_name,
                {
                    "name": set_name,
                    "three_pc": "",
                    "icon_url": img_url,
                    "pieces": [],
                },
            )
            if set_eff and not entry["three_pc"]:
                entry["three_pc"] = set_eff
            if img_url and not entry["icon_url"]:
                entry["icon_url"] = img_url
            if piece_name:
                entry["pieces"].append(pieces_by_name[piece_name])

    return {"sets_by_name": sets_by_name, "pieces_by_name": pieces_by_name}


def fetch_bwiki_gear_index(*, proxy: str | None = None, timeout: float = 20.0) -> dict[str, Any]:
    data = bwiki_get_json(
        {"action": "parse", "page": "装备图鉴", "prop": "text"},
        proxy=proxy,
        timeout=timeout,
    )
    html = ((data.get("parse") or {}).get("text") or {}).get("*", "")
    return parse_bwiki_gear_index(html)


def fetch_bwiki_dictionaries(
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
    cache_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """拉取 BWIKI 终末地武器与装备词典，支持分项容错、磁盘缓存回退与双缺失熔断。"""
    cached = load_cached_dict(cache_path) if cache_path is not None else None
    cached_weapons = (cached or {}).get("weapons") if isinstance((cached or {}).get("weapons"), list) else []
    cached_gear = (cached or {}).get("gear") if isinstance((cached or {}).get("gear"), dict) else {}

    weapons: list[dict[str, Any]] = []
    gear: dict[str, Any] = {}
    fetched_any = False

    try:
        weapons = fetch_bwiki_weapons_index(proxy=proxy, timeout=timeout)
        if weapons:
            fetched_any = True
    except Exception as exc:
        print(f"[WARN] BWIKI weapons index failed: {exc}")
    if not weapons:
        weapons = list(cached_weapons)

    try:
        gear = fetch_bwiki_gear_index(proxy=proxy, timeout=timeout)
        if gear and (gear.get("sets_by_name") or gear.get("pieces_by_name")):
            fetched_any = True
        else:
            gear = {}
    except Exception as exc:
        print(f"[WARN] BWIKI gear index failed: {exc}")
    if not gear:
        gear = dict(cached_gear)

    if cache_path is not None and fetched_any:
        try:
            save_cached_dict(cache_path, {"weapons": weapons, "gear": gear})
        except Exception as exc:
            print(f"[WARN] Save Endfield BWIKI dictionary cache failed: {exc}")

    if not weapons or not gear:
        missing = [name for name, val in (("weapons", weapons), ("gear", gear)) if not val]
        raise RuntimeError(
            f"BWIKI 终末地关键词典缺失（{', '.join(missing)}）且无可用本地缓存，中止同步以防产出英文残次卡片"
        )
    return weapons, gear


def _extract_operator_template_fields(wikitext: str) -> dict[str, str]:
    """按行首 |key= 切分 {{干员|...}} 模板，正确保留跨行描述字段。"""
    fields: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []

    in_template = False
    for line in (wikitext or "").splitlines():
        stripped = line.strip()
        if not in_template:
            if stripped.startswith("{{干员"):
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


def parse_bwiki_operator_wikitext(wikitext: str) -> dict[str, Any]:
    """解析 BWIKI 干员页 Wikitext，提取基础档案、技能、天赋、潜能与养成材料。"""
    kv = _extract_operator_template_fields(wikitext)
    if not kv:
        return {}

    rar_num = _rarity(clean_wikitext_markup(kv.get("稀有度", "")))

    # 简评：优先取人事简述首段非引用正文
    summary_raw = clean_wikitext_markup(kv.get("人事简述", ""))
    summary_lines = [ln for ln in summary_raw.splitlines() if ln and not ln.startswith("——")]
    role_comment = summary_lines[0] if summary_lines else ""
    if len(role_comment) > 95:
        role_comment = role_comment[:93] + "…"

    # 潜能 1~5
    potentials: list[dict[str, Any]] = []
    for idx in range(1, 6):
        p_name = clean_wikitext_markup(kv.get(f"潜能{idx}", ""))
        p_desc = clean_wikitext_markup(kv.get(f"潜能{idx}描述", "")).replace("\n", " ")
        potentials.append(
            {
                "node": f"{idx}潜",
                "node_num": idx,
                "title": p_name,
                "summary": p_desc,
                "recommended": False,
            }
        )

    # 天赋 1~2（优先取最高非空阶段）
    talents: list[dict[str, str]] = []
    for t_idx in (1, 2):
        t_name = clean_wikitext_markup(kv.get(f"天赋{t_idx}", ""))
        t_desc = ""
        for stage in (3, 2, 1):
            cand = clean_wikitext_markup(kv.get(f"天赋{t_idx}阶段{stage}", "")).replace("\n", " ")
            if cand:
                t_desc = cand
                break
        if t_name:
            if len(t_desc) > 95:
                t_desc = t_desc[:93] + "…"
            talents.append({"name": t_name, "summary": t_desc})

    # 4 项技能及连携技触发条件
    combo_desc = clean_wikitext_markup(kv.get("连携技描述", ""))
    combo_lines = [ln for ln in combo_desc.splitlines() if ln]
    combo_trigger = combo_lines[0] if combo_lines else ""
    if len(combo_trigger) > 85:
        combo_trigger = combo_trigger[:83] + "…"

    skills_by_slot = {
        "Basic Attack": clean_wikitext_markup(kv.get("普攻名称", "")),
        "Battle Skill": clean_wikitext_markup(kv.get("战技名称", "")),
        "Combo Skill": clean_wikitext_markup(kv.get("连携技名称", "")),
        "Ultimate": clean_wikitext_markup(kv.get("终结技名称", "")),
    }

    def _split_mats(raw: str) -> list[str]:
        cleaned = clean_wikitext_markup(raw)
        return [x.strip() for x in re.split(r"[,，、/]+", cleaned) if x.strip()]

    elite_mats = _split_mats(kv.get("干员精英化地图材料", "")) + _split_mats(kv.get("干员精英化副本材料", ""))
    mastery_sources = [
        ("普攻", _split_mats(kv.get("普攻专精地图材料", "")) + _split_mats(kv.get("普攻专精副本材料", ""))),
        ("战技", _split_mats(kv.get("战技专精地图材料", "")) + _split_mats(kv.get("战技专精副本材料", ""))),
        ("连携", _split_mats(kv.get("连携技专精地图材料", "")) + _split_mats(kv.get("连携技专精副本材料", ""))),
        ("终结技", _split_mats(kv.get("终结技专精地图材料", "")) + _split_mats(kv.get("终结技专精副本材料", ""))),
    ]

    return {
        "name": clean_cjk_name(kv.get("干员代号", "")),
        "rarity": rar_num,
        "op_class": clean_wikitext_markup(kv.get("职业", "")),
        "element": clean_wikitext_markup(kv.get("属性", "")),
        "weapon_type": clean_wikitext_markup(kv.get("武器", "")),
        "tags": _split_mats(kv.get("TAG", "")),
        "faction": clean_wikitext_markup(kv.get("阵营", "")),
        "release_date": clean_wikitext_markup(kv.get("实装日期", "")),
        "main_stat": clean_wikitext_markup(kv.get("主属性", "")),
        "sub_stat": clean_wikitext_markup(kv.get("副属性", "")),
        "role_comment": role_comment,
        "potentials": potentials,
        "talents": talents,
        "skills_by_slot": skills_by_slot,
        "combo_trigger": combo_trigger,
        "elite_mats": elite_mats,
        "mastery_sources": mastery_sources,
    }


def parse_bwiki_operator_images(html: str, char_name: str = "") -> dict[str, Any]:
    """从 BWIKI 干员页 prop=text HTML 中提取立绘、图标与物品图片 URL 映射。"""
    alt_map: dict[str, str] = {}
    item_icons: dict[str, str] = {}
    for m in re.finditer(r'<img[^>]*alt="([^"]*)"[^>]*>', html or "", re.S):
        tag = m.group(0)
        raw_alt = re.sub(r"\.png$", "", str(m.group(1) or "").strip(), flags=re.I).strip()
        src = _extract_img_url_from_tag(tag)
        if not raw_alt or not src:
            continue
        if raw_alt.startswith(("物品 ", "物品_")):
            item_key = clean_cjk_name(raw_alt[3:])
            if item_key and item_key not in item_icons:
                item_icons[item_key] = src
        key = clean_cjk_name(raw_alt)
        if key and key not in alt_map:
            alt_map[key] = src

    # 关联角色和导航区域也可能包含其他人的立绘，禁止仅凭包含“立绘”回退。
    name = clean_cjk_name(char_name)
    labels = ("立绘", "全身立绘", "全身")
    exact = [key for label in labels for key in (name + label, label + name)] if name else []
    portrait_url = next((alt_map[key] for key in [*exact, *labels] if key in alt_map), "")

    return {
        "alt_map": alt_map,
        "portrait_url": portrait_url,
        "item_icons": item_icons,
    }


def fetch_bwiki_operator_detail(
    char_name: str,
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """单次请求获取 BWIKI 干员页 Wikitext 与渲染 HTML，减少频控压力。"""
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
        parsed = parse_bwiki_operator_wikitext(wt)
        identity = parsed.get("name") or clean_cjk_name(parse_obj.get("title") or "")
        if not parsed or identity != clean_cjk_name(char_name):
            return {}
        parsed["name"] = identity
        parsed["images"] = parse_bwiki_operator_images(html, char_name=identity)
        return parsed
    return {}


# ==================== Layer B: Prydwen Endfield RSC ====================


def parse_prydwen_endfield_slugs(html: str) -> list[str]:
    """从 Prydwen Endfield 目录页提取有效角色 slug（过滤时间戳哈希路径）。"""
    raw = set(re.findall(r"/arknights-endfield/characters/([a-z0-9-]+)", html or ""))
    return sorted(s for s in raw if not re.match(r"^\d{10,}-", s))


_PrydwenPayload = TypeVar("_PrydwenPayload", list[str], dict[str, Any])


def _fetch_prydwen(
    url: str, parse: Callable[[str], _PrydwenPayload], proxy: str | None, timeout: float,
) -> _PrydwenPayload:
    """目录与详情统一重试瞬态故障及空载荷，404 等确定性错误立刻返回调用方。"""
    for attempt in range(4):
        try:
            page = http_get_text(url, headers={"Referer": "https://www.prydwen.gg/"}, proxy=proxy, timeout=timeout)
            parsed = parse(page)
            if parsed:
                return parsed
        except Exception as exc:
            if not is_retryable_http_error(exc) or attempt == 3:
                raise
        if attempt < 3:
            time.sleep(1.5 * (2**attempt))
    raise RuntimeError(f"Prydwen Endfield RSC payload empty for {url}")


def fetch_prydwen_endfield_slugs(*, proxy: str | None = None, timeout: float = 20.0) -> list[str]:
    return _fetch_prydwen(PRYDWEN_CHARS_URL, parse_prydwen_endfield_slugs, proxy, timeout)


def _extract_rsc_payload_text(html: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html or "", re.S)
    parts: list[str] = []
    for chunk in chunks:
        try:
            parts.append(json.loads(f'"{chunk}"'))
        except Exception:
            parts.append(chunk)
    return "".join(parts)


def parse_prydwen_endfield_rsc(html: str) -> dict[str, Any]:
    """纯离线解析 Prydwen Endfield 角色详情页 SSR/RSC 载荷。"""
    full_rsc = _extract_rsc_payload_text(html)
    if not full_rsc:
        return {}

    rsc_lines: dict[str, str] = {}
    parsed_roots: list[Any] = []
    for line in full_rsc.split("\n"):
        if ":" not in line:
            continue
        lid, rest = line.split(":", 1)
        rsc_lines[lid.strip()] = rest
        if len(rest) > 200 and rest.startswith(("[", "{")):
            try:
                parsed_roots.append(json.loads(rest))
            except Exception:
                continue

    global_data: dict[str, Any] = {}
    char_bundle: dict[str, Any] = {}

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if not global_data and "characters" in node and "weapons" in node and "gearSets" in node:
                global_data.update(node)
            if not char_bundle and "weaponRecs" in node and "gearSetRecs" in node:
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
    if "stats" in character_obj:
        character_obj = dict(character_obj)
        character_obj["stats"] = resolve_rsc_value(character_obj.get("stats"), rsc_lines, expect_type=dict)
    endgame_val = resolve_rsc_value(character_obj.get("endgameStats"), rsc_lines)
    endgame_raw = str(endgame_val or "")
    endgame_items: list[dict[str, str]] = []
    for li in re.findall(r"<li>(.*?)</li>", endgame_raw, flags=re.I | re.S):
        txt = clean_html_text(li).replace("\n", " ").strip()
        if ":" in txt:
            lbl, val = txt.split(":", 1)
            val = re.sub(r"\s*\([^)]+\)", "", val).strip()
            endgame_items.append({"label": lbl.strip(), "value": val, "sub": "实战毕业参考"})

    return {
        "character": character_obj,
        "tierRatings": resolve_rsc_value(char_bundle.get("tierRatings"), rsc_lines, expect_type=list),
        "weaponRecs": resolve_rsc_value(char_bundle.get("weaponRecs"), rsc_lines, expect_type=list),
        "gearSetRecs": resolve_rsc_value(char_bundle.get("gearSetRecs"), rsc_lines, expect_type=list),
        "skillOrders": resolve_rsc_value(char_bundle.get("skillOrders"), rsc_lines, expect_type=list),
        "teams": resolve_rsc_value(char_bundle.get("teams"), rsc_lines, expect_type=list),
        "teamSetup": resolve_rsc_value(char_bundle.get("teamSetup"), rsc_lines, expect_type=dict),
        "teamRotations": resolve_rsc_value(char_bundle.get("teamRotations"), rsc_lines, expect_type=list),
        "synergies": resolve_rsc_value(char_bundle.get("synergies"), rsc_lines, expect_type=list),
        "dupeCalcs": resolve_rsc_value(char_bundle.get("dupeCalcs"), rsc_lines, expect_type=dict),
        "altPieces": resolve_rsc_value(char_bundle.get("altPieces"), rsc_lines, expect_type=list),
        "endgameItems": endgame_items,
        "global_characters": resolve_rsc_value(global_data.get("characters"), rsc_lines, expect_type=list),
        "global_weapons": resolve_rsc_value(global_data.get("weapons"), rsc_lines, expect_type=list),
        "global_gear_sets": resolve_rsc_value(global_data.get("gearSets"), rsc_lines, expect_type=list),
        "global_gear_pieces": resolve_rsc_value(global_data.get("gearPieces"), rsc_lines, expect_type=list),
    }


def fetch_prydwen_endfield_character(
    slug: str,
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    url = PRYDWEN_CHAR_URL.format(slug=slug)
    parsed = _fetch_prydwen(url, parse_prydwen_endfield_rsc, proxy, timeout)
    if (parsed.get("character") or {}).get("slug") != slug:
        raise ValueError(f"Prydwen 干员详情标识不符：{slug}")
    return parsed


# ==================== Zero-Token Translation & Assembly ====================


def translate_stat_expr(expr: str, terms: dict[str, Any]) -> str:
    """确定性词条表达式翻译（最长键优先、忽略大小写替换），零 LLM Token 消耗。"""
    text = str(expr or "").strip()
    if not text:
        return ""
    stat_map: dict[str, str] = terms.get("stats") or {}
    text = re.sub(r"\s*>=\s*", " ≥ ", text)
    text = re.sub(r"\s*>\s*", " > ", text)
    text = re.sub(r"\s*=\s*", " = ", text)
    text = re.sub(r"\(\s*Until\s+([^)]+)\)", r"(达\1)", text, flags=re.I)
    for en_p, zh_p in (
        ("in statscreen", "面板"),
        ("in combat", "局内"),
        ("before combat", "进战前"),
        ("if needed", "按需"),
    ):
        text = re.sub(r"(?<![A-Za-z])" + re.escape(en_p) + r"(?![A-Za-z])", zh_p, text, flags=re.I)
    for en_key in sorted(stat_map.keys(), key=len, reverse=True):
        zh_val = stat_map[en_key]
        pattern = re.compile(r"(?<![A-Za-z])" + re.escape(en_key) + r"(?![A-Za-z%])", re.I)
        text = pattern.sub(zh_val, text)
    return re.sub(r"\s+", " ", text).strip()


def _strip_bwiki_stat_tier(stat_label: str) -> str:
    return re.sub(r"(?:提升)?·(?:大|中|小)$", "", str(stat_label or "")).strip()


def build_endfield_dictionaries(
    bwiki_catalog: list[dict[str, Any]],
    bwiki_weapons: list[dict[str, Any]],
    bwiki_gear: dict[str, Any],
    terms: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建零 Token 中英实体与结构指纹词典。"""
    terms = terms or {}
    op_by_name = {op["name"]: op for op in bwiki_catalog if op.get("name")}
    wp_by_name = {w["name"]: w for w in bwiki_weapons if w.get("name")}

    # 结构指纹索引：(rarity, weapon_type_zh, stat1_base, stat2_base) -> list[weapon]
    wp_by_fp: dict[tuple[int, str, str, str], list[dict[str, Any]]] = {}
    for w in bwiki_weapons:
        rarity = _rarity(w.get("rarity"))
        if not rarity:
            continue
        fp = (
            rarity,
            str(w.get("weapon_type") or ""),
            _strip_bwiki_stat_tier(w.get("stat1", "")),
            _strip_bwiki_stat_tier(w.get("stat2", "")),
        )
        wp_by_fp.setdefault(fp, []).append(w)

    char_en_to_zh: dict[str, str] = {}
    for k, zh in (terms.get("character_overrides") or {}).items():
        char_en_to_zh[norm_token(k)] = clean_cjk_name(zh)

    wp_en_to_zh: dict[str, str] = {}
    for k, zh in (terms.get("weapon_overrides") or {}).items():
        wp_en_to_zh[norm_token(k)] = clean_cjk_name(zh)

    set_en_to_zh: dict[str, str] = {}
    for k, zh in (terms.get("gear_sets") or {}).items():
        set_en_to_zh[norm_token(k)] = clean_cjk_name(zh)

    raw_pieces = (bwiki_gear or {}).get("pieces_by_name") or {}
    clean_pieces_by_name: dict[str, dict[str, Any]] = {}
    for gp in raw_pieces.values():
        if not isinstance(gp, dict):
            continue
        cleaned_name = _clean_bwiki_gear_piece_name(gp.get("name", ""), gp.get("set_name", ""))
        if not cleaned_name:
            continue
        gp_copy = dict(gp)
        gp_copy["name"] = cleaned_name
        clean_pieces_by_name[cleaned_name] = gp_copy

    return {
        "op_by_name": op_by_name,
        "wp_by_name": wp_by_name,
        "wp_by_fp": wp_by_fp,
        "gear_sets_by_name": (bwiki_gear or {}).get("sets_by_name") or {},
        "gear_pieces_by_name": clean_pieces_by_name,
        "char_en_to_zh": char_en_to_zh,
        "wp_en_to_zh": wp_en_to_zh,
        "set_en_to_zh": set_en_to_zh,
    }


def resolve_prydwen_slug(
    char_name: str,
    bwiki_op: dict[str, Any],
    prydwen_slugs: list[str],
    terms: dict[str, Any],
) -> str:
    """根据干员中文名在 Prydwen 目录匹配对应 slug。"""
    if not prydwen_slugs:
        return ""
    slug_set = set(prydwen_slugs)
    direct_slug = str((bwiki_op or {}).get("prydwen_slug") or "").strip()
    if direct_slug and direct_slug in slug_set:
        return direct_slug
    target = clean_cjk_name(char_name)
    for k, zh in (terms.get("character_overrides") or {}).items():
        if clean_cjk_name(zh) == target:
            cand = k.lower().replace(" ", "-")
            if cand in slug_set:
                return cand
    norm_slugs = {norm_token(s): s for s in prydwen_slugs}
    for k, zh in (terms.get("character_overrides") or {}).items():
        if clean_cjk_name(zh) == target and norm_token(k) in norm_slugs:
            return norm_slugs[norm_token(k)]
    return ""


def _resolve_weapon_zh(
    en_name: str,
    g_wp: dict[str, Any],
    dicts: dict[str, Any],
    terms: dict[str, Any],
) -> dict[str, Any]:
    """通过静态词典 + 结构指纹将 Prydwen 武器映射至 BWIKI 中文武器。"""
    wp_by_name: dict[str, dict[str, Any]] = dicts.get("wp_by_name") or {}
    wp_en_to_zh: dict[str, str] = dicts.get("wp_en_to_zh") or {}

    zh_name = wp_en_to_zh.get(norm_token(en_name), "")
    if zh_name and zh_name in wp_by_name:
        return wp_by_name[zh_name]

    # 结构指纹自动匹配兜底（适用于未来新增武器）
    if rar := _rarity((g_wp or {}).get("Rarity")):
        wtype_zh = (terms.get("weapon_types") or {}).get(str(g_wp.get("Type") or ""), "")
        s1_zh = translate_stat_expr(str(g_wp.get("Stat_1_Type") or ""), terms).replace("攻击力", "攻击")
        s2_zh = translate_stat_expr(str(g_wp.get("Stat_2_Type") or ""), terms).replace("攻击力", "攻击")
        s2_zh = s2_zh.replace("生命值", "生命")
        fp = (rar, wtype_zh, s1_zh, s2_zh)
        cands = (dicts.get("wp_by_fp") or {}).get(fp) or []
        if len(cands) == 1:
            return cands[0]

    return {"name": zh_name or en_name}


def _resolve_operator_info(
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
    b_op = (dicts.get("op_by_name") or {}).get(zh_name) or {}
    op_cls = b_op.get("op_class") or (terms.get("classes") or {}).get(str(g_char.get("class") or ""), "")
    elem = b_op.get("element") or (terms.get("elements") or {}).get(str(g_char.get("element") or ""), "")
    role = " · ".join(x for x in (op_cls, elem) if x) or "协同干员"
    avatar_url = b_op.get("icon_url") or str(g_char.get("smallImage") or "")
    return {
        "name": zh_name,
        "role": role,
        "avatar_url": avatar_url,
    }


def _asset_referer(url: str) -> str:
    if "prydwen.gg" in url:
        return "https://www.prydwen.gg/"
    for host in ("https://end.canmoe.com/", "https://endfield.wiki.gg/"):
        if url.startswith(host):
            return host
    return BWIKI_REFERER


def _prydwen_icon(kind: str, zh: str, terms: dict[str, Any]) -> str:
    field = {"class": "classes", "element": "elements", "weapon": "weapon_types"}[kind]
    key = next((k.lower() for k, v in terms.get(field, {}).items() if zh and v == zh), "")
    key = {"supporter": "support", "handcannon": "guns", "arts unit": "orbiter"}.get(key, key)
    return f"https://cdn.prydwen.gg/images/arknights-endfield/icons/{kind}_{key}.webp" if key else ""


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
            for attempt in range(2):
                try:
                    with opener.open(req, timeout=timeout) as resp:
                        raw = resp.read()
                    break
                except Exception as exc:
                    if attempt or not is_retryable_http_error(exc):
                        raise
                    time.sleep(1.5)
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


def _localize_asset(
    url: str,
    rel_path: str,
    game_paths: GameRuntimePaths | None,
    *,
    prefer_full: bool = False,
    proxy: str | None = None,
    url_manifest: dict[str, str] | None = None,
    failed_urls: set[str] | None = None,
    redownload_if_untracked: bool | None = None,
) -> str:
    if not url or game_paths is None:
        return ""
    primary, fallback = _upgrade_bwiki_thumb_url(url, prefer_full=prefer_full)
    dest = game_paths.data_dir / rel_path
    existing_ok = dest.is_file() and dest.stat().st_size > 0
    if failed_urls is not None and primary in failed_urls:
        return rel_path if existing_ok else ""
    manifest_path = game_paths.assets_dir / ".url_manifest.json"
    local_manifest = url_manifest if url_manifest is not None else load_url_manifest(manifest_path)
    if redownload_if_untracked is None:
        redownload_if_untracked = rel_path.endswith(("/portrait.png", "/stand.png"))
    need_download = should_redownload_asset(
        dest,
        primary,
        local_manifest,
        rel_path,
        redownload_if_untracked=redownload_if_untracked,
    )
    if not need_download and existing_ok:
        seed_url_manifest_entry(local_manifest, rel_path, primary)
        if url_manifest is None:
            save_url_manifest(manifest_path, local_manifest)
        return rel_path
    ok = _download_image_png(
        primary,
        dest,
        fallback_url=fallback if fallback != primary else "",
        referer=_asset_referer(primary),
        proxy=proxy,
        force=need_download,
    )
    if ok:
        update_url_manifest_entry(
            None if url_manifest is not None else manifest_path,
            local_manifest,
            rel_path,
            primary,
        )
        return rel_path
    if failed_urls is not None:
        failed_urls.add(primary)
    if existing_ok:
        return rel_path
    return ""


def _infer_material_rarity(name: str) -> int:
    for r, kws in _MATERIAL_RARITY_KEYWORDS:
        if any(k in (name or "") for k in kws):
            return r
    return 4


def _parse_pct_float(val: Any) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)", str(val or ""))
    return float(m.group(1)) if m else 0.0


_PRIMARY_GEAR_STATS = {"力量", "敏捷", "智识", "意志"}

_GEAR_VARIANT_SUFFIX = {"1": "壹型", "2": "贰型", "3": "叁型"}


def _parse_stat_num(val: Any) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)", str(val or ""))
    return round(float(m.group(1)), 2) if m else None


def _canonical_gear_stat_key(raw_label: str, terms: dict[str, Any]) -> str:
    """将 Prydwen 与 BWIKI 装备词条标签归一化为一致的结构指纹键。"""
    s = translate_stat_expr(str(raw_label or "").strip(), terms)
    if not s:
        return ""
    for primary in _PRIMARY_GEAR_STATS:
        if s == primary:
            return primary
    if "主能力" in s or "主属性" in s:
        return "主能力"
    if "副能力" in s or "副属性" in s:
        return "副能力"
    if "终结技" in s and "充能" in s:
        return "终结技充能"
    if "终结技" in s and "伤害" in s:
        return "终结技伤害"
    if "普通攻击" in s or "普攻" in s:
        return "普攻伤害"
    if "战技" in s:
        return "战技伤害"
    if "连携技" in s:
        return "连携技伤害"
    if "全技能" in s or "所有技能" in s:
        return "全技能伤害"
    if "失衡" in s:
        return "失衡效率" if "效率" in s else "失衡伤害"
    if "寒冷" in s or "电磁" in s:
        return "冰电伤害"
    if "灼热" in s or "自然" in s:
        return "火自然伤害"
    if "物理" in s:
        return "物理伤害"
    if "源石技艺" in s:
        return "源石技艺"
    if "法术" in s and "伤害" in s:
        return "法术伤害"
    if "治疗" in s:
        return "治疗效率"
    if "减免" in s:
        return "全伤害减免"
    if "暴击" in s:
        return "暴击率"
    if "攻击" in s:
        return "攻击力"
    if "生命" in s:
        return "生命值"
    return s


def _extract_bwiki_piece_fp(gp: dict[str, Any], terms: dict[str, Any]) -> tuple[int | None, dict[str, float]]:
    b_def = _parse_stat_num(gp.get("main_stat"))
    def_int = int(round(b_def)) if b_def is not None else None
    stats: dict[str, float] = {}
    for attr in gp.get("attrs") or []:
        parts = re.split(r"[：:]", str(attr or ""), maxsplit=1)
        if len(parts) != 2:
            continue
        k = _canonical_gear_stat_key(parts[0], terms)
        v = _parse_stat_num(parts[1])
        if k and v is not None:
            stats[k] = v
    return def_int, stats


def _extract_prydwen_piece_fp(pg: dict[str, Any], terms: dict[str, Any]) -> tuple[int | None, dict[str, float]]:
    p_def = _parse_stat_num(pg.get("Def"))
    def_int = int(round(p_def)) if p_def is not None else None
    stats: dict[str, float] = {}
    for idx in range(1, 5):
        k = _canonical_gear_stat_key(pg.get(f"Stat_{idx}_Type") or "", terms)
        v = _parse_stat_num(pg.get(f"Stat_{idx}"))
        if k and v is not None:
            stats[k] = v
    return def_int, stats


def _lookup_prydwen_gear_piece(
    piece_str: str,
    global_pieces_by_name: dict[str, dict[str, Any]] | None,
) -> dict[str, Any] | None:
    if not global_pieces_by_name:
        return None
    for cand in (
        norm_token(piece_str),
        norm_token(re.sub(r"\b0(?=\d)", "o", piece_str.lower()).replace("armour", "armor")),
    ):
        if cand and cand in global_pieces_by_name:
            return global_pieces_by_name[cand]
    return None


def _match_bwiki_gear_piece_by_fingerprint(
    piece_str: str,
    pg: dict[str, Any],
    g_pieces: dict[str, dict[str, Any]],
    set_en_to_zh: dict[str, str],
    terms: dict[str, Any],
) -> dict[str, Any] | None:
    if not isinstance(pg, dict) or not g_pieces:
        return None
    slot_map: dict[str, str] = terms.get("gear_slot_types") or {}
    slot_zh = slot_map.get(str(pg.get("Type") or "").strip(), "")
    set_zh = set_en_to_zh.get(norm_token(str(pg.get("Set") or "")), "")
    p_def, p_stats = _extract_prydwen_piece_fp(pg, terms)
    if not p_stats:
        return None

    m_var = re.search(r"\bT([123])$", piece_str.strip(), flags=re.I)
    p_var = _GEAR_VARIANT_SUFFIX.get(m_var.group(1), "") if m_var else ""

    best_gp: dict[str, Any] | None = None
    best_score = -10**9

    for gp in g_pieces.values():
        if not isinstance(gp, dict):
            continue
        if slot_zh and gp.get("slot") and gp.get("slot") != slot_zh:
            continue
        b_def, b_stats = _extract_bwiki_piece_fp(gp, terms)
        if p_def is not None and b_def is not None and p_def != b_def:
            continue

        score = 0
        for k, v in p_stats.items():
            if k in _PRIMARY_GEAR_STATS:
                if k in b_stats and abs(b_stats[k] - v) < 0.5:
                    score += 12
                else:
                    score -= 12
            else:
                if k in b_stats and abs(b_stats[k] - v) < 0.15:
                    score += 15
                elif k in b_stats:
                    score += 6
                elif any(bk not in _PRIMARY_GEAR_STATS and abs(bv - v) < 0.15 for bk, bv in b_stats.items()):
                    score += 5

        for bk in b_stats:
            if bk in _PRIMARY_GEAR_STATS and bk not in p_stats:
                score -= 6

        if set_zh:
            score += 15 if gp.get("set_name") == set_zh else -20

        gp_name = str(gp.get("name") or "")
        has_b_var = any(tag in gp_name for tag in _GEAR_VARIANT_SUFFIX.values())
        if p_var:
            score += 4 if p_var in gp_name else (-4 if has_b_var else 0)
        else:
            score += -4 if has_b_var else 2

        if score > best_score:
            best_score = score
            best_gp = gp

    if best_gp is None or best_score < 20:
        return None
    out = dict(best_gp)
    if not out.get("icon_url") and pg.get("image"):
        out["icon_url"] = str(pg.get("image") or "")
    return out


def _localize_gear_piece_name(
    raw_piece: str,
    dicts: dict[str, Any],
    terms: dict[str, Any],
    *,
    global_pieces_by_name: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """将 Prydwen 推荐散件英文名经结构指纹匹配、词典与安全中文兜底本地化。"""
    piece_str = str(raw_piece or "").strip()
    g_pieces = dicts.get("gear_pieces_by_name") or {}
    set_en_to_zh: dict[str, str] = dicts.get("set_en_to_zh") or {}
    slot_map: dict[str, str] = terms.get("gear_slot_types") or {}

    pg = _lookup_prydwen_gear_piece(piece_str, global_pieces_by_name)
    if pg is not None:
        fp_hit = _match_bwiki_gear_piece_by_fingerprint(piece_str, pg, g_pieces, set_en_to_zh, terms)
        if fp_hit is not None:
            return fp_hit

    # 匹配所属套装中文名（优先 Prydwen Set 字段，再扫描散件名称）
    matched_set = ""
    if pg and pg.get("Set"):
        matched_set = set_en_to_zh.get(norm_token(str(pg["Set"])), "")
    if not matched_set:
        norm_piece = norm_token(piece_str)
        for en_set, zh_set in sorted(set_en_to_zh.items(), key=lambda x: len(x[0]), reverse=True):
            if en_set and en_set in norm_piece:
                matched_set = zh_set
                break

    # 检测部位（优先 Prydwen Type 字段，再扫描关键词）
    slot_zh = slot_map.get(str((pg or {}).get("Type") or "").strip(), "")
    low = piece_str.lower()
    if not slot_zh:
        if any(k in low for k in ("armor", "armour", "heavy", "light", "suit", "coat", "plate", "plating", "cuirass", "vest", "overalls", "poncho")):
            slot_zh = "护甲"
        elif any(k in low for k in ("glove", "gauntlet", "fist", "hand", "sleeve", "bracer", "ppe")):
            slot_zh = "护手"
        elif any(k in low for k in ("calibrator", "chip", "kit", "lamp", "radar", "badge", "ring", "slab", "charm", "sensor", "seal", "tag", "tube", "torch", "knife", "mask", "comm", "figurine", "armband", "core", "stabilizer", "flint")):
            slot_zh = "配件"
        else:
            for en_s, zh_s in slot_map.items():
                if en_s.lower() in low:
                    slot_zh = zh_s
                    break

    if matched_set:
        for gp in g_pieces.values():
            if gp.get("set_name") == matched_set and (not slot_zh or gp.get("slot") == slot_zh):
                out = dict(gp)
                if not out.get("icon_url") and pg and pg.get("image"):
                    out["icon_url"] = str(pg.get("image") or "")
                return out

    display = f"{matched_set}{slot_zh or '组件'}" if matched_set else (f"{slot_zh}散件" if slot_zh else "推荐散件")
    return {
        "name": display,
        "slot": slot_zh or "装备",
        "set_name": matched_set,
        "icon_url": str((pg or {}).get("image") or ""),
    }


def _skill_ranks(orders: list[dict[str, Any]], names: dict[str, str]) -> tuple[dict[str, int], str]:
    """保留来源的等号和同档关系。未列出的技能只展示资料，不推算目标等级。"""
    raw = next((o["Order"] for o in orders if isinstance(o, dict) and o.get("Order")), "")
    parts = re.split(r"\s*(>=|>|=|≥)\s*", clean_html_text(raw).strip())
    ranks: dict[str, int] = {}
    labels = []
    rank = 1
    for idx, part in enumerate(parts):
        if idx % 2:
            if part != "=":
                rank += 1
            labels.append("≥" if part == ">=" else part)
        elif part in names and part not in ranks:
            ranks[part] = rank
            labels.append(names[part])
        else:
            return {}, ""
    return ranks, " ".join(labels)


def _potential_comparison(calcs: dict[str, Any], nodes: list[dict[str, Any]]) -> str:
    """同一算例的零潜基线，不能混用个人、队伍两种口径，也不据此生成抽取建议。"""
    for scope, label in (("team", "队伍"), ("solo", "个人")):
        values = [_parse_pct_float(calcs.get(f"Pot_{n}_{scope}")) for n in range(1, 6)]
        if all(v > 0 for v in values):
            for node, value in zip(nodes, values):
                node["gain_text"] = f"{value - 100:+.1f}%"
            return f"各潜能的百分比表示同一算例下，{label}伤害相对零潜的变化。"
    return ""


def assemble_endfield_character(
    catalog_op: dict[str, Any],
    bwiki_detail: dict[str, Any] | None,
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
    """零 Token 合并 Layer A (BWIKI) + Layer B (Prydwen) 数据为终末地标准 JSON 与 KB Markdown。"""
    bwiki_detail = bwiki_detail if isinstance(bwiki_detail, dict) else {}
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
        prefer_full: bool = False,
        redownload_if_untracked: bool | None = None,
    ) -> None:
        if not raw_url or game_paths is None:
            target[field_key] = ""
            return
        primary, fallback = _upgrade_bwiki_thumb_url(raw_url, prefer_full=prefer_full)
        if fallback and fallback != primary:
            fallback_urls[primary] = fallback
        localizer.bind(
            target,
            field_key,
            primary,
            rel_path,
            redownload_if_untracked=redownload_if_untracked,
        )

    char_name = clean_cjk_name(catalog_op.get("name") or bwiki_detail.get("name") or "")
    if bwiki_detail.get("name") and clean_cjk_name(bwiki_detail["name"]) != char_name:
        raise ValueError("终末地干员资料与目录名称不一致")
    sname = re.sub(r'[\\/:*?"<>|]+', "_", char_name).strip()
    p_char = prydwen_data.get("character")
    if not isinstance(p_char, dict):
        p_char = {}

    rarity = _rarity(bwiki_detail.get("rarity"), catalog_op.get("rarity"), p_char.get("rarity"))
    element = bwiki_detail.get("element") or catalog_op.get("element") or ""
    if not element and p_char.get("element"):
        element = (terms.get("elements") or {}).get(str(p_char["element"]), str(p_char["element"]))
    element_key = (terms.get("element_key_map") or {}).get(element, "")

    op_class = bwiki_detail.get("op_class") or catalog_op.get("op_class") or ""
    if not op_class and p_char.get("class"):
        op_class = (terms.get("classes") or {}).get(str(p_char["class"]), str(p_char["class"]))

    weapon_type = bwiki_detail.get("weapon_type") or catalog_op.get("weapon_type") or ""
    if not weapon_type and p_char.get("weaponType"):
        weapon_type = (terms.get("weapon_types") or {}).get(str(p_char["weaponType"]), str(p_char["weaponType"]))

    p_stats = p_char.get("stats") if isinstance(p_char.get("stats"), dict) else {}
    stats = terms.get("stats") or {}
    faction = bwiki_detail.get("faction") or catalog_op.get("faction") or ""
    main_stat = bwiki_detail.get("main_stat") or catalog_op.get("main_stat") or stats.get(p_stats.get("main_stat"), "")
    sub_stat = bwiki_detail.get("sub_stat") or catalog_op.get("sub_stat") or stats.get(p_stats.get("sub_stat"), "")
    release_date = bwiki_detail.get("release_date") or str(p_char.get("patchRelease") or "")
    en_name = str(p_char.get("name") or "").upper()
    if not en_name:
        for k, zh in (terms.get("character_overrides") or {}).items():
            if clean_cjk_name(zh) == char_name and " " in k or (k[:1].isupper() and clean_cjk_name(zh) == char_name):
                en_name = k.upper()
                break

    # 定位标签不要重复上方徽章。
    role_tags: list[str] = []
    for tr in prydwen_data.get("tierRatings") or []:
        if not isinstance(tr, dict):
            continue
        cat = str(tr.get("category") or "").strip()
        zh_cat = (terms.get("categories") or {}).get(cat)
        if zh_cat and zh_cat not in role_tags:
            role_tags.append(zh_cat)
    for t in [*(catalog_op.get("tags") or []), *(bwiki_detail.get("tags") or [])]:
        if t and t not in role_tags and t not in (op_class, element, weapon_type):
            role_tags.append(t)
    role_tags = role_tags[:4]

    role_comment = bwiki_detail.get("role_comment") or ""

    # 图片资产本地化（统一收集，末尾并发下载）
    imgs = bwiki_detail.get("images") or {}
    alt_map: dict[str, str] = imgs.get("alt_map") or {}
    item_icons: dict[str, str] = imgs.get("item_icons") or {}

    # 整身立绘优先于头像。CEP 提供高清透明图，缺页或解码失败时保留 Prydwen 原图回退。
    prydwen_portrait = str(p_char.get("fullImageUrl") or "")
    portrait_url = imgs.get("portrait_url") or imgs.get("cep_portrait_url") or prydwen_portrait
    avatar_url = catalog_op.get("icon_url") or str(p_char.get("thumbnailUrl") or "") or portrait_url

    char_assets: dict[str, Any] = {}
    _bind_asset(char_assets, "portrait_local", portrait_url, f"assets/chars/{sname}/portrait.png", prefer_full=True)
    _bind_asset(char_assets, "avatar_local", avatar_url, f"assets/chars/{sname}/avatar.png")

    for kind, field, label, prefix in (
        ("element", "element_icon_local", element, "elem"),
        ("class", "class_icon_local", op_class, "class"),
        ("weapon", "weapon_type_icon_local", weapon_type, "weapon_type"),
    ):
        digest = hashlib.md5(label.encode("utf-8")).hexdigest()[:8]
        url = alt_map.get(label) or _prydwen_icon(kind, label, terms)
        _bind_asset(char_assets, field, url, f"assets/shared/{prefix}_{digest}.png", prefer_full=True)

    # 1/3/5 潜的专属插图与通用阶数标记分开保存，缺少专属图时绝不复制另一节点。
    potentials: list[dict[str, Any]] = []
    by_idx = {p["node_num"]: p for p in bwiki_detail.get("potentials") or [] if p.get("node_num")}
    for idx in range(1, 6):
        src = by_idx.get(idx, {})
        title = src.get("title") or ""
        if not title or title == f"潜能 {idx}" or re.fullmatch(r"[?？]+", title):
            continue
        node: dict[str, Any] = {
            "node": f"{idx}潜", "node_num": idx, "title": title,
            "summary": src.get("summary") or "", "recommended": False,
        }
        _bind_asset(node, "icon_local", src.get("image_url", ""), f"assets/chars/{sname}/potential_{idx}.png")
        _bind_asset(
            node, "stage_icon_local", f"https://endfield.wiki.gg/images/Potential_{idx}.png",
            f"assets/shared/potential_{idx}.png",
        )
        potentials.append(node)
    calcs = prydwen_data.get("dupeCalcs")
    potential_summary = _potential_comparison(calcs, potentials) if isinstance(calcs, dict) and len(potentials) == 5 else ""
    pending_fifth = bwiki_detail.get("cep_pending_potential") == 5 and len(potentials) == 4
    if pending_fifth:
        potential_summary = "图鉴暂未公开管理员第 5 潜的名称与效果，以下列出已公开的 4 项。"

    # 推荐武器与基质词条方向
    global_weapons_by_name = {
        norm_token(w.get("Name") or ""): w
        for w in (prydwen_data.get("global_weapons") or [])
        if isinstance(w, dict)
    }
    weapon_items: list[dict[str, Any]] = []
    # 保留原推荐顺序。同一武器在同一用法下有多个潜能档时优先展示零潜。
    weapon_records: dict[str, dict[str, Any]] = {}
    for wr in prydwen_data.get("weaponRecs") or []:
        if not isinstance(wr, dict) or not wr.get("Weapon"):
            continue
        key = norm_token(wr["Weapon"])
        previous = weapon_records.get(key)
        if not previous or (wr.get("Archetype") == previous.get("Archetype") and str(wr.get("Dupes")) == "0"):
            weapon_records[key] = wr
    first_weapon_stats: list[str] = []
    essence_guide = ""

    for idx, wr in enumerate(weapon_records.values()):
        en_wp = str(wr.get("Weapon") or "").strip()
        g_wp = global_weapons_by_name.get(norm_token(en_wp)) or {}
        bw_wp = _resolve_weapon_zh(en_wp, g_wp, dicts, terms)
        zh_wp = bw_wp.get("name") or en_wp
        w_rar = _rarity(bw_wp.get("rarity"), g_wp.get("Rarity"))
        solo = _parse_pct_float(wr.get("Percentage_top"))
        team = _parse_pct_float(wr.get("Percentage_bottom"))

        arch_en = str(wr.get("Archetype") or "Default").strip()
        arch_zh = (terms.get("archetypes") or {}).get(arch_en, "")
        tier_label = "首推武器" if idx == 0 else "备选武器"
        if w_rar:
            tier_label += f" · {w_rar}★"
        if str(wr.get("Dupes")).isdigit():
            tier_label += f" · {wr['Dupes']}潜"

        s1_zh = _strip_bwiki_stat_tier(bw_wp.get("stat1", "")) or translate_stat_expr(g_wp.get("Stat_1_Type", ""), terms)
        s2_zh = _strip_bwiki_stat_tier(bw_wp.get("stat2", "")) or translate_stat_expr(g_wp.get("Stat_2_Type", ""), terms)
        s3_zh = bw_wp.get("stat3") or ""
        ess_p = bw_wp.get("essence_prefix") or ""
        if idx == 0:
            first_weapon_stats = [x for x in (s1_zh, s2_zh) if x]
            essence = [x for x in (s1_zh, s2_zh, ess_p) if x]
            if essence:
                essence_guide = f"{zh_wp}的基质词条参考 · " + " · ".join(essence)

        atk_90 = str(g_wp.get("ATK") or "")
        main_stat_txt = " / ".join(x for x in (s1_zh, s2_zh) if x)
        note_parts = []
        if arch_zh and arch_zh != "通用推荐":
            note_parts.append(arch_zh)
        if s3_zh:
            note_parts.append(f"基质词条 {s3_zh}")
        if solo:
            note_parts.append(f"个人测算 {solo:.1f}%")
        if team:
            note_parts.append(f"队伍测算 {team:.1f}%")

        w_hash = hashlib.md5(zh_wp.encode("utf-8")).hexdigest()[:8]
        w_item: dict[str, Any] = {
            "name": zh_wp,
            "rarity": w_rar,
            "tier": tier_label,
            "atk_90": atk_90,
            "main_stat": main_stat_txt,
            "note": " · ".join(note_parts),
            "icon_local": "",
        }
        _bind_asset(
            w_item,
            "icon_local",
            bw_wp.get("icon_url") or str(g_wp.get("image") or ""),
            f"assets/shared/weapon_{w_hash}.png",
        )
        weapon_items.append(w_item)
        if len(weapon_items) >= 4:
            break

    order_text = " > ".join(w["name"] for w in weapon_items[:3])

    # 技能图标以干员与固定技能槽定位，简中名仅用于和 BWIKI 图片对应。
    skill_name_map: dict[str, str] = terms.get("skills") or {}
    bw_skill_titles = bwiki_detail.get("skills_by_slot") or {}
    ranks, skill_prio_text = _skill_ranks(prydwen_data.get("skillOrders") or [], skill_name_map)
    skill_priority: list[dict[str, Any]] = []
    for slot in dict.fromkeys([*ranks, *skill_name_map]):
        label = skill_name_map[slot]
        title = bw_skill_titles.get(slot) or ""
        if title == label:
            title = ""
        if not title and slot not in ranks:
            continue
        skill = {
            "slot": label, "name": title, "rank": ranks.get(slot, 0), "level_target": "",
        }
        file_key = slot.lower().replace(" ", "_")
        icon = alt_map.get(title) or imgs.get("skill_icons", {}).get(slot, "")
        _bind_asset(skill, "icon_local", icon, f"assets/chars/{sname}/skill_{file_key}.png", prefer_full=True)
        skill_priority.append(skill)

    # 满级参考面板（优先 Prydwen endgameItems，否则回退 character.stats Lv.90 基础面板）
    grad_items: list[dict[str, Any]] = []
    for idx, eg in enumerate(prydwen_data.get("endgameItems") or []):
        if not isinstance(eg, dict):
            continue
        zh_lbl = translate_stat_expr(eg.get("label", ""), terms)
        val_txt = str(eg.get("value") or "").strip()
        if zh_lbl and val_txt:
            grad_items.append({"label": zh_lbl, "value": val_txt, "sub": "实战毕业参考", "highlight": idx < 2})
        if len(grad_items) >= 4:
            break

    if not grad_items and p_stats:
        stat_key_map = {"Strength": "str_max", "Agility": "agi_max", "Intellect": "int_max", "Will": "will_max"}
        ms_en = str(p_stats.get("main_stat") or "")
        ss_en = str(p_stats.get("sub_stat") or "")
        ms_zh = main_stat or translate_stat_expr(ms_en, terms)
        ss_zh = sub_stat or translate_stat_expr(ss_en, terms)
        ms_val = p_stats.get(stat_key_map.get(ms_en, ""), "")
        ss_val = p_stats.get(stat_key_map.get(ss_en, ""), "")
        if ms_zh and ms_val:
            grad_items.append({"label": f"主能力 · {ms_zh}", "value": str(ms_val), "sub": "Lv.90 基础属性", "highlight": True})
        if p_stats.get("atk_max"):
            grad_items.append({"label": "Lv.90 基础攻击", "value": str(p_stats["atk_max"]), "sub": "不含武器与装备", "highlight": True})
        if ss_zh and ss_val:
            grad_items.append({"label": f"副能力 · {ss_zh}", "value": str(ss_val), "sub": "Lv.90 基础属性", "highlight": False})
        if p_stats.get("hp_max"):
            grad_items.append({"label": "Lv.90 基础生命", "value": str(p_stats["hp_max"]), "sub": "不含武器与装备", "highlight": False})

    # 装备套装与散件推荐
    gear_sets_by_name: dict[str, dict[str, Any]] = dicts.get("gear_sets_by_name") or {}
    set_en_to_zh: dict[str, str] = dicts.get("set_en_to_zh") or {}
    global_pieces_by_name: dict[str, dict[str, Any]] = {}
    for p in prydwen_data.get("global_gear_pieces") or []:
        if not isinstance(p, dict) or not p.get("Name"):
            continue
        p_name_raw = str(p["Name"])
        global_pieces_by_name[norm_token(p_name_raw)] = p
        norm_alt = norm_token(re.sub(r"\b0(?=\d)", "o", p_name_raw.lower()).replace("armour", "armor"))
        if norm_alt:
            global_pieces_by_name.setdefault(norm_alt, p)

    gear_sets: list[dict[str, Any]] = []
    gear_pieces: list[dict[str, Any]] = []
    first_gear_stats: list[str] = []
    seen_sets: set[str] = set()
    seen_pieces: set[str] = set()

    for idx, gr in enumerate(prydwen_data.get("gearSetRecs") or []):
        if not isinstance(gr, dict):
            continue
        en_set = str(gr.get("Set") or "").strip()
        is_none_set = not en_set or en_set.lower() in ("none", "no set", "rainbow", "n/a", "-")
        zh_set = "" if is_none_set else set_en_to_zh.get(norm_token(en_set), en_set)

        # 先通过结构指纹本地化本推荐组的具体装备散件，并反向补全未知套装中文名
        raw_gear_list = str(gr.get("Gear") or "")
        gear_tokens = [x.strip() for x in raw_gear_list.split(",") if x.strip()]
        if idx == 0:
            for token in gear_tokens:
                piece = _lookup_prydwen_gear_piece(token, global_pieces_by_name) or {}
                for pos in range(1, 5):
                    stat = translate_stat_expr(piece.get(f"Stat_{pos}_Type", ""), terms)
                    if has_cjk(stat):
                        first_gear_stats.append(stat)
        piece_infos = [
            _localize_gear_piece_name(
                p_tok,
                dicts,
                terms,
                global_pieces_by_name=global_pieces_by_name,
            )
            for p_tok in gear_tokens
        ]
        if not is_none_set and not has_cjk(zh_set):
            en_set_norm = norm_token(en_set)
            same_set_counts: dict[str, int] = {}
            any_set_counts: dict[str, int] = {}
            for p_tok, p_info in zip(gear_tokens, piece_infos):
                cand_set = str(p_info.get("set_name") or "").strip()
                if not cand_set or not has_cjk(cand_set):
                    continue
                any_set_counts[cand_set] = any_set_counts.get(cand_set, 0) + 1
                pg_meta = _lookup_prydwen_gear_piece(p_tok, global_pieces_by_name)
                if pg_meta and norm_token(str(pg_meta.get("Set") or "")) == en_set_norm:
                    same_set_counts[cand_set] = same_set_counts.get(cand_set, 0) + 1
            chosen_counts = same_set_counts or any_set_counts
            if chosen_counts:
                zh_set = max(chosen_counts.items(), key=lambda kv: kv[1])[0]

        if not is_none_set and norm_token(en_set) not in seen_sets and len(gear_sets) < 2:
            seen_sets.add(norm_token(en_set))
            bw_set = gear_sets_by_name.get(zh_set) or {}
            eff_zh = bw_set.get("three_pc") or ""
            if len(eff_zh) > 95:
                eff_zh = eff_zh[:93] + "…"
            s_hash = hashlib.md5(zh_set.encode("utf-8")).hexdigest()[:8]
            perc_team = _parse_pct_float(gr.get("Perc_team") or gr.get("Perc_solo"))
            tag_txt = (
                f"3件套首选 · {perc_team:.0f}%"
                if len(gear_sets) == 0 and perc_team
                else ("3件套首选" if len(gear_sets) == 0 else "备选套装")
            )
            gs_item: dict[str, Any] = {
                "name": zh_set,
                "tag": tag_txt,
                "three_pc": eff_zh or "匹配干员核心输出/辅助循环的 3 件套方案。",
                "icon_local": "",
            }
            _bind_asset(
                gs_item,
                "icon_local",
                bw_set.get("icon_url", ""),
                f"assets/shared/gearset_{s_hash}.png",
            )
            gear_sets.append(gs_item)

        for p_info in piece_infos:
            p_name = p_info["name"]
            if not p_name or p_name in seen_pieces or len(gear_pieces) >= 4:
                continue
            seen_pieces.add(p_name)
            p_hash = hashlib.md5(p_name.encode("utf-8")).hexdigest()[:8]
            gp_item: dict[str, Any] = {
                "name": p_name,
                "slot": p_info.get("slot") or "装备",
                "set_name": p_info.get("set_name") or zh_set or "散件",
                "icon_local": "",
            }
            _bind_asset(
                gp_item,
                "icon_local",
                p_info.get("icon_url", ""),
                f"assets/shared/gearpiece_{p_hash}.png",
            )
            gear_pieces.append(gp_item)

    # 仅陈列首选方案实际出现的词条，不将备选武器的属性拼成培养顺序。
    stat_focus = list(dict.fromkeys(first_weapon_stats + first_gear_stats)) if gear_sets or gear_pieces else []

    # 4 人连携配队
    global_chars_by_slug = {
        str(c.get("slug") or ""): c
        for c in (prydwen_data.get("global_characters") or [])
        if isinstance(c, dict)
    }
    team_items: list[dict[str, Any]] = []
    seen_team_keys: set[tuple[str, ...]] = set()

    def _add_team(member_entries: list[tuple[str, str]], tag: str, note: str) -> None:
        resolved_members: list[dict[str, Any]] = []
        for slug_or_name, wp_en in member_entries:
            if not slug_or_name:
                continue
            info = _resolve_operator_info(slug_or_name, dicts, global_chars_by_slug, terms)
            m_sname = re.sub(r'[\\/:*?"<>|]+', "_", info["name"]).strip()
            wp_zh = ""
            if wp_en:
                mapped_wp = (dicts.get("wp_en_to_zh") or {}).get(norm_token(wp_en), "")
                if mapped_wp and has_cjk(mapped_wp):
                    wp_zh = mapped_wp
                elif has_cjk(wp_en):
                    wp_zh = wp_en
            m_entry: dict[str, Any] = {
                "name": info["name"],
                "role": info["role"],
                "weapon": wp_zh,
                "avatar_local": "",
            }
            _bind_asset(m_entry, "avatar_local", info["avatar_url"], f"assets/chars/{m_sname}/avatar.png")
            resolved_members.append(m_entry)

        # 当前干员置于首位，严格保留最多 4 名队友
        resolved_members.sort(key=lambda m: 0 if m["name"] == char_name else 1)
        resolved_members = resolved_members[:4]
        if len(resolved_members) < 2:
            return
        t_key = tuple(sorted(m["name"] for m in resolved_members))
        if t_key in seen_team_keys:
            return
        seen_team_keys.add(t_key)

        wp_hint = " / ".join(f"{m['name']}({m['weapon']})" for m in resolved_members if m.get("weapon"))
        team_items.append(
            {
                "name": " · ".join(m["name"] for m in resolved_members),
                "tag": tag,
                "members": resolved_members,
                "note": note,
                "weapon_hint": wp_hint,
            }
        )

    for idx, t in enumerate(prydwen_data.get("teams") or [], start=1):
        if not isinstance(t, dict):
            continue
        members = [
            (str(t.get(f"Member_{i}_Name") or ""), str(t.get(f"Member_{i}_Weapon") or ""))
            for i in range(1, 5)
            if t.get(f"Member_{i}_Name")
        ]
        raw_title = str(t.get("Name") or "").strip()
        tag = raw_title if (raw_title and has_cjk(raw_title)) else ("主力配队" if idx == 1 else f"推荐配队 #{idx}")
        raw_note = clean_html_text(t.get("Writeup") or "").replace("\n", " ")
        note = raw_note if has_cjk(raw_note) else ""
        if len(note) > 85:
            note = note[:83] + "…"
        _add_team(members, tag, note)
        if len(team_items) >= 4:
            break

    # 若 teams 为空，优先用 teamSetup，其次用 synergies 组合成 4 人协同编队（如佩丽卡）
    if not team_items and isinstance(prydwen_data.get("teamSetup"), dict) and prydwen_data["teamSetup"]:
        ts = prydwen_data["teamSetup"]
        members = [
            (str(ts.get(f"Member_{i}_Name") or ""), str(ts.get(f"Member_{i}_Weapon") or ""))
            for i in range(1, 5)
            if ts.get(f"Member_{i}_Name")
        ]
        _add_team(members, "实战轴配队", "")

    if not team_items and prydwen_data.get("synergies"):
        syn_slugs = [
            str(s.get("Synergy") or "").strip()
            for s in prydwen_data["synergies"]
            if isinstance(s, dict) and s.get("Synergy")
        ]
        if syn_slugs:
            mates = [(char_name, "")] + [(s, "") for s in syn_slugs[:3]]
            _add_team(mates, "协同参考", "按协同角色列表组合。")

    # 数量来自完整的升阶表。仅有 BWIKI 素材名时保留原用途，不显示虚构数量。
    counts = bwiki_detail.get("material_counts") or {}
    material_rarities = bwiki_detail.get("material_rarities") or {}
    elite_labels = {name: "精英化" for name in bwiki_detail.get("elite_mats") or []}
    mastery_labels: dict[str, str] = {}
    for usage, names in bwiki_detail.get("mastery_sources") or []:
        for name in names:
            mastery_labels.setdefault(name, usage)
            if mastery_labels[name] != usage:
                mastery_labels[name] = "技能专精"

    def _group(key: str, tag: str, fallback: dict[str, str]) -> list[dict[str, Any]]:
        amounts = counts.get(key) or {}
        items = []
        for name in amounts or fallback:
            item = {
                "name": name, "count": amounts.get(name, 0), "tag": tag if amounts else fallback[name],
                "rarity": material_rarities.get(name) or _infer_material_rarity(name),
            }
            digest = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
            _bind_asset(item, "icon_local", item_icons.get(name, ""), f"assets/shared/mat_{digest}.png")
            items.append(item)
        return sorted(items, key=lambda m: (m["name"] == "折金票", -m["rarity"]))

    materials = {
        "elite_materials": _group("elite_materials", "精英化", elite_labels),
        "skill_materials": _group("skill_materials", "技能升级", {}),
        "mastery_materials": _group("mastery_materials", "技能专精", mastery_labels),
    }
    materials["summary_note"] = (
        "精英化按 4 次突破合计，升级和专精各按 4 项技能合计，不含角色经验、天赋和能力节点。"
        if all(counts.get(k) for k in materials) else "无数量的材料仅列用途，不计入合计。"
    )

    localizer.flush(save_manifest=(url_manifest is None))
    if game_paths and not char_assets.get("portrait_local") and prydwen_portrait and prydwen_portrait != portrait_url:
        # 回退图用自己的 URL 指纹，确保下次同步能重试高清源。
        _bind_asset(char_assets, "portrait_local", prydwen_portrait, f"assets/chars/{sname}/portrait.png")
        localizer.flush(save_manifest=(url_manifest is None))

    profile_sources = list(bwiki_detail.get("profile_sources") or (["BWIKI"] if bwiki_detail else []))
    if prydwen_data:
        profile_sources.append("PRYDWEN")
    if any(node.get("stage_icon_local") for node in potentials):
        profile_sources.append("WIKI.GG")
    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    card_json: dict[str, Any] = {
        "meta": {
            "game_id": "endfield",
            "entry_id": str(catalog_op.get("entry_id") or char_name),
            "catalog_update_at": catalog_update_at or catalog_op.get("update_at") or "",
            "template_hash": template_hash,
            "schema_version": SCHEMA_VERSION,
            "profile_name": char_name,
            "profile_sources": profile_sources,
            "operator_id": bwiki_detail.get("operator_id") or "",
            **({"cep_pending_potential": 5} if pending_fifth else {}),
            "fetched_at": fetched_at,
        },
        "character": {
            "name": char_name,
            "en_name": en_name,
            "title": " · ".join(x for x in (faction, f"主{main_stat}/副{sub_stat}" if main_stat and sub_stat else "") if x),
            "version": release_date,
            "rarity": rarity,
            "element": element,
            "element_key": element_key,
            "op_class": op_class,
            "weapon_type": weapon_type,
            "faction": faction,
            "main_stat": main_stat,
            "sub_stat": sub_stat,
            "role_tags": role_tags,
            "role_comment": role_comment,
            "portrait_local": char_assets.get("portrait_local", ""),
            "avatar_local": char_assets.get("avatar_local", ""),
            "element_icon_local": char_assets.get("element_icon_local", ""),
            "class_icon_local": char_assets.get("class_icon_local", ""),
            "weapon_type_icon_local": char_assets.get("weapon_type_icon_local", ""),
            "potentials": potentials,
            "potential_summary": potential_summary,
        },
        "weapons": {
            "order_text": order_text,
            "essence_guide": essence_guide,
            "items": weapon_items,
        },
        "skills": {
            "priority_text": skill_prio_text,
            "priority": skill_priority,
            "talents": bwiki_detail.get("talents") or [],
            "combo_trigger": bwiki_detail.get("combo_trigger") or "",
        },
        "graduation_stats": {
            "note": "展示 90 级满突破基础面板与推荐主副能力方向。",
            "items": grad_items,
        },
        "gear": {
            "sets": gear_sets,
            "pieces": gear_pieces,
            "stat_focus": stat_focus,
            "note": "装备推荐按 3 件同套组触发核心效果并搭配最佳散件属性。",
        },
        "teams": {
            "general_note": "",
            "items": team_items,
        },
        "materials": materials,
    }

    quality_issues = evaluate_card_quality("endfield", card_json)
    card_json["meta"]["quality_issues"] = quality_issues
    card_json["meta"]["degraded"] = bool(quality_issues)

    kb_md = build_endfield_kb_markdown(card_json)
    return card_json, kb_md


def build_endfield_kb_markdown(card_json: dict[str, Any]) -> str:
    """生成可供知识库检索的终末地干员攻略 Markdown。"""
    ch = card_json.get("character") or {}
    wp = card_json.get("weapons") or {}
    sk = card_json.get("skills") or {}
    gr = card_json.get("gear") or {}
    tm = card_json.get("teams") or {}

    lines = [
        f"# {ch.get('name', '')}（明日方舟：终末地干员一图流）",
        "",
        *([f"- **稀有度**：{ch['rarity']}★"] if ch.get("rarity") else []),
        f"- **属性**：{ch.get('element', '')}",
        f"- **职业 / 武器**：{ch.get('op_class', '')} / {ch.get('weapon_type', '')}",
        f"- **阵营**：{ch.get('faction', '')}",
        f"- **主/副能力**：{ch.get('main_stat', '')} / {ch.get('sub_stat', '')}",
        "",
        "## 干员潜能",
        ch.get("potential_summary", ""),
    ]
    for p in ch.get("potentials") or []:
        rec = "【推荐】" if p.get("recommended") else ""
        gain = f"（{p['gain_text']}）" if p.get("gain_text") else ""
        lines.append(f"- **{p.get('node')} · {p.get('title')}**{rec}{gain}：{p.get('summary', '')}")

    lines.extend(["", "## 武器与基质推荐", f"- 推荐顺序：{wp.get('order_text', '')}", f"- {wp.get('essence_guide', '')}"])
    for w in wp.get("items") or []:
        lines.append(f"- **{w.get('name')}**（{w.get('tier', '')}）：{w.get('main_stat', '')} | {w.get('note', '')}")

    lines.extend(["", "## 技能与天赋", f"- 加点优先级：{sk.get('priority_text', '')}"])
    for skill in sk.get("priority") or []:
        if skill.get("name") and skill["name"] != skill.get("slot"):
            lines.append(f"- {skill['slot']} · {skill['name']}")
    if sk.get("combo_trigger"):
        lines.append(f"- 连携触发：{sk.get('combo_trigger')}")
    for tl in sk.get("talents") or []:
        lines.append(f"- 天赋 **{tl.get('name')}**：{tl.get('summary', '')}")

    lines.extend(["", "## 装备套装与词条"])
    for gs in gr.get("sets") or []:
        lines.append(f"- **{gs.get('name')}**（{gs.get('tag', '')}）：{gs.get('three_pc', '')}")
    if gr.get("stat_focus"):
        lines.append("- 首选装备与武器词条：" + " · ".join(gr["stat_focus"]))

    lines.extend(["", "## 4 人连携配队"])
    for t in tm.get("items") or []:
        lines.append(f"- **{t.get('name')}**（{t.get('tag', '')}）：{t.get('note', '')}")

    materials = card_json.get("materials") or {}
    for key, label in (
        ("elite_materials", "精英化材料"), ("skill_materials", "四项技能升级材料（1 → 9 级）"),
        ("mastery_materials", "专精材料"),
    ):
        if materials.get(key):
            lines.extend(["", f"## {label}"])
            for m in materials[key]:
                detail = f"×{m['count']}" if m.get("count") else m.get("tag", "")
                lines.append(f"- {m['name']} {detail}".rstrip())

    return "\n".join(lines).strip() + "\n"
