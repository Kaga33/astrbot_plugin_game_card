"""《绝区零》三层零 Token 混合数据源采集、中英词典映射与标准化拼装（零 AstrBot 依赖）。"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from functools import lru_cache
from html import unescape
from http.client import HTTPException
from pathlib import Path
from typing import Any

from ...aliases import AliasResolver, safe_filename
from ...material_steps import attach_steps, counts
from ...bwiki import is_bwiki_retryable_error, wait_bwiki_slot
from ...dict_cache import (
    AssetLocalizer,
    compute_url_hash,
    first_asset_url,
    is_retryable_http_error,
    load_cached_dict,
    resolve_rsc_value,
    save_cached_dict,
    trim_transparent_image,
)
from ...paths import GameRuntimePaths
from ...quality import detect_english_leak, evaluate_card_quality, has_cjk, has_profile_mismatch

OBC_CATALOG_URL = (
    "https://act-api-takumi-static.mihoyo.com/common/blackboard/zzz_wiki/v1/home/content/list"
    "?app_sn=zzz_wiki&channel_id=2"
)
OBC_DETAIL_URL = "https://act-api-takumi-static.mihoyo.com/hoyowiki/zzz/wapi/entry_page"
HOYOWIKI_LIST_URL = "https://sg-wiki-api.hoyolab.com/hoyowiki/zzz/wapi/get_entry_page_list"
HOYOWIKI_DETAIL_URL = "https://sg-wiki-api-static.hoyolab.com/hoyowiki/zzz/wapi/entry_page"
BWIKI_API_URL = "https://wiki.biligame.com/zzz/api.php"
PRYDWEN_CHARS_URL = "https://www.prydwen.gg/zenless/characters/"
PRYDWEN_CHAR_URL = "https://www.prydwen.gg/zenless/characters/{slug}"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SCHEMA_VERSION = 3
I18N_TERMS_PATH = Path(__file__).resolve().parent / "i18n_terms.json"

_PERCENT_STATS = frozenset(
    {
        "Attack",
        "Attack%",
        "ATK",
        "ATK%",
        "Crit Rate",
        "Crit Rate%",
        "CRIT Rate",
        "CRIT Rate%",
        "Crit DMG",
        "Crit DMG%",
        "Crit Damage",
        "Crit Damage%",
        "CRIT DMG",
        "CRIT DMG%",
        "CRIT Damage",
        "CRIT Damage%",
        "HP",
        "HP%",
        "Defense",
        "Defence",
        "DEF",
        "DEF%",
        "PEN Ratio",
        "PEN Ratio%",
        "Energy Regen",
        "Energy Regen%",
        "Impact",
        "Impact%",
        "Physical DMG",
        "Fire DMG",
        "Ice DMG",
        "Electric DMG",
        "Ether DMG",
        "Wind DMG",
        "Frost DMG",
        "Lumen DMG",
        "Auric Ink DMG",
        "Honed Edge DMG",
        "Blazing Source DMG",
        "Sheer DMG",
    }
)

_GRADE_RARITY = {"S": 5, "A": 4, "B": 3}


def _known_grade(*grades: Any) -> str:
    for value in grades:
        grade = str(value or "").strip().upper()
        if grade in _GRADE_RARITY:
            return grade
    return ""


def load_i18n_terms(path: Path = I18N_TERMS_PATH) -> dict[str, Any]:
    """加载绝区零静态中英术语与角色覆写映射表。"""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clean_cjk_name(text: str) -> str:
    """移除中文字符之间的多余空格（如 '星见 雅' -> '星见雅'）。"""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", cleaned)


def norm_token(text: str) -> str:
    """将中英文名称归一化为仅包含小写字母、数字与汉字的键。"""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", clean_cjk_name(text).lower())


@lru_cache(maxsize=1)
def _agent_aliases() -> AliasResolver:
    """来源身份只信任随包发布的别名，用户查询别名不参与跨站条目关联。"""
    return AliasResolver(I18N_TERMS_PATH.with_name("aliases.json"))


def _same_agent_title(canonical: str, title: str) -> bool:
    """接受已知简称及完整分段前缀（如星徽·比利），不以目录的错误 ID 自证。"""
    expected = _agent_aliases().resolve_name(clean_cjk_name(canonical))
    actual = _agent_aliases().resolve_name(clean_cjk_name(title))
    return bool(actual) and (
        norm_token(actual) == norm_token(expected)
        or expected.startswith((actual + "·", actual + "&"))
    )


def _agent_words_match(short: str, full: str) -> bool:
    """保留完整单词和全部数字，避免 Soldier 11、Soldier 0 - Anby 互相命中。"""
    tokens = set(re.findall(r"[a-z]+|\d+", short.lower()))
    return bool(tokens) and tokens <= set(re.findall(r"[a-z]+|\d+", full.lower())) and (
        re.findall(r"\d+", short) == re.findall(r"\d+", full)
    )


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


def has_japanese_kana(text: str) -> bool:
    """检测字符串是否包含日语假名。"""
    return bool(re.search(r"[\u3040-\u30ff]", text or ""))


def _has_cjk(text: str) -> bool:
    """检测字符串是否包含中文汉字。"""
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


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


def http_get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    raw = http_get_text(url, headers=headers, proxy=proxy, timeout=timeout)
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    hdrs = {"User-Agent": DEFAULT_UA, "Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=hdrs,
        method="POST",
    )
    opener = build_opener(proxy)
    with opener.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


# ==================== Layer A1: miHoYo OBC Catalog ====================


def _parse_obc_filter_tags(ext_raw: Any, channel_key: str) -> dict[str, str]:
    if not ext_raw:
        return {}
    try:
        ext_obj = json.loads(ext_raw) if isinstance(ext_raw, str) else ext_raw
    except Exception:
        return {}
    if not isinstance(ext_obj, dict):
        return {}
    ch_obj = ext_obj.get(channel_key) or {}
    filter_text = (ch_obj.get("filter") or {}).get("text")
    if not filter_text:
        return {}
    try:
        items = json.loads(filter_text) if isinstance(filter_text, str) else filter_text
    except Exception:
        return {}
    out: dict[str, str] = {}
    if isinstance(items, list):
        for tag in items:
            s = str(tag)
            if "/" in s:
                k, v = s.split("/", 1)
                out[k.strip()] = v.strip()
    return out


def _parse_obc_disc_effects(ext_raw: Any) -> tuple[str, str]:
    if not ext_raw:
        return "", ""
    try:
        ext_obj = json.loads(ext_raw) if isinstance(ext_raw, str) else ext_raw
    except Exception:
        return "", ""
    if not isinstance(ext_obj, dict):
        return "", ""
    rows = ((ext_obj.get("c_46") or {}).get("table") or {}).get("list") or []
    two_pc, four_pc = "", ""
    for row in rows:
        if not isinstance(row, dict):
            continue
        k = str(row.get("key") or "").strip()
        val = clean_html_text(str(row.get("value") or ""))
        if k == "2":
            two_pc = val
        elif k == "4":
            four_pc = val
    return two_pc, four_pc


def _extract_version_from_summary(summary: str) -> str:
    m = re.search(r"(?:^|[,，\s])(\d+\.\d+)(?:$|[,，\s])", str(summary or ""))
    return f"v{m.group(1)}" if m else ""


def _build_obc_fingerprint(item: dict[str, Any]) -> str:
    cid = str(item.get("content_id") or "")
    atime = str(item.get("article_time") or "")
    icon = str(item.get("icon") or "")
    ext = str(item.get("ext") or "")
    raw = f"{cid}|{atime}|{icon}|{ext}".encode("utf-8", errors="ignore")
    return hashlib.sha1(raw).hexdigest()[:12]


def parse_obc_catalog(payload: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """解析米游社 ZZZ 观测枢全量目录 JSON，输出 agents/bangboos/w_engines/drive_discs/materials。"""
    result: dict[str, list[dict[str, Any]]] = {
        "agents": [],
        "bangboos": [],
        "w_engines": [],
        "drive_discs": [],
        "materials": [],
    }
    root_list = ((payload.get("data") or {}).get("list")) or []
    if not root_list:
        return result

    channels = root_list[0].get("children") or []
    for ch in channels:
        ch_id = int(ch.get("id") or 0)
        items = ch.get("list") or []
        if ch_id == 43:
            for it in items:
                cid = str(it.get("content_id") or "").strip()
                raw_title = str(it.get("title") or "").strip()
                name = clean_cjk_name(raw_title)
                if not cid or not name:
                    continue
                tags = _parse_obc_filter_tags(it.get("ext"), "c_43")
                rarity_str = _known_grade(tags.get("稀有度"))
                rarity = _GRADE_RARITY.get(rarity_str, 0)
                result["agents"].append(
                    {
                        "content_id": cid,
                        "name": name,
                        "raw_title": raw_title,
                        "corner_mark": it.get("corner_mark"),
                        "rarity_grade": rarity_str,
                        "rarity": rarity,
                        "element": tags.get("属性", ""),
                        "specialty": tags.get("特性", ""),
                        "faction": tags.get("阵营", ""),
                        "version": _extract_version_from_summary(it.get("summary", "")),
                        "icon_url": str(it.get("icon") or ""),
                        "summary": str(it.get("summary") or ""),
                        "update_at": _build_obc_fingerprint(it),
                    }
                )
        elif ch_id == 44:
            for it in items:
                name = clean_cjk_name(it.get("title") or "")
                if not name:
                    continue
                tags = _parse_obc_filter_tags(it.get("ext"), "c_44")
                result["bangboos"].append(
                    {
                        "content_id": str(it.get("content_id") or ""),
                        "name": name,
                        "rarity_grade": _known_grade(tags.get("稀有度")),
                        "icon_url": str(it.get("icon") or ""),
                    }
                )
        elif ch_id == 45:
            for it in items:
                name = clean_cjk_name(it.get("title") or "")
                if not name:
                    continue
                tags = _parse_obc_filter_tags(it.get("ext"), "c_45")
                rar = _known_grade(tags.get("稀有度"))
                result["w_engines"].append(
                    {
                        "content_id": str(it.get("content_id") or ""),
                        "name": name,
                        "rarity_grade": rar,
                        "rarity": _GRADE_RARITY.get(rar, 0),
                        "specialty": tags.get("特性", ""),
                        "icon_url": str(it.get("icon") or ""),
                    }
                )
        elif ch_id == 46:
            for it in items:
                name = clean_cjk_name(it.get("title") or "")
                if not name:
                    continue
                two_pc, four_pc = _parse_obc_disc_effects(it.get("ext"))
                result["drive_discs"].append(
                    {
                        "content_id": str(it.get("content_id") or ""),
                        "name": name,
                        "two_pc": two_pc,
                        "four_pc": four_pc,
                        "icon_url": str(it.get("icon") or ""),
                    }
                )
        elif ch_id == 47:
            for it in items:
                name = clean_cjk_name(it.get("title") or "")
                if not name:
                    continue
                tags = _parse_obc_filter_tags(it.get("ext"), "c_47")
                rar_str = _known_grade(tags.get("稀有度"))
                rar_num = _GRADE_RARITY.get(rar_str, 0)
                result["materials"].append(
                    {
                        "content_id": str(it.get("content_id") or ""),
                        "name": name,
                        "rarity_grade": rar_str,
                        "rarity": rar_num,
                        "icon_url": str(it.get("icon") or ""),
                    }
                )
    return result


def fetch_obc_catalog(*, proxy: str | None = None, timeout: float = 15.0) -> dict[str, list[dict[str, Any]]]:
    """临时网关故障只在原超时预算内重试一次，不从失败响应更新预告。"""
    def fetch(seconds: float) -> dict[str, Any]:
        return http_get_json(OBC_CATALOG_URL, headers={"Referer": "https://baike.mihoyo.com/"},
                             proxy=proxy, timeout=seconds)

    deadline = time.monotonic() + timeout
    try:
        payload = fetch(timeout)
    except urllib.error.HTTPError as exc:
        retry_after = (exc.headers or {}).get("Retry-After")
        if exc.code not in {502, 503, 504} or retry_after not in {None, "0", "1", "2"}:
            raise
        delay = float(retry_after) if retry_after else 0.5
        if deadline - time.monotonic() <= delay:
            raise
        exc.close()
        time.sleep(delay)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise
        payload = fetch(remaining)
    if payload.get("retcode", 0) != 0:
        raise RuntimeError("米游社观测枢代理人目录返回错误状态，未更新本地记录")
    return parse_obc_catalog(payload)


def _obc_profile(page: dict[str, Any], agent: dict[str, Any]) -> dict[str, Any]:
    """米游社与国际服的条目号独立。仅接纳本服同编号、同全名的角色印象和影画表。"""
    if (not agent.get("content_id") or str(page.get("id")) != str(agent["content_id"])
            or not page.get("name") or clean_cjk_name(page["name"]) != clean_cjk_name(agent.get("name", ""))
            or page.get("beta")):
        return {}
    result: dict[str, Any] = {}
    for mod in page.get("modules") or []:
        for component in mod.get("components") or []:
            kind = component.get("component_id")
            if kind not in {"collapse_panel", "double_col_table"}:
                continue
            data = json.loads(component.get("data") or "{}")
            if kind == "collapse_panel" and mod.get("name", "") in ("角色印象", ""):
                lines = clean_html_text(data.get("rich_text")).splitlines()
                if lines and re.fullmatch(r"「.{1,90}」", lines[0]) and has_cjk(lines[0]):
                    result.setdefault("quote", lines[0])
            for table in data.get("tables") or []:
                if table.get("header") != ["影画名称", "效果展示"]:
                    continue
                nodes = {}
                for row in table.get("row") or []:
                    if not isinstance(row, list) or len(row) != 2:
                        continue
                    match = re.fullmatch(r"LEVEL\s*([1-6])\s+(.+)", clean_html_text(row[0]), re.I)
                    effect = clean_html_text(row[1]).replace("\n", " ")
                    if not match or not has_cjk(match[2]) or not has_cjk(effect):
                        continue
                    idx = int(match[1])
                    if idx in nodes or detect_english_leak(match[2]) or detect_english_leak(effect):
                        break
                    nodes[idx] = {"node_num": idx, "title": match[2], "summary": effect}
                else:
                    if len(nodes) == 6:
                        result["mindscapes"] = [nodes[i] for i in range(1, 7)]
    return result


def fetch_obc_profile(agent: dict[str, Any], *, proxy: str | None = None) -> dict[str, Any]:
    """只为影画资料不全的代理人补查。遗漏游戏请求头可能命中其他游戏的同号页面。"""
    cid = str(agent.get("content_id") or "")
    if not cid.isdigit():
        return {}
    headers = {"x-rpc-wiki_app": "zzz", "x-rpc-language": "zh-cn", "Referer": "https://baike.mihoyo.com/"}
    for attempt in range(2):
        try:
            payload = http_get_json(f"{OBC_DETAIL_URL}?entry_page_id={cid}", headers=headers, proxy=proxy, timeout=7)
            page = (payload.get("data") or {}).get("page")
            if payload.get("retcode") == 0 and isinstance(page, dict) and page:
                return _obc_profile(page, agent)
        except Exception as exc:
            if not is_retryable_http_error(exc) or attempt:
                raise
        if not attempt:
            time.sleep(1)
    return {}


def index_mindscapes(nodes: Any) -> dict[int, dict[str, Any]]:
    """按阶对齐。重复编号的两项均不采信，整组无编号的旧结构保留原顺序。"""
    if not isinstance(nodes, list):
        return {}
    numbered = any(isinstance(n, dict) and "node_num" in n for n in nodes)
    indexed = {}
    seen = set()
    for pos, node in enumerate(nodes, 1):
        if not isinstance(node, dict):
            continue
        idx = node.get("node_num") if numbered else pos
        if type(idx) is not int or not 1 <= idx <= 6:
            continue
        if idx in seen:
            indexed.pop(idx, None)
            continue
        seen.add(idx)
        indexed[idx] = node
    return indexed


def mindscape_title(node: dict[str, Any]) -> str:
    title = clean_cjk_name(node.get("title"))
    return "" if re.fullmatch(r"(?:(?:意象)?影画\s*)?\d+\s*画?", title) else title


def mindscapes_incomplete(nodes: Any, *, allow_unpublished: bool = False) -> bool:
    if len(index_mindscapes(nodes)) != 6 or len(nodes) != 6:
        return True
    titles = [mindscape_title(n) for n in nodes]
    effects = [str(n.get("summary") or "").strip() for n in nodes]
    # 全组仅有序号时兼容尚未公开或六份效果完整的旧资料，不允许部分效果缺失。
    if allow_unpublished and not any(titles) and (not any(effects) or all(effects)):
        return False
    # 早期仅存六个真名的卡片没有 summary 字段。
    return not all(titles) or (any("summary" in n for n in nodes) and not all(effects))


def merge_obc_profile(detail: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """国际服可能只有六个序号和图标。按阶填入国服文字，原图标与原材料保持不变。"""
    result = detail.copy()
    if extra.get("quote") and not detail.get("quote"):
        result["quote"] = extra["quote"]
    if not mindscapes_incomplete(extra.get("mindscapes")):
        existing = index_mindscapes(detail.get("mindscapes"))
        # HoYoWiki 只有顺序，缺中间一行时不能用后续行号。仅按两端唯一的真实名称认图。
        unnumbered = result.pop("unnumbered_mindscapes", [])
        names = [mindscape_title(n) for n in unnumbered]
        confirmed = [mindscape_title(n) for n in extra["mindscapes"]]
        nodes = []
        for idx, src in sorted(index_mindscapes(extra["mindscapes"]).items()):
            node = {**existing.get(idx, {}), "node_num": idx}
            name = mindscape_title(src)
            if name and names.count(name) == confirmed.count(name) == 1:
                icon = unnumbered[names.index(name)].get("icon_url")
                if icon:
                    node["icon_url"] = icon
            title = mindscape_title(node)
            if not title:
                node.update(src)
            elif title == name and not str(node.get("summary") or "").strip():
                node["summary"] = src.get("summary") or ""
            nodes.append(node)
        result["mindscapes"] = nodes
    return result


# ==================== Layer A2: HoYoWiki Public API ====================


def fetch_hoyowiki_menu(
    menu_id: str,
    lang: str,
    *,
    proxy: str | None = None,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """分页拉取 HoYoWiki 指定栏目全量列表（完全免登录，带单页指数退避重试）。"""
    items: list[dict[str, Any]] = []
    headers = {
        "x-rpc-language": lang,
        "x-rpc-wiki_app": "zzz",
        "Referer": "https://wiki.hoyolab.com/",
        "Origin": "https://wiki.hoyolab.com",
    }
    expected = None
    seen_ids: set[str] = set()
    # 缺失 total 时按短页结束。达到安全上限仍有下一页就整栏目回退，避免用部分表覆盖缓存。
    for page_num in range(1, 201):
        data: dict[str, Any] = {}
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                data = http_post_json(
                    HOYOWIKI_LIST_URL,
                    {"filters": [], "menu_id": str(menu_id), "page_num": page_num, "page_size": 50, "use_es": True},
                    headers=headers,
                    proxy=proxy,
                    timeout=timeout,
                )
                payload = data.get("data")
                if data.get("retcode") not in (None, 0) or not isinstance(payload, dict):
                    raise ValueError(f"HoYoWiki 栏目 {menu_id} 第 {page_num} 页响应无效")
                lst = payload.get("list")
                if not isinstance(lst, list) or not all(isinstance(item, dict) for item in lst):
                    raise ValueError("HoYoWiki 列表数据不完整")
                ids = [str(row["entry_page_id"]) for row in lst if row.get("entry_page_id")]
                if len(set(ids)) != len(ids) or not seen_ids.isdisjoint(ids):
                    raise ValueError("HoYoWiki 分页条目重复")
                total = payload.get("total")
                if total not in (None, ""):
                    if not str(total).isdigit() or (expected is not None and expected != int(total)):
                        raise ValueError("HoYoWiki 分页总数不一致")
                    expected = int(total)
                if expected is not None and (len(items) + len(lst) > expected or (not lst and len(items) < expected)):
                    raise ValueError("HoYoWiki 分页未返回预期条目")
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.0 * (2**attempt))
        if last_exc is not None:
            raise last_exc
        seen_ids.update(ids)
        items.extend(lst)
        if (expected is not None and len(items) == expected) or (expected is None and len(lst) < 50):
            return items
    raise ValueError("HoYoWiki 分页超过安全上限")


def fetch_hoyowiki_dictionaries(
    *,
    proxy: str | None = None,
    timeout: float = 15.0,
    cache_path: Path | None = None,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """拉取 HoYoWiki EN/ZH 双语列表，支持分栏目容错、磁盘缓存回退与关键词典缺失熔断。"""
    menus = {
        "agents": "8",
        "w_engines": "11",
        "drive_discs": "12",
        "materials": "14",
        "bangboos": "15",
    }
    cached = load_cached_dict(cache_path) if cache_path is not None else None
    out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    fetched_any = False

    for key, mid in menus.items():
        cached_cat = (cached or {}).get(key) if isinstance((cached or {}).get(key), dict) else {}
        cat_result: dict[str, list[dict[str, Any]]] = {}
        for lang_key, lang_code in (("en", "en-us"), ("zh", "zh-cn")):
            items: list[dict[str, Any]] = []
            try:
                items = fetch_hoyowiki_menu(mid, lang_code, proxy=proxy, timeout=timeout)
            except Exception as exc:
                print(f"[WARN] HoYoWiki {key}/{lang_code} fetch failed: {exc}")
            if items:
                cat_result[lang_key] = items
                fetched_any = True
            else:
                cached_items = cached_cat.get(lang_key) if isinstance(cached_cat, dict) else None
                cat_result[lang_key] = list(cached_items) if isinstance(cached_items, list) else []
        out[key] = cat_result

    if cache_path is not None and fetched_any:
        try:
            save_cached_dict(cache_path, out)
        except Exception as exc:
            print(f"[WARN] Save HoYoWiki dictionary cache failed: {exc}")

    # 自动补齐 HoYoWiki 单语异步漏同步条目（如列表接口仅有一边收录，通过详情接口反查对端标题）
    reconcile_budget = 24
    reconciled_any = False
    for key in ("agents", "w_engines", "drive_discs", "bangboos"):
        cat_result = out.get(key) or {}
        en_list = cat_result.get("en") or []
        zh_list = cat_result.get("zh") or []
        if not en_list or not zh_list:
            continue
        cached_cat = (cached or {}).get(key) if isinstance((cached or {}).get(key), dict) else {}
        cached_by_lang = {
            "en": {
                str(x.get("entry_page_id") or ""): x
                for x in (cached_cat.get("en") or [])
                if isinstance(x, dict) and x.get("entry_page_id")
            },
            "zh": {
                str(x.get("entry_page_id") or ""): x
                for x in (cached_cat.get("zh") or [])
                if isinstance(x, dict) and x.get("entry_page_id")
            },
        }
        en_ids = {str(x.get("entry_page_id") or "") for x in en_list if x.get("entry_page_id")}
        zh_ids = {str(x.get("entry_page_id") or "") for x in zh_list if x.get("entry_page_id")}
        for missing_lang, lang_code, target_ids, target_list in (
            ("zh", "zh-cn", sorted(en_ids - zh_ids), zh_list),
            ("en", "en-us", sorted(zh_ids - en_ids), en_list),
        ):
            present_ids = {str(x.get("entry_page_id") or "") for x in target_list if x.get("entry_page_id")}
            for ep_id in target_ids:
                if ep_id in present_ids:
                    continue
                cached_hit = cached_by_lang[missing_lang].get(ep_id)
                if cached_hit and cached_hit.get("name"):
                    target_list.append(dict(cached_hit))
                    present_ids.add(ep_id)
                    continue
                if reconcile_budget <= 0:
                    break
                reconcile_budget -= 1
                try:
                    detail = http_get_json(
                        f"{HOYOWIKI_DETAIL_URL}?entry_page_id={urllib.parse.quote(ep_id)}",
                        headers={
                            "x-rpc-language": lang_code,
                            "x-rpc-wiki_app": "zzz",
                            "Referer": "https://wiki.hoyolab.com/",
                            "Origin": "https://wiki.hoyolab.com",
                        },
                        proxy=proxy,
                        timeout=min(timeout, 10.0),
                    )
                    page = (detail.get("data") or {}).get("page") or {}
                    p_name = str(page.get("name") or "").strip()
                    if (not p_name or detail.get("retcode") not in (None, 0)
                            or any(str(page.get(k) or ep_id) != ep_id for k in ("id", "entry_page_id"))
                            or str(page.get("menu_id") or menus[key]) != menus[key]):
                        continue
                    target_list.append(
                        {
                            "entry_page_id": ep_id,
                            "name": p_name,
                            "icon_url": str(page.get("icon_url") or ""),
                        }
                    )
                    present_ids.add(ep_id)
                    reconciled_any = True
                except Exception:
                    continue

    if cache_path is not None and reconciled_any:
        try:
            save_cached_dict(cache_path, out)
        except Exception as exc:
            print(f"[WARN] Save HoYoWiki dictionary cache failed: {exc}")

    missing_critical = [
        k for k in ("agents", "w_engines", "drive_discs") if not out[k]["en"] or not out[k]["zh"]
    ]
    if missing_critical:
        raise RuntimeError(
            f"HoYoWiki 关键双语词典缺失（{', '.join(missing_critical)}）且无可用本地缓存，中止同步以防产出英文残次卡片"
        )
    return out


def build_en_zh_dictionaries(
    hoyo_lists: dict[str, dict[str, list[dict[str, Any]]]],
    obc_catalog: dict[str, list[dict[str, Any]]],
    terms: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """通过 entry_page_id 对齐 EN/ZH 并合并 OBC 中文资源，生成零 Token 映射词典。"""
    terms = terms or {}
    obc_agents_by_name = {a["name"]: a for a in obc_catalog.get("agents", [])}
    obc_agents_by_norm = {norm_token(a["name"]): a for a in obc_catalog.get("agents", [])}
    obc_engines_by_norm = {norm_token(w["name"]): w for w in obc_catalog.get("w_engines", [])}
    obc_discs_by_norm = {norm_token(d["name"]): d for d in obc_catalog.get("drive_discs", [])}
    obc_bangboos_by_norm = {norm_token(b["name"]): b for b in obc_catalog.get("bangboos", [])}
    obc_mats_by_norm = {norm_token(m["name"]): m for m in obc_catalog.get("materials", [])}

    def _match_obc_by_zh(
        zh_name: str,
        obc_by_norm: dict[str, dict[str, Any]],
        *,
        allow_prefix: bool = False,
    ) -> dict[str, Any] | None:
        if not zh_name:
            return None
        direct = obc_by_norm.get(norm_token(zh_name))
        if direct is not None:
            return direct
        if not allow_prefix:
            return None
        cands = [
            obj
            for obj in obc_by_norm.values()
            if _same_agent_title(obj.get("name") or "", zh_name)
        ]
        return cands[0] if len(cands) == 1 else None

    def _pair_category(
        cat_key: str,
        obc_by_norm: dict[str, dict[str, Any]],
        *,
        allow_prefix: bool = False,
    ) -> dict[str, dict[str, Any]]:
        en_items = (hoyo_lists.get(cat_key) or {}).get("en") or []
        zh_items = (hoyo_lists.get(cat_key) or {}).get("zh") or []
        zh_by_id = {str(x.get("entry_page_id") or ""): x for x in zh_items if x.get("entry_page_id")}
        mapping: dict[str, dict[str, Any]] = {}
        ambiguous = set()
        for en in en_items:
            ep_id = str(en.get("entry_page_id") or "").strip()
            en_name = str(en.get("name") or "").strip()
            if not ep_id or not en_name:
                continue
            zh = zh_by_id.get(ep_id) or {}
            zh_name = clean_cjk_name(zh.get("name") or "")
            obc_hit = _match_obc_by_zh(zh_name, obc_by_norm, allow_prefix=allow_prefix)
            canonical_zh = (obc_hit or {}).get("name") or zh_name
            if not canonical_zh:
                continue
            info = {
                "zh_name": canonical_zh,
                "en_name": en_name,
                "entry_page_id": ep_id,
                "icon_url": (obc_hit or {}).get("icon_url") or str(zh.get("icon_url") or en.get("icon_url") or ""),
            }
            if obc_hit:
                info["obc"] = obc_hit
            key = norm_token(en_name)
            if cat_key == "agents" and key in mapping and mapping[key]["zh_name"] != canonical_zh:
                ambiguous.add(key)
            mapping[key] = info
        return {key: info for key, info in mapping.items() if key not in ambiguous}

    agent_lists = hoyo_lists.get("agents") or {}
    agent_titles_by_ep = {
        str(item["entry_page_id"]): clean_cjk_name(item.get("name") or "")
        for item in agent_lists.get("zh") or [] if item.get("entry_page_id")
    }
    en_agents = [item for item in agent_lists.get("en") or [] if item.get("entry_page_id") and item.get("name")]
    known_names = {norm_token(k): v for k, v in (terms.get("character_overrides") or {}).items()}
    # 两页标题明确指向不同角色时，不能因 entry_page_id 相同就直接采信其中一页。
    conflicts = set()
    for row in en_agents:
        ep = str(row["entry_page_id"])
        expected = known_names.get(norm_token(row["name"]))
        title = agent_titles_by_ep.get(ep, "")
        if expected and _has_cjk(title) and not _same_agent_title(expected, title):
            conflicts.add(ep)
    agents_map = _pair_category("agents", obc_agents_by_norm, allow_prefix=True)
    agents_map = {k: v for k, v in agents_map.items() if v["entry_page_id"] not in conflicts}
    en_only = [a for a in en_agents if not _has_cjk(agent_titles_by_ep.get(str(a["entry_page_id"]), ""))]
    ids_by_name: dict[str, set[str]] = {}
    for ep, title in agent_titles_by_ep.items():
        if ep in conflicts or not _has_cjk(title):
            continue
        hit = _match_obc_by_zh(title, obc_agents_by_norm, allow_prefix=True)
        name = (hit or {}).get("name") or _agent_aliases().resolve_name(title)
        if name:
            ids_by_name.setdefault(norm_token(name), set()).add(ep)
    # 补充 character_overrides 静态映射与单语 HoYoWiki 条目对齐
    for k, zh_target in (terms.get("character_overrides") or {}).items():
        nk = norm_token(k)
        canonical_zh = clean_cjk_name(zh_target)
        obc_hit = obc_agents_by_name.get(canonical_zh) or obc_agents_by_norm.get(norm_token(canonical_zh))
        ids = ids_by_name.get(norm_token(canonical_zh))
        if not ids:
            # 简中列表尚未收录时才用英文反查，已明确属于其他人的条目不可用。
            exact = [a for a in en_only if norm_token(a["name"]) == nk]
            matches = exact or [a for a in en_only if _agent_words_match(k, a["name"])]
            ids = {str(a["entry_page_id"]) for a in matches}
        ep = next(iter(ids)) if len(ids) == 1 else ""
        existing = next((a for a in en_agents if str(a["entry_page_id"]) == ep), {})
        agents_map[nk] = {
            "zh_name": canonical_zh,
            "en_name": existing.get("name") or k,
            "entry_page_id": ep,
            "icon_url": (obc_hit or {}).get("icon_url") or existing.get("icon_url") or "",
            **({"obc": obc_hit} if obc_hit else {}),
        }

    engines_map = _pair_category("w_engines", obc_engines_by_norm)
    for en_k, zh_target in (terms.get("w_engine_overrides") or {}).items():
        nk = norm_token(en_k)
        canonical_zh = clean_cjk_name(zh_target)
        obc_hit = obc_engines_by_norm.get(norm_token(canonical_zh))
        if nk not in engines_map or not engines_map[nk].get("obc"):
            existing = dict(engines_map.get(nk) or {})
            engines_map[nk] = {
                "zh_name": (obc_hit or {}).get("name") or canonical_zh,
                "en_name": existing.get("en_name") or en_k,
                "entry_page_id": existing.get("entry_page_id") or "",
                "icon_url": (obc_hit or {}).get("icon_url") or existing.get("icon_url") or "",
                **({"obc": obc_hit} if obc_hit else {}),
            }

    discs_map = _pair_category("drive_discs", obc_discs_by_norm)
    for en_k, zh_target in (terms.get("drive_disc_overrides") or {}).items():
        nk = norm_token(en_k)
        canonical_zh = clean_cjk_name(zh_target)
        obc_hit = obc_discs_by_norm.get(norm_token(canonical_zh))
        if nk not in discs_map or not discs_map[nk].get("obc"):
            existing = dict(discs_map.get(nk) or {})
            discs_map[nk] = {
                "zh_name": (obc_hit or {}).get("name") or canonical_zh,
                "en_name": existing.get("en_name") or en_k,
                "entry_page_id": existing.get("entry_page_id") or "",
                "icon_url": (obc_hit or {}).get("icon_url") or existing.get("icon_url") or "",
                **({"obc": obc_hit} if obc_hit else {}),
            }

    # 构建材料 ep_id -> 中文名 & 图标索引（规避 HoYoWiki zh-cn 核心技材料日文字符串泄漏）
    materials_by_ep_id: dict[str, dict[str, Any]] = {}
    for zh_mat in (hoyo_lists.get("materials") or {}).get("zh") or []:
        ep_id = str(zh_mat.get("entry_page_id") or "").strip()
        m_name = clean_cjk_name(zh_mat.get("name") or "")
        if not ep_id or not m_name:
            continue
        obc_hit = obc_mats_by_norm.get(norm_token(m_name))
        materials_by_ep_id[ep_id] = {
            "name": (obc_hit or {}).get("name") or m_name,
            "icon_url": (obc_hit or {}).get("icon_url") or str(zh_mat.get("icon_url") or ""),
            "rarity": (obc_hit or {}).get("rarity"),
        }

    bangboos_map = _pair_category("bangboos", obc_bangboos_by_norm)
    for k, zh_target in (terms.get("bangboo_overrides") or {}).items():
        nk = norm_token(k)
        canonical_zh = clean_cjk_name(zh_target)
        obc_hit = obc_bangboos_by_norm.get(norm_token(canonical_zh))
        if nk not in bangboos_map or not bangboos_map[nk].get("icon_url"):
            bangboos_map[nk] = {
                "zh_name": (obc_hit or {}).get("name") or canonical_zh,
                "en_name": k,
                "entry_page_id": "",
                "icon_url": (obc_hit or {}).get("icon_url") or "",
                **({"obc": obc_hit} if obc_hit else {}),
            }

    # 同一角色的多个词典拼法若落到不同 ID，不以列表顺序决定详情归属。
    for v in agents_map.values():
        if v.get("zh_name") and v.get("entry_page_id") and v["entry_page_id"] not in conflicts:
            ids_by_name.setdefault(norm_token(v["zh_name"]), set()).add(v["entry_page_id"])
    agents_zh_to_ep = {name: next(iter(ids)) for name, ids in ids_by_name.items() if len(ids) == 1}
    for name in [*obc_agents_by_name, *(v["zh_name"] for v in agents_map.values())]:
        if norm_token(name) in agents_zh_to_ep:
            agents_zh_to_ep[name] = agents_zh_to_ep[norm_token(name)]

    return {
        "agents_en_norm": agents_map,
        "agents_zh_to_ep": agents_zh_to_ep,
        "agent_titles_by_ep": agent_titles_by_ep,
        "engines_en_norm": engines_map,
        "discs_en_norm": discs_map,
        "bangboos_en_norm": bangboos_map,
        "materials_by_ep_id": materials_by_ep_id,
        "obc_agents_by_name": obc_agents_by_name,
        "obc_engines_by_norm": obc_engines_by_norm,
        "obc_discs_by_norm": obc_discs_by_norm,
        "obc_bangboos_by_norm": obc_bangboos_by_norm,
        "obc_mats_by_norm": obc_mats_by_norm,
    }


def _parse_dollar_material_list(raw_item: Any) -> list[dict[str, Any]]:
    """解析 HoYoWiki 材料。空槽可忽略，非空损坏项以空字典保留缺项信号。"""
    if isinstance(raw_item, dict):
        return [raw_item]
    if isinstance(raw_item, list):
        out: list[dict[str, Any]] = []
        for sub in raw_item:
            out.extend(_parse_dollar_material_list(sub))
        return out
    if not isinstance(raw_item, str):
        return [{}] if raw_item else []
    s = raw_item.strip()
    if s.startswith("$") and s.endswith("$"):
        s = s[1:-1].strip()
    if not s:
        return []
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list):
            return [x if isinstance(x, dict) else {} for x in parsed if x]
        if isinstance(parsed, dict):
            return [parsed]
    except Exception:
        pass
    return [{}]


def infer_material_rarity(name: str, obc_mats_by_norm: dict[str, dict[str, Any]] | None = None) -> int:
    if obc_mats_by_norm:
        hit = obc_mats_by_norm.get(norm_token(name))
        if hit and hit.get("rarity"):
            return int(hit["rarity"])
    return 0


_ZZZ_MAT_TRANS = str.maketrans(
    "維資料蝕迴殘蛻擬贗離階鋒認證電擊礎強進穢質濁",
    "维资料蚀回残蜕拟赝离阶锋认证电击础强进秽质浊",
)


def _normalize_zzz_material_name(name: str) -> str:
    """将 HoYoWiki 技能材料中混入的繁体用词归一为简体，防止重复条目并命中 OBC 图标。"""
    text = clean_cjk_name(name or "")
    if not text:
        return ""
    text = text.replace("高維資料", "高维数据").replace("高维资料", "高维数据").replace("晶片", "芯片")
    return text.translate(_ZZZ_MAT_TRANS)


def _accumulate_material(
    bucket: dict[str, dict[str, Any]],
    entry: dict[str, Any],
    *,
    multiplier: int = 1,
    materials_by_ep_id: dict[str, dict[str, Any]] | None = None,
    obc_mats_by_norm: dict[str, dict[str, Any]] | None = None,
) -> bool:
    ep_id = str(entry.get("ep_id") or "").strip()
    raw_amount = str(entry.get("amount") or "").strip()
    if not re.fullmatch(r"[0-9]{1,12}", raw_amount) or int(raw_amount) <= 0:
        return False
    amount = int(raw_amount) * multiplier

    resolved = (materials_by_ep_id or {}).get(ep_id) if ep_id else None
    raw_name = _normalize_zzz_material_name(entry.get("nickname") or entry.get("name") or "")
    resolved_name = _normalize_zzz_material_name((resolved or {}).get("name") or "")
    name = resolved_name or raw_name
    if not _has_cjk(name) or has_japanese_kana(name):
        return False

    obc_hit = (obc_mats_by_norm or {}).get(norm_token(name))
    canonical_name = _normalize_zzz_material_name((obc_hit or {}).get("name") or name) or name
    icon_url = (
        (resolved or {}).get("icon_url")
        or (obc_hit or {}).get("icon_url")
        or str(entry.get("img") or entry.get("icon") or "")
    )
    rarity = (
        (resolved or {}).get("rarity")
        or (obc_hit or {}).get("rarity")
        or infer_material_rarity(canonical_name, obc_mats_by_norm)
    )

    if canonical_name not in bucket:
        bucket[canonical_name] = {"name": canonical_name, "count": 0, "rarity": rarity, "icon_url": icon_url}
    bucket[canonical_name]["count"] += amount
    if not bucket[canonical_name]["icon_url"] and icon_url:
        bucket[canonical_name]["icon_url"] = icon_url
    return True


def _sort_material_list(bucket: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items = list(bucket.values())
    items.sort(key=lambda x: (x["name"] == "丁尼", -int(x.get("rarity") or 3), -int(x.get("count") or 0), x["name"]))
    return items


def _combine_skill_materials(groups: dict[str, dict[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """核心技与主动技能可能分属不同语言页，先分组补缺，再合并共用的丁尼。"""
    combined: dict[str, dict[str, Any]] = {}
    for group in groups.values():
        for name, material in group.items():
            if name not in combined:
                combined[name] = dict(material)
            else:
                combined[name]["count"] += material["count"]
    return _sort_material_list(combined)


def _merge_bilingual_materials(zh: dict[str, Any], en: dict[str, Any]) -> None:
    """同一用途内只补缺失的中文物品和图标，跨用途才累加数量。"""
    partial = dict(zh["incomplete_material_groups"])
    ascension = {m["name"]: m for m in zh["ascension_materials"]}
    groups = {"ascension": ascension, **zh["skill_material_groups"]}
    fallback = {"ascension": {m["name"]: m for m in en["ascension_materials"]}, **en["skill_material_groups"]}
    for key, group in groups.items():
        before = set(group)
        other = fallback[key]
        conflicts = any(group[k]["count"] != other[k]["count"] for k in before & other.keys())
        for name, material in other.items():
            if name not in group:
                group[name] = material
            elif not group[name].get("icon_url") and material.get("icon_url"):
                group[name]["icon_url"] = material["icon_url"]
        if conflicts:
            # 同一语言页中可能少了某一阶的消耗。跨语言不同数量不能叠加或判为已补齐。
            partial[key] = max(1, partial.get(key, 0))
        elif key in en["incomplete_material_groups"]:
            if not before or other.keys() - before:
                partial[key] = max(partial.get(key, 0), en["incomplete_material_groups"][key])
        elif before <= other.keys() and len(other) - len(before) >= partial.get(key, 0):
            # 只有对端给出覆盖原清单的完整组且新增项足够，才可消除组内缺失。
            partial.pop(key, None)
    # 不同语言页的晋升表不能逐阶拼接。同一阶段的数量冲突时只保留总量。
    zh_stages, en_stages = zh.get("ascension_steps"), en.get("ascension_steps")
    if zh_stages and en_stages and zh_stages != en_stages:
        zh["ascension_steps"] = []
    else:
        zh["ascension_steps"] = zh_stages or en_stages or []
    zh["has_ascension_levels"] = bool(zh.get("has_ascension_levels") or en.get("has_ascension_levels"))
    zh["incomplete_material_groups"] = partial
    zh["ascension_materials"] = _sort_material_list(ascension)
    zh["skill_materials"] = _combine_skill_materials(zh["skill_material_groups"])


def parse_hoyowiki_agent_detail(
    payload: dict[str, Any],
    *,
    materials_by_ep_id: dict[str, dict[str, Any]] | None = None,
    obc_mats_by_norm: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """解析 HoYoWiki 代理人详情 JSON：立绘、影画、技能图标、Lv.60 面板与养成材料。"""
    page = (payload.get("data") or {}).get("page") or {}
    if not page:
        return {}

    filter_vals = page.get("filter_values") or {}

    def _first_filter_icon(key: str) -> str:
        vtypes = (filter_vals.get(key) or {}).get("value_types") or []
        return str((vtypes[0] or {}).get("icon") or "").strip() if vtypes else ""

    def _first_filter_val(key: str) -> str:
        vals = (filter_vals.get(key) or {}).get("values") or []
        return str(vals[0] or "") if vals else ""

    desc_text = clean_html_text(page.get("desc") or "")
    quote_lines = [ln for ln in desc_text.splitlines() if _has_cjk(ln) and not ln.startswith("——")]
    quote = quote_lines[0] if quote_lines else ""
    if len(quote) > 80:
        quote = quote[:78] + "…"

    base_info: dict[str, str] = {}
    mindscapes: list[dict[str, Any]] = []
    skills_info: dict[str, dict[str, Any]] = {}
    portrait_stand_url = ""
    portrait_url = str(page.get("header_img_url") or "").strip()
    mindscape_banner_url = ""
    team_condition = ""
    # 有材料但名称无法中文化、或组件损坏，不等同于上游确认未录入。
    material_data_present = False
    incomplete: dict[str, int] = {}
    base_stats_60: dict[str, str] = {}
    ascension_bucket: dict[str, dict[str, Any]] = {}
    stages: dict[str, dict[str, int]] = {}
    required_stages = ("10", "20", "30", "40", "50")
    skill_groups: dict[str, dict[str, dict[str, Any]]] = {"active": {}, "core": {}}

    for mod in page.get("modules") or []:
        mod_name = str(mod.get("name") or "")
        for comp in mod.get("components") or []:
            cid = comp.get("component_id")
            raw_d = comp.get("data") or ""
            if not raw_d:
                continue
            try:
                cdata = json.loads(raw_d) if isinstance(raw_d, str) else raw_d
            except (ValueError, TypeError):
                cdata = None
            if not isinstance(cdata, dict):
                if cid in ("ascension", "agent_talent"):
                    material_data_present = True
                    for key in (("ascension",) if cid == "ascension" else ("core", "active")):
                        incomplete[key] = 1
                continue

            if cid == "baseInfo":
                for row in cdata.get("list") or []:
                    k = str(row.get("key") or "").strip()
                    vals = row.get("value") or []
                    if k and vals:
                        base_info[k] = clean_html_text(str(vals[0]))

            elif cid == "gallery_character":
                # pic 可能是带文字的整张海报，不能优先于透明 header 当作立绘。
                if not portrait_url and cdata.get("pic"):
                    portrait_url = str(cdata["pic"])
                for g in cdata.get("list") or []:
                    g_key = str(g.get("key") or "")
                    g_img = str(g.get("img") or "")
                    if not g_img:
                        continue
                    if "立绘" in g_key and not portrait_stand_url:
                        portrait_stand_url = g_img
                    elif "代理人档案" in g_key and not portrait_url:
                        portrait_url = g_img

            elif cid == "story" and not quote:
                for row in cdata.get("list") or []:
                    if row.get("title") == "详情":
                        line = clean_html_text(row.get("desc") or "").partition("\n")[0]
                        if _has_cjk(line):
                            quote = line if len(line) <= 80 else line[:78] + "…"
                            break

            elif cid == "summaryList" and (
                "影画" in mod_name or "mindscape" in mod_name.lower()
                or (not mod_name and len(cdata.get("list") or []) == 6)
            ):
                # 影画横幅是独立插画，画廊角色海报和透明立绘则可能是同一姿势。
                for row in cdata.get("img_list") or []:
                    banner = str(row.get("icon_url") or "").strip()
                    if banner and not urllib.parse.urlsplit(banner).path.lower().endswith(".gif"):
                        mindscape_banner_url = banner
                        break
                for idx, ms in enumerate(cdata.get("list") or [], start=1):
                    if not isinstance(ms, dict):
                        continue
                    ms_name = clean_cjk_name(ms.get("name") or f"{idx}画")
                    # 影画的效果段后通常紧跟双换行分隔的剧情文案。
                    effect = re.split(
                        r"(?:<br\s*/?>\s*){2,}|\n\s*\n", ms.get("desc") or "", maxsplit=1, flags=re.I,
                    )[0]
                    ms_desc = clean_html_text(effect).replace("\n", " ")
                    if len(ms_desc) > 90:
                        ms_desc = ms_desc[:88] + "…"
                    mindscapes.append(
                        {
                            "node": f"{idx}画",
                            "node_num": idx,
                            "title": ms_name,
                            "summary": ms_desc,
                            "recommended": False,
                            "icon_url": str(ms.get("icon_url") or "").strip(),
                        }
                    )

            elif cid == "ascension":
                for row in cdata.get("list") or []:
                    if str(row.get("key") or "") == "60":
                        for c_item in row.get("combatList") or []:
                            ck = str(c_item.get("key") or "").strip()
                            cvals = c_item.get("values") or []
                            if ck and len(cvals) >= 2 and str(cvals[-1]) not in ("", "-"):
                                base_stats_60[ck] = str(cvals[-1])
                    entries = _parse_dollar_material_list(row.get("materials"))
                    stage = str(row.get("key") or "")
                    if stage in required_stages and stage in stages:
                        # 已有该阶时不能重复累加消耗，也不凭顺序猜测哪个版本可信。
                        incomplete["ascension"] = incomplete.get("ascension", 0) + 1
                        continue
                    stage_bucket: dict[str, dict[str, Any]] = {}
                    for entry in entries:
                        material_data_present = True
                        if not _accumulate_material(
                            stage_bucket, entry,
                            materials_by_ep_id=materials_by_ep_id,
                            obc_mats_by_norm=obc_mats_by_norm,
                        ):
                            incomplete["ascension"] = incomplete.get("ascension", 0) + 1
                    for name, material in stage_bucket.items():
                        if name in ascension_bucket:
                            ascension_bucket[name]["count"] += material["count"]
                            if not ascension_bucket[name].get("icon_url"):
                                ascension_bucket[name]["icon_url"] = material["icon_url"]
                        else:
                            ascension_bucket[name] = material
                    if entries or stage in required_stages:
                        stages[stage] = {} if stage in stages else counts(list(stage_bucket.values()))

            elif cid == "agent_talent":
                for sk in cdata.get("list") or []:
                    entries = _parse_dollar_material_list(sk.get("materials"))
                    material_data_present |= bool(entries)
                    sk_title = clean_cjk_name(sk.get("title") or "")
                    if not sk_title:
                        continue
                    skills_info[sk_title] = {
                        "name": sk_title,
                        "icon_url": str(sk.get("icon_url") or "").strip(),
                    }
                    is_core = "核心" in sk_title or norm_token(sk_title) in {"coreskill", "coreskillenhancement"}
                    if is_core:
                        for child in sk.get("children") or []:
                            if str(child.get("title") or "").startswith("额外能力"):
                                first = clean_html_text(child.get("desc") or "").partition("\n")[0]
                                if "队伍" in first and "触发" in first:
                                    team_condition = first.split("触发", 1)[0].strip() + "触发额外能力。"
                                    break
                    # 主动技能消耗相同，取一份较完整的记录，不能把多个技能再乘 3。
                    key = "core" if is_core else "active"
                    group: dict[str, dict[str, Any]] = {}
                    dropped = 0
                    for entry in entries:
                        if not _accumulate_material(
                            group, entry,
                            multiplier=1 if is_core else 3,
                            materials_by_ep_id=materials_by_ep_id,
                            obc_mats_by_norm=obc_mats_by_norm,
                        ):
                            dropped += 1
                    current = skill_groups[key]
                    if not entries:
                        continue
                    prev_missing = incomplete.get(key, 0)
                    # 同一消耗表的另一槽位只能补全，不能用不相干的同等长度清单抹掉损坏行。
                    if group.keys() >= current.keys() and all(
                        group[name]["count"] >= mat["count"] for name, mat in current.items()
                    ):
                        if not current or (len(group), -dropped) >= (len(current), -prev_missing):
                            skill_groups[key] = group
                            remaining = max(dropped, prev_missing - (len(group) - len(current)))
                            if remaining:
                                incomplete[key] = remaining
                            else:
                                incomplete.pop(key, None)
                    elif group.keys() - current.keys() or any(
                        mat["count"] > current[name]["count"] for name, mat in group.items()
                    ):
                        incomplete[key] = max(1, prev_missing, dropped)

    if not portrait_stand_url:
        portrait_stand_url = portrait_url
    if not portrait_url:
        portrait_url = portrait_stand_url

    return {
        "entry_page_id": str(page.get("entry_page_id") or page.get("id") or ""),
        "name": clean_cjk_name(page.get("name") or ""),
        "icon_url": str(page.get("icon_url") or ""),
        "portrait_url": portrait_url,
        "portrait_stand_url": portrait_stand_url,
        "mindscape_banner_url": mindscape_banner_url,
        "element_icon_url": _first_filter_icon("agent_stats"),
        "specialty_icon_url": _first_filter_icon("agent_specialties"),
        "faction_icon_url": _first_filter_icon("agent_faction"),
        "faction": base_info.get("阵营") or _first_filter_val("agent_faction"),
        "quote": quote,
        "attack_types": [
            str(value).strip() for value in (filter_vals.get("agent_attack_type") or {}).get("values") or []
            if _has_cjk(str(value))
        ],
        "team_condition": team_condition,
        "mindscapes": mindscapes if len(mindscapes) == 6 else [],
        "unnumbered_mindscapes": mindscapes if len(mindscapes) != 6 else [],
        "skills_info": skills_info,
        "base_stats_60": base_stats_60,
        "material_data_present": material_data_present,
        "incomplete_material_groups": incomplete,
        "ascension_materials": _sort_material_list(ascension_bucket),
        "has_ascension_levels": bool(stages.keys() & set(required_stages)),
        "ascension_steps": [stages[key] for key in required_stages]
        if (stages.keys() == set(required_stages) and "ascension" not in incomplete
            and all("丁尼" in row and len(row) >= 2 for row in stages.values())) else [],
        "skill_material_groups": skill_groups,
        "skill_materials": _combine_skill_materials(skill_groups),
    }


class _RetryableHoYoWikiError(RuntimeError):
    """HoYoWiki 接口限流或瞬态空页，触发指数退避重试。"""


def _fetch_hoyowiki_page_payload(
    url: str,
    headers: dict[str, str],
    *,
    entry_page_id: str,
    proxy: str | None = None,
    timeout: float = 15.0,
    max_attempts: int = 4,
    base_delay: float = 1.5,
) -> dict[str, Any]:
    """拉取 HoYoWiki 详情 JSON 并校验 retcode 与 page 载荷，瞬态错误或空页自动退避重试。"""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            payload = http_get_json(
                url,
                headers=headers,
                proxy=proxy,
                timeout=timeout,
            )
            retcode = payload.get("retcode")
            if retcode not in (None, 0):
                raise _RetryableHoYoWikiError(
                    f"HoYoWiki API error retcode={retcode}: {payload.get('message') or ''}"
                )
            page = (payload.get("data") or {}).get("page")
            if not isinstance(page, dict) or not (page.get("name") or page.get("modules")):
                raise _RetryableHoYoWikiError("HoYoWiki returned empty page payload")
            if (any(str(page.get(k) or entry_page_id) != str(entry_page_id) for k in ("id", "entry_page_id"))
                    or str(page.get("menu_id") or "8") != "8"):
                raise ValueError(f"HoYoWiki 代理人详情与请求条目 {entry_page_id} 不匹配")
            return payload
        except Exception as exc:
            last_exc = exc
            retryable = isinstance(exc, _RetryableHoYoWikiError) or is_retryable_http_error(exc)
            if retryable and attempt < max_attempts - 1:
                time.sleep(base_delay * (2**attempt))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return {}


def _verified_core_costs(
    payload: dict[str, Any], entry_page_id: str, name: str, materials: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """繁中页只取同条目核心技 A 至 F 的物品编号和数量。任何一阶无法核对就不合并。"""
    page = (payload.get("data") or {}).get("page") or {}
    title = clean_cjk_name(page.get("name"))
    if (str(page.get("id") or page.get("entry_page_id")) != entry_page_id or str(page.get("menu_id")) != "8"
            or not title or not name or _agent_aliases().resolve_name(title) != _agent_aliases().resolve_name(name)):
        return {}
    costs = []
    for mod in page.get("modules") or []:
        for component in mod.get("components") or []:
            if component.get("component_id") != "agent_talent":
                continue
            data = component.get("data") or {}
            if isinstance(data, str):
                data = json.loads(data)
            costs.extend(row.get("materials") for row in data.get("list") or [] if row.get("title") == "核心技")
    if len(costs) != 1 or not isinstance(costs[0], list):
        return {}
    stages = [_parse_dollar_material_list(stage) for stage in costs[0] if stage]
    if [len(s) for s in stages] != [1, 2, 2, 3, 3, 3]:
        return {}
    core: dict[str, dict[str, Any]] = {}
    for stage in stages:
        if len({str(item.get("ep_id")) for item in stage}) != len(stage):
            return {}
        for item in stage:
            ep_id = str(item.get("ep_id") or "")
            if not materials.get(ep_id, {}).get("name"):
                return {}
            if not _accumulate_material(core, {"ep_id": ep_id, "amount": item.get("amount")},
                                        materials_by_ep_id=materials):
                return {}
    return core if len(core) == 3 and "丁尼" in core else {}


def fetch_hoyowiki_agent_detail(
    entry_page_id: str,
    *,
    materials_by_ep_id: dict[str, dict[str, Any]] | None = None,
    obc_mats_by_norm: dict[str, dict[str, Any]] | None = None,
    terms: dict[str, Any] | None = None,
    proxy: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """拉取并解析 HoYoWiki 单个代理人简体中文详情；中文页为空占位时回退 en-us 仅补图与中文材料。"""
    if not entry_page_id:
        return {}
    url = f"{HOYOWIKI_DETAIL_URL}?entry_page_id={urllib.parse.quote(str(entry_page_id))}"
    zh_headers = {
        "x-rpc-language": "zh-cn",
        "x-rpc-wiki_app": "zzz",
        "Referer": "https://wiki.hoyolab.com/",
        "Origin": "https://wiki.hoyolab.com",
    }
    payload = _fetch_hoyowiki_page_payload(
        url,
        zh_headers,
        entry_page_id=entry_page_id,
        proxy=proxy,
        timeout=timeout,
        max_attempts=4,
    )
    parsed = parse_hoyowiki_agent_detail(
        payload,
        materials_by_ep_id=materials_by_ep_id,
        obc_mats_by_norm=obc_mats_by_norm,
    )
    skills = parsed["skills_info"]
    mindscapes = parsed["mindscapes"]
    needs_en_fallback = (
        not parsed.get("portrait_url")
        or not parsed.get("element_icon_url")
        or not parsed.get("specialty_icon_url")
        or not parsed.get("mindscape_banner_url")
        or len(skills) < 6 or any(not sk["icon_url"] for sk in skills.values())
        or len(mindscapes) < 6 or any(not ms["icon_url"] for ms in mindscapes)
        or parsed["incomplete_material_groups"]
        or not parsed.get("ascension_materials")
        or not all(parsed["skill_material_groups"].values())
    )
    if not needs_en_fallback:
        return parsed

    en_headers = {
        "x-rpc-language": "en-us",
        "x-rpc-wiki_app": "zzz",
        "Referer": "https://wiki.hoyolab.com/",
        "Origin": "https://wiki.hoyolab.com",
    }
    try:
        en_payload = _fetch_hoyowiki_page_payload(
            url,
            en_headers,
            entry_page_id=entry_page_id,
            proxy=proxy,
            timeout=timeout,
            max_attempts=3,
        )
        en_parsed = parse_hoyowiki_agent_detail(
            en_payload,
            materials_by_ep_id=materials_by_ep_id,
            obc_mats_by_norm=obc_mats_by_norm,
        )
    except Exception:
        return parsed

    if not en_parsed:
        return parsed

    for field in (
        "icon_url",
        "portrait_url",
        "portrait_stand_url",
        "mindscape_banner_url",
        "element_icon_url",
        "specialty_icon_url",
        "faction_icon_url",
    ):
        if not parsed.get(field) and en_parsed.get(field):
            parsed[field] = en_parsed[field]

    _merge_bilingual_materials(parsed, en_parsed)

    groups = parsed["skill_material_groups"]
    if (groups["active"] and not groups["core"] and parsed.get("name")
            and materials_by_ep_id and parsed.get("entry_page_id") == entry_page_id):
        # 仅当简中和英文页都没有可用核心技消耗时，再补查一个语言页。
        try:
            tw_payload = _fetch_hoyowiki_page_payload(
                url, {**zh_headers, "x-rpc-language": "zh-tw"}, entry_page_id=entry_page_id,
                proxy=proxy, timeout=min(timeout, 7), max_attempts=2,
            )
            core = _verified_core_costs(tw_payload, entry_page_id, parsed["name"], materials_by_ep_id)
        except (OSError, HTTPException, ValueError, TypeError, AttributeError, _RetryableHoYoWikiError):
            core = {}
        if core:
            groups["core"] = core
            parsed["incomplete_material_groups"].pop("core", None)
            parsed["skill_materials"] = _combine_skill_materials(groups)

    if en_parsed.get("skills_info"):
        skill_map = (terms if terms is not None else load_i18n_terms()).get("skills") or {}
        skill_norm_map = {norm_token(k): v for k, v in skill_map.items()}
        for raw_sk, sk_obj in en_parsed["skills_info"].items():
            zh_sk = skill_map.get(raw_sk) or skill_norm_map.get(norm_token(raw_sk))
            if zh_sk and sk_obj.get("icon_url") and not skills.get(zh_sk, {}).get("icon_url"):
                skills[zh_sk] = {
                    "name": zh_sk,
                    "icon_url": sk_obj["icon_url"],
                }

    en_mindscapes = en_parsed.get("mindscapes") or []
    if len(mindscapes) == len(en_mindscapes) == 6:
        # 只有两页节点齐全才能按序号安全补图，避免缺一个中间节点时其余全部错位。
        for zh_ms, en_ms in zip(mindscapes, en_mindscapes):
            if not zh_ms["icon_url"]:
                zh_ms["icon_url"] = en_ms["icon_url"]
    elif not mindscapes and len(en_mindscapes) == 6:
        parsed["mindscapes"] = [
            {
                "node": f"{idx}画",
                "node_num": idx,
                "title": f"意象影画 {idx}",
                "summary": "",
                "recommended": False,
                "icon_url": str(ms.get("icon_url") or ""),
            }
            for idx, ms in enumerate(en_mindscapes, start=1)
        ]

    if (
        not parsed["material_data_present"]
        and not en_parsed["material_data_present"]
        and not parsed.get("ascension_materials")
        and not parsed.get("skill_materials")
        and bool(
            parsed.get("name")
            or parsed.get("portrait_url")
            or parsed.get("mindscapes")
            or parsed.get("skills_info")
        )
    ):
        parsed["materials_pending_upstream"] = True

    return parsed


# ==================== Layer A3: BWIKI ZZZ Fallback ====================


def _extract_template_kv(wikitext: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in wikitext.splitlines():
        if line.startswith("|") and "=" in line:
            k, v = line[1:].split("=", 1)
            k = k.strip()
            v_clean = re.sub(r"\{\{[^}]+\}\}", "", v)
            v_clean = re.sub(r"<[^>]+>", "", v_clean).strip()
            if k and v_clean:
                out[k] = v_clean
    return out


def fetch_bwiki_agent_fallback(
    char_name: str,
    *,
    proxy: str | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """BWIKI 绝区零 MediaWiki 备用采集（含线程安全节流、重定向追踪与 567/429 频控退避）。"""
    page_title = char_name
    retried = redirected = False
    for _ in range(3):
        wait_bwiki_slot(1.5)
        url = (
            f"{BWIKI_API_URL}?action=parse&page={urllib.parse.quote(page_title)}"
            "&prop=wikitext&format=json"
        )
        try:
            data = http_get_json(
                url,
                headers={"Referer": "https://wiki.biligame.com/zzz/"},
                proxy=proxy,
                timeout=timeout,
            )
        except Exception as exc:
            if is_bwiki_retryable_error(exc) and not retried:
                retried = True
                time.sleep(2.0)
                continue
            return {}

        wt = ((data.get("parse") or {}).get("wikitext") or {}).get("*", "")
        if not wt:
            return {}
        redir = re.match(r"#重定向\s*\[\[([^\]]+)\]\]", wt.strip())
        if redir:
            page_title = redir.group(1).strip()
            if redirected or not _same_agent_title(char_name, page_title):
                return {}
            redirected = True
            continue

        kv = _extract_template_kv(wt)
        identities = [v for v in ((data.get("parse") or {}).get("title"), kv.get("姓名"), kv.get("名称")) if v]
        if not identities or not all(_same_agent_title(char_name, v) for v in identities):
            return {}
        return {
            "en_name": kv.get("英文名称", ""),
            "version": f"v{kv['实装版本']}" if kv.get("实装版本") else "",
            "role_comment": kv.get("角色定位", ""),
            "faction": kv.get("阵营", ""),
        }
    return {}


# ==================== Layer B: Prydwen Next.js App Router RSC ====================


def parse_prydwen_catalog_slugs(html: str) -> list[str]:
    """从 Prydwen ZZZ 角色目录页提取全部角色 slug。"""
    return sorted(set(re.findall(r"/zenless/characters/([a-z0-9-]+)", html or "")))


def fetch_prydwen_catalog_slugs(*, proxy: str | None = None, timeout: float = 20.0) -> list[str]:
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            html = http_get_text(
                PRYDWEN_CHARS_URL,
                headers={"Referer": "https://www.prydwen.gg/"},
                proxy=proxy,
                timeout=timeout,
            )
            slugs = parse_prydwen_catalog_slugs(html)
            if slugs:
                return slugs
            raise RuntimeError("Prydwen ZZZ catalog returned empty slugs")
        except Exception as exc:
            last_exc = exc
            retryable = is_retryable_http_error(exc) or "empty slugs" in str(exc)
            if retryable and attempt < 2:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return []


def _extract_rsc_payload_text(html: str) -> str:
    decoder = json.JSONDecoder()
    parts: list[str] = []
    for match in re.finditer(r'self\.__next_f\.push\(\s*\[\s*1\s*,\s*(?=")', html or ""):
        try:
            chunk, _ = decoder.raw_decode(html, match.end())
        except ValueError:
            continue
        parts.append(chunk)
    return "".join(parts)


def _endgame_stats(html: str) -> list[dict[str, str]]:
    """按列表层级读取面板项。只接受数值所在行，说明段落不能拼到数值后。"""
    rows = []
    groups: list[str] = []
    next_group = ""
    for part in re.split(r"(</?(?:ul|ol)\b[^>]*>)", html, flags=re.I):
        if re.match(r"</(?:ul|ol)\b", part, re.I):
            if groups:
                groups.pop()
            next_group = ""
        elif re.match(r"<(?:ul|ol)\b", part, re.I):
            groups.append(next_group)
            next_group = ""
        else:
            if len(groups) > 1 and not groups[-1]:
                continue  # 数值下面的说明列表，即使含有冒号和数字也不是另一项面板。
            for li in re.split(r"<li\b[^>]*>", part, flags=re.I)[1:]:
                lines = clean_html_text(li.split("</li>", 1)[0]).splitlines()
                if not lines:
                    continue
                label, sep, value = lines[0].partition(":")
                option = re.fullmatch(r"Option\s+\d+\s*\(([^)]+)\)", label.strip(), re.I)
                if option:
                    next_group = {"anomaly teams": "异常队", "crit teams": "暴击队"}.get(
                        option[1].lower(), "可选方案",
                    )
                    continue
                if not sep or not label.strip() or not re.search(r"\d", value):
                    continue
                value = re.sub(r"\s*\([^)]+\)", "", value).strip()
                rows.append({"label": label.strip(), "value": value, "sub": groups[-1] if groups else ""})
    return rows


def parse_prydwen_rsc(html: str) -> dict[str, Any]:
    """纯离线解析 Prydwen ZZZ 角色详情页 SSR/RSC 载荷。"""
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
        if rest.startswith(("[", "{")):
            try:
                parsed_roots.append(json.loads(rest))
            except Exception:
                continue

    global_data: dict[str, Any] = {}
    char_bundle: dict[str, Any] = {}

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if not global_data and "characters" in node and "engines" in node and "driveSets" in node:
                global_data.update(node)
            if not char_bundle and "engineBuilds" in node and "diskBuilds" in node:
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

    def _resolve_ref(val: Any) -> str:
        if isinstance(val, str) and val.startswith("$") and len(val) <= 6:
            ref_id = val[1:]
            ref_txt = rsc_lines.get(ref_id, "")
            return ref_txt
        return str(val or "")

    character_obj = resolve_rsc_value(char_bundle.get("character"), rsc_lines, expect_type=dict)
    endgame_raw = _resolve_ref(character_obj.get("endgameStats"))
    endgame_items = _endgame_stats(endgame_raw)

    analytics_obj = resolve_rsc_value(char_bundle.get("analytics"), rsc_lines, expect_type=dict)
    if analytics_obj:
        analytics_obj = dict(analytics_obj)
        analytics_obj["builds"] = resolve_rsc_value(analytics_obj.get("builds"), rsc_lines, expect_type=dict)
        analytics_obj["shiyuTeamsAll"] = resolve_rsc_value(analytics_obj.get("shiyuTeamsAll"), rsc_lines, expect_type=list)
        analytics_obj["deadlyTeamsAll"] = resolve_rsc_value(analytics_obj.get("deadlyTeamsAll"), rsc_lines, expect_type=list)

    stats_data = resolve_rsc_value(char_bundle.get("statsData"), rsc_lines)
    if not isinstance(stats_data, list):
        stats_data = []

    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return None if value in ("$undefined", "$NaN", "$Infinity", "$-Infinity") else value

    return clean({
        "character": character_obj,
        "tierRatings": resolve_rsc_value(char_bundle.get("tierRatings"), rsc_lines, expect_type=list),
        "statBuilds": resolve_rsc_value(char_bundle.get("statBuilds"), rsc_lines, expect_type=list),
        "diskBuilds": resolve_rsc_value(char_bundle.get("diskBuilds"), rsc_lines, expect_type=list),
        "engineBuilds": resolve_rsc_value(char_bundle.get("engineBuilds"), rsc_lines, expect_type=list),
        "bangboos": resolve_rsc_value(char_bundle.get("bangboos"), rsc_lines, expect_type=list),
        "synergies": resolve_rsc_value(char_bundle.get("synergies"), rsc_lines, expect_type=list),
        "teams": resolve_rsc_value(char_bundle.get("teams"), rsc_lines, expect_type=list),
        "skillOrder": resolve_rsc_value(char_bundle.get("skillOrder"), rsc_lines, expect_type=dict),
        "analytics": analytics_obj,
        "statsData": stats_data,
        "endgameItems": endgame_items,
        "global_characters": resolve_rsc_value(global_data.get("characters"), rsc_lines, expect_type=list),
        "global_engines": resolve_rsc_value(global_data.get("engines"), rsc_lines, expect_type=list),
        "global_drive_sets": resolve_rsc_value(global_data.get("driveSets"), rsc_lines, expect_type=list),
    })


def fetch_prydwen_character(slug: str, *, proxy: str | None = None, timeout: float = 20.0) -> dict[str, Any]:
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
            parsed = parse_prydwen_rsc(html)
            if parsed:
                returned_slug = (parsed.get("character") or {}).get("slug")
                if returned_slug != slug:
                    raise ValueError(f"Prydwen 代理人详情与请求条目 {slug} 不匹配")
                return parsed
            raise RuntimeError(f"Prydwen ZZZ RSC payload empty for {slug}")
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


# ==================== Zero-Token Translation & Assembly ====================


def translate_stat_expr(expr: str, terms: dict[str, Any]) -> str:
    """确定性词条表达式翻译（按最长键优先、忽略大小写替换），零 LLM Token 消耗。"""
    text = str(expr or "").strip()
    if not text:
        return ""

    stat_map: dict[str, str] = terms.get("stats") or {}
    phrase_map: dict[str, str] = terms.get("stat_phrases") or {
        "in statscreen": "面板",
        "in combat": "局内",
        "before combat": "进战前",
        "out of combat": "局外",
        "with sig": "带专武",
        "without sig": "无专武",
        "if needed": "按需",
    }
    # 先把常见比较符与条件词做规范化
    text = re.sub(r"\s*\bif\s+using\b[^)>≥=]*", "", text, flags=re.I)
    text = re.sub(r"\s*>=\s*", " ≥ ", text)
    text = re.sub(r"\s*>\s*", " > ", text)
    text = re.sub(r"\s*=\s*", " = ", text)
    text = re.sub(
        r"\(\s*(?:until\s+|达\s*)([\d,.]+%?)\s+initial\s+([^)]+?)\s*\)",
        r"(初始\2达\1)", text, flags=re.I,
    )
    text = re.sub(r"\(\s*Until\s+([^)]+?)\s*\)", r"(达\1)", text, flags=re.I)
    text = re.sub(r"\baim\s+for\s+([0-9.+%]+)", r"目标 \1", text, flags=re.I)
    text = re.sub(r"\bmax\.\s*(?=\d)", "最高 ", text, flags=re.I)
    text = re.sub(r"\bmin\.\s*(?=\d)", "最低 ", text, flags=re.I)
    text = re.sub(r"\bFlat\s+(?=[\u4e00-\u9fff])", "小", text, flags=re.I)

    for en_phrase in sorted(phrase_map.keys(), key=len, reverse=True):
        zh_phrase = phrase_map[en_phrase]
        pattern = re.compile(r"(?<![A-Za-z])" + re.escape(en_phrase) + r"(?![A-Za-z])", re.I)
        text = pattern.sub(zh_phrase, text)

    for en_key in sorted(stat_map.keys(), key=len, reverse=True):
        zh_val = stat_map[en_key]
        pattern = re.compile(r"(?<![A-Za-z])" + re.escape(en_key) + r"(?![A-Za-z%])", re.I)
        text = pattern.sub(zh_val, text)

    text = re.sub(r"\bFlat\s+(?=[\u4e00-\u9fff])", "小", text, flags=re.I)
    text = re.sub(r"初始\s+(?=[\u4e00-\u9fff])", "初始", text)
    text = re.sub(r"\b(?:and|or)\b", "/", text, flags=re.I)
    text = re.sub(r"\s+\)", ")", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _format_engine_substat(stats_obj: dict[str, Any], terms: dict[str, Any]) -> str:
    raw_stat = str(stats_obj.get("stat") or "").strip()
    val = stats_obj.get("max_special") or stats_obj.get("base_special")
    if not raw_stat:
        return ""
    is_pct = (
        raw_stat in _PERCENT_STATS
        or raw_stat.lower() in {s.lower() for s in _PERCENT_STATS}
        or "DMG" in raw_stat
        or "damage" in raw_stat.lower()
        or "Rate" in raw_stat
        or "Ratio" in raw_stat
    )
    zh_stat = translate_stat_expr(raw_stat, terms)
    if is_pct and zh_stat in {"攻击力", "生命值", "防御力", "暴击率", "暴击伤害", "穿透率", "能量自动回复", "冲击力"}:
        zh_stat = f"{zh_stat}%"
    if val in (None, "", 0):
        return zh_stat
    suffix = "%" if is_pct else ""
    return f"{zh_stat} {val}{suffix}"


def _resolve_prydwen_slug(
    char_name: str,
    obc_agent: dict[str, Any],
    dicts: dict[str, Any],
    prydwen_slugs: list[str],
    terms: dict[str, Any],
) -> str:
    if not prydwen_slugs:
        return ""
    slug_set = set(prydwen_slugs)

    # 1. character_overrides 反查
    for k, zh_v in (terms.get("character_overrides") or {}).items():
        if clean_cjk_name(zh_v) == char_name:
            cand = k.lower().replace(" ", "-")
            if cand in slug_set:
                return cand

    # 2. HoYoWiki EN name 匹配
    agents_en_norm: dict[str, dict[str, Any]] = dicts.get("agents_en_norm") or {}
    slug_by_norm = {norm_token(s): s for s in prydwen_slugs}
    for en_norm, info in agents_en_norm.items():
        if info.get("zh_name") == char_name:
            if en_norm in slug_by_norm:
                return slug_by_norm[en_norm]
            # token 子集匹配（例如 Hoshimi Miyabi -> miyabi）
            candidates = [s for s in prydwen_slugs if _agent_words_match(s, str(info.get("en_name") or ""))]
            if len(candidates) == 1 and len(candidates[0]) >= 3:
                return candidates[0]

    return ""


def _resolve_agent_display_info(
    slug_or_name: str,
    dicts: dict[str, Any],
    global_chars_by_slug: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    raw = str(slug_or_name or "").strip()
    g_char = global_chars_by_slug.get(raw) or {}
    en_name = str(g_char.get("name") or raw).strip()

    agents_en_norm: dict[str, dict[str, Any]] = dicts.get("agents_en_norm") or {}
    obc_by_name = dicts.get("obc_agents_by_name") or {}
    zh = clean_cjk_name(raw)
    obc = obc_by_name.get(zh) or {}
    slug_info = agents_en_norm.get(norm_token(raw))
    name_info = agents_en_norm.get(norm_token(en_name))
    if slug_info and name_info and slug_info.get("zh_name") != name_info.get("zh_name"):
        return {"name": "", "role": "", "avatar_url": ""}
    hit = slug_info or name_info
    if not hit and not obc and not _has_cjk(raw) and re.search(r"[a-z]{3,}", en_name, re.I):
        # 短名只按完整词、相同数字序列且唯一的中文身份匹配。
        matches = {norm_token(v["zh_name"]): v for v in agents_en_norm.values()
                   if v.get("zh_name") and _agent_words_match(en_name, str(v.get("en_name") or ""))}
        if len(matches) == 1:
            hit = next(iter(matches.values()))

    zh_name = (hit or {}).get("zh_name") or (zh if obc else "")
    if not zh_name or detect_english_leak(zh_name):
        return {"name": "", "role": "", "avatar_url": ""}
    obc = obc or (hit or {}).get("obc") or obc_by_name.get(zh_name) or {}
    specialty = obc.get("specialty") or ""
    element = obc.get("element") or ""
    role_desc = " · ".join(x for x in (specialty, element) if x) or "协同队友"
    avatar_url = obc.get("icon_url") or (hit or {}).get("icon_url") or str(g_char.get("smallImage") or "")
    return {
        "name": zh_name,
        "role": role_desc,
        "avatar_url": avatar_url,
    }


def _download_image_png(
    url: str,
    dest_path: Path,
    *,
    referer: str = "https://baike.mihoyo.com/",
    proxy: str | None = None,
    timeout: float = 12.0,
    force: bool = False,
    trim_alpha: bool = False,
) -> bool:
    """下载远程图片并统一经 Pillow 校验转换为 PNG，确保无头浏览器离线加载零破图。"""
    if not url:
        return False
    if not force and dest_path.is_file() and dest_path.stat().st_size > 0:
        return True
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_UA,
            "Referer": referer,
        },
    )
    opener = build_opener(proxy)
    tmp_path = None
    try:
        # 单次限流不能把本轮其余同 URL 图标都写入失败缓存。
        for attempt in range(2):
            try:
                with opener.open(req, timeout=timeout) as resp:
                    raw = resp.read()
                break
            except Exception as exc:
                if attempt or not is_retryable_http_error(exc):
                    raise
                time.sleep(1.0)

        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            if trim_alpha:
                im = trim_transparent_image(im)
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA")
            with tempfile.NamedTemporaryFile(dir=dest_path.parent, suffix=".tmp.png", delete=False) as tmp:
                tmp_path = Path(tmp.name)
                im.save(tmp, format="PNG")
        tmp_path.replace(dest_path)
        return True
    except Exception:
        return False
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _asset_referer(url: str) -> str:
    if "prydwen.gg" in url:
        return "https://www.prydwen.gg/"
    if "hoyoverse.com" in url or "hoyolab.com" in url:
        return "https://wiki.hoyolab.com/"
    return "https://baike.mihoyo.com/"


def _asset_localizer(
    game_paths: GameRuntimePaths | None,
    *,
    proxy: str | None = None,
    url_manifest: dict[str, str] | None = None,
    failed_urls: set[str] | None = None,
) -> AssetLocalizer:
    return AssetLocalizer(
        game_paths,
        url_manifest=url_manifest,
        failed_urls=failed_urls,
        download_fn=lambda u, d, force=False: _download_image_png(
            u,
            d,
            referer=_asset_referer(u),
            proxy=proxy,
            force=force,
            trim_alpha=(d.name == "stand.png"),
        ),
    )


def _parse_pct_float(val: Any) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)", str(val or ""))
    value = float(m.group(1)) if m else 0.0
    return value if math.isfinite(value) else 0.0


def _mindscape_gains(character: dict[str, Any]) -> tuple[str, dict[int, float]]:
    """仅在同一模拟有完整 0～6 画数据时计算逐画增幅，持有率不能当作收益。"""
    data = character.get("data")
    calcs = data.get("calcs_data") if isinstance(data, dict) else None
    if not isinstance(calcs, dict):
        return "", {}
    scope = {"Full Team": "全队", "Solo": "个人"}.get(str(calcs.get("calcs_type")))
    if not scope:
        return "", {}
    try:
        damage = [float(calcs[f"dps_e{i}"]) for i in range(7)]
    except (KeyError, TypeError, ValueError, OverflowError):
        return "", {}
    if not all(math.isfinite(n) and n > 0 for n in damage):
        return "", {}
    gains = {i: (damage[i] / damage[i - 1] - 1) * 100 for i in range(1, 7)}
    if not all(math.isfinite(n) for n in gains.values()):
        return "", {}
    return scope, gains


def assemble_zzz_character(
    obc_agent: dict[str, Any],
    hoyo_detail: dict[str, Any] | None,
    prydwen_data: dict[str, Any] | None,
    bwiki_data: dict[str, Any] | None,
    dicts: dict[str, Any],
    terms: dict[str, Any],
    *,
    template_hash: str = "",
    catalog_update_at: str = "",
    game_paths: GameRuntimePaths | None = None,
    proxy: str | None = None,
    url_manifest: dict[str, str] | None = None,
    failed_urls: set[str] | None = None,
    previous_card: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """零 Token 合并 Layer A + Layer B 数据为标准 ZZZ 卡片 JSON 与 KB Markdown。"""
    hoyo_detail = hoyo_detail if isinstance(hoyo_detail, dict) else {}
    prydwen_data = prydwen_data if isinstance(prydwen_data, dict) else {}
    bwiki_data = bwiki_data if isinstance(bwiki_data, dict) else {}
    localizer = _asset_localizer(game_paths, proxy=proxy, url_manifest=url_manifest, failed_urls=failed_urls)

    p_char_raw = prydwen_data.get("character")
    p_char: dict[str, Any] = p_char_raw if isinstance(p_char_raw, dict) else {}

    char_name = clean_cjk_name(obc_agent.get("name") or hoyo_detail.get("name") or "")
    zh_to_ep = dicts.get("agents_zh_to_ep") or {}
    hoyo_id = str(zh_to_ep.get(char_name) or zh_to_ep.get(norm_token(char_name)) or "")
    # 目录标题、详情标题与条目号独立校验。目录误配时同一个错误 ID 不能为详情背书。
    if hoyo_id and hoyo_detail.get("entry_page_id") and str(hoyo_detail["entry_page_id"]) != hoyo_id:
        raise ValueError(f"HoYoWiki 代理人详情与目录条目 {hoyo_id} 不匹配")
    for title in ((dicts.get("agent_titles_by_ep") or {}).get(hoyo_id), hoyo_detail.get("name")):
        if _has_cjk(title) and not _same_agent_title(char_name, title):
            raise ValueError(f"HoYoWiki 代理人「{title}」与目标「{char_name}」不匹配")
    slug = p_char.get("slug") or ""
    mapped_agent = (dicts.get("agents_en_norm") or {}).get(norm_token(slug)) or {}
    mapped_name = (terms.get("character_overrides") or {}).get(slug) or mapped_agent.get("zh_name")
    if mapped_name and norm_token(mapped_name) != norm_token(char_name):
        raise ValueError(f"Prydwen 代理人「{mapped_name}」与目标「{char_name}」不匹配")
    sname = safe_filename(char_name)
    if p_char.get("upcoming") is True:
        # 预告的立绘与基础属性可单独核对，推荐和测算不能用于正式攻略。
        p_char = {k: p_char[k] for k in ("name", "slug", "rarity", "element", "style", "fullImage", "thumbnailUrl")
                  if k in p_char}
        prydwen_data = {"character": p_char}
    rarity_grade = _known_grade(obc_agent.get("rarity_grade"), p_char.get("rarity"))
    rarity = _GRADE_RARITY.get(rarity_grade, 0)

    element = obc_agent.get("element") or ""
    if not element and p_char:
        el_en = str(p_char.get("element") or "")
        element = (terms.get("elements") or {}).get(el_en, el_en)
    element_key = (terms.get("element_key_map") or {}).get(element, "ice")

    specialty = obc_agent.get("specialty") or ""
    if not specialty and p_char:
        sp_en = str(p_char.get("style") or "")
        specialty = (terms.get("specialties") or {}).get(sp_en, sp_en)

    faction = hoyo_detail.get("faction") or obc_agent.get("faction") or bwiki_data.get("faction") or ""
    version = obc_agent.get("version") or bwiki_data.get("version") or ""

    en_name = str(p_char.get("name") or bwiki_data.get("en_name") or "").upper()
    if not en_name:
        for info in (dicts.get("agents_en_norm") or {}).values():
            if info.get("zh_name") == char_name and info.get("en_name"):
                en_name = str(info["en_name"]).upper()
                break

    # 角色定位标签（零 Token 确定性映射）
    role_tags: list[str] = []
    for tr in prydwen_data.get("tierRatings") or []:
        if not isinstance(tr, dict):
            continue
        cat = str(tr.get("category") or "").strip()
        zh_cat = (terms.get("categories") or {}).get(cat)
        if zh_cat and zh_cat not in role_tags:
            role_tags.append(zh_cat)
    for tag in hoyo_detail.get("attack_types") or []:
        if tag and tag not in role_tags:
            role_tags.append(tag)
    role_tags = role_tags[:3]

    role_comment = hoyo_detail.get("quote") or bwiki_data.get("role_comment") or ""
    if len(role_comment) > 95:
        role_comment = role_comment[:93] + "…"

    # 资产下载与本地化（统一收集，末尾并发下载）
    avatar_url = first_asset_url(
        obc_agent.get("icon_url"), hoyo_detail.get("icon_url"), p_char.get("thumbnailUrl"),
    )
    full_image = first_asset_url(p_char.get("fullImage"))
    portrait_stand_url = first_asset_url(
        hoyo_detail.get("portrait_stand_url"), full_image, hoyo_detail.get("portrait_url"),
    )
    if portrait_stand_url.lower().endswith(".gif") and full_image:
        portrait_stand_url = full_image
    banner = first_asset_url(hoyo_detail.get("mindscape_banner_url"))
    use_banner = bool(banner and portrait_stand_url and banner != portrait_stand_url)

    char_assets: dict[str, str] = {}
    if use_banner:
        localizer.bind(char_assets, "portrait_local", banner, f"assets/chars/{sname}/mindscape.png", redownload_if_untracked=True)
    localizer.bind(char_assets, "portrait_stand_local", portrait_stand_url, f"assets/chars/{sname}/stand.png", redownload_if_untracked=True)
    localizer.bind(char_assets, "avatar_local", avatar_url, f"assets/chars/{sname}/avatar.png", redownload_if_untracked=False)
    for kind, prefix, label in (("element", "elem", element), ("specialty", "spec", specialty)):
        if not label:
            continue
        key = f"{kind}_icon_local"
        rel = f"assets/shared/{prefix}_{hashlib.md5(label.encode('utf-8')).hexdigest()[:8]}.png"
        url = first_asset_url(hoyo_detail.get(f"{kind}_icon_url"))
        if url:
            localizer.bind(char_assets, key, url, rel, redownload_if_untracked=False)
        elif game_paths and (localizer.url_manifest or {}).get(rel):
            # 预告角色可能还没有详情。只复用本游戏同类别、同标签且有来源指纹的共享图标。
            path = game_paths.data_dir / rel
            if (path.is_file() and not path.is_symlink() and path.stat().st_size
                    and path.resolve().is_relative_to(game_paths.assets_dir.resolve())):
                char_assets[key] = rel

    # 从同一角色的模拟数据标出提升最大的节点，不按稀有度预填推荐。
    analytics_raw = prydwen_data.get("analytics")
    analytics: dict[str, Any] = analytics_raw if isinstance(analytics_raw, dict) else {}
    scope, gains = _mindscape_gains(p_char)
    rec_nodes = [n for n in sorted(gains, key=gains.get, reverse=True) if gains[n] > 0][:2]

    mindscapes: list[dict[str, Any]] = []
    raw_ms = index_mindscapes(hoyo_detail.get("mindscapes"))
    for idx in range(1, 7):
        src = raw_ms.get(idx, {})
        ms_item = {
            "node": f"{idx}画",
            "node_num": idx,
            "title": src.get("title") or f"意象影画 {idx}",
            "summary": src.get("summary") or "",
            "recommended": idx in rec_nodes,
            "gain_text": f"{gains[idx]:+.1f}%" if idx in gains else "",
            "icon_local": "",
        }
        icon_url = first_asset_url(src.get("icon_url"))
        path = f"assets/chars/{sname}/m{idx}.png"
        if icon_url and game_paths and (game_paths.data_dir / path).is_file():
            # 旧短表可能把下一阶图标存进本阶。来源不符时分开存放，
            # 防止下载失败复用错图，或整卡升级被拒后破坏旧资料引用。
            fingerprint = compute_url_hash(icon_url)
            if (localizer.url_manifest or {}).get(path) != fingerprint:
                path = f"assets/chars/{sname}/m{idx}_{fingerprint}.png"
        localizer.bind(ms_item, "icon_local", icon_url, path, redownload_if_untracked=True)
        mindscapes.append(ms_item)

    mindscape_summary = ""
    if gains:
        mindscape_summary = f"各画增幅按 Prydwen 模拟的{scope}每秒伤害与上一画对比。"
        if rec_nodes:
            mindscape_summary += "、".join(f"{n}画" for n in rec_nodes) + "提升较大。"
    else:
        snippets = []
        for node in mindscapes[:2]:
            first = re.split(r"[。；]", node["summary"])[0]
            if first and len(first) <= 60 and not first.endswith("…"):
                snippets.append(f"{node['node']} · {first}")
        mindscape_summary = "。".join(snippets)

    # 音擎推荐
    engines_en_norm: dict[str, dict[str, Any]] = dicts.get("engines_en_norm") or {}
    global_engines_by_name = {
        norm_token(e.get("name") or ""): e
        for e in (prydwen_data.get("global_engines") or [])
        if isinstance(e, dict)
    }
    engine_items: list[dict[str, Any]] = []
    # 同名音擎有时先列满精炼再列 1 阶，保持推荐顺序并选取 1 阶作为比较基准。
    engine_builds: dict[str, dict[str, Any]] = {}
    for eb in prydwen_data.get("engineBuilds") or []:
        if not isinstance(eb, dict):
            continue
        key = norm_token(eb.get("Engine") or "")
        if key and (key not in engine_builds or str(eb.get("Dupes")) == "1"):
            engine_builds[key] = eb

    for idx, eb in enumerate(engine_builds.values()):
        en_eng = str(eb.get("Engine") or "").strip()
        mapped = engines_en_norm.get(norm_token(en_eng)) or {}
        zh_eng = mapped.get("zh_name") or en_eng
        g_eng = global_engines_by_name.get(norm_token(en_eng)) or {}
        e_rar_grade = _known_grade((mapped.get("obc") or {}).get("rarity_grade"), g_eng.get("rarity"))
        e_rar = _GRADE_RARITY.get(e_rar_grade, 0)
        pct = _parse_pct_float(eb.get("Percentage_top") or eb.get("Percentage_bottom"))
        dupes = str(eb.get("Dupes") or "").strip()
        phase = f"P{dupes}" if dupes in ("1", "2", "3", "4", "5") else ""
        tier_label = "首选" if idx == 0 else "备选"
        if e_rar_grade:
            tier_label += f" · {e_rar_grade}级"
        if pct:
            tier_label += f" · {pct:.1f}%"

        e_stats_raw = g_eng.get("stats")
        e_stats = e_stats_raw if isinstance(e_stats_raw, dict) else {}
        atk_60 = str(e_stats.get("max_atk") or e_stats.get("base_atk") or "")
        sub_stat = _format_engine_substat(e_stats, terms)
        e_icon_url = mapped.get("icon_url") or str(g_eng.get("image") or "")
        e_hash = hashlib.md5(zh_eng.encode("utf-8")).hexdigest()[:8]

        note_parts = [f"精炼 {phase}"] if phase else []
        if sub_stat:
            note_parts.append(f"副属性 {sub_stat}")
        if pct and idx > 0:
            note_parts.append(f"相对基准输出约 {pct:.1f}%")

        eng_item = {
            "name": zh_eng,
            "rarity": e_rar,
            "rarity_grade": e_rar_grade,
            "tier": tier_label,
            "phase": phase,
            "atk_60": atk_60,
            "main_stat": sub_stat,
            "note": " · ".join(note_parts),
            "icon_local": "",
        }
        localizer.bind(
            eng_item,
            "icon_local",
            e_icon_url,
            f"assets/shared/wengine_{e_hash}.png",
            redownload_if_untracked=False,
        )
        engine_items.append(eng_item)
        if len(engine_items) >= 4:
            break

    order_text = " > ".join(w["name"] for w in engine_items[:3]) if engine_items else "待补充"

    # 技能加点优先级
    skill_map: dict[str, str] = terms.get("skills") or {}
    hoyo_skills = hoyo_detail.get("skills_info") or {}
    # 只有来源明确给出的顺序可标排名。图鉴里其余技能单独保留，不能推断等级或顺序。
    order = prydwen_data.get("skillOrder")
    raw_order = str(order.get("Order") or "") if isinstance(order, dict) else ""
    tokens = [tok.strip() for tok in raw_order.split(",") if tok.strip()]
    ranked = list(dict.fromkeys(skill_map[t] for t in tokens)) if all(t in skill_map for t in tokens) else []
    ordered_skills = ranked + [s for s in dict.fromkeys(skill_map.values()) if s not in ranked and s in hoyo_skills]
    skill_priority: list[dict[str, Any]] = []
    for idx, sk_name in enumerate(ordered_skills, start=1):
        sk_info = hoyo_skills.get(sk_name)
        sk_hash = hashlib.md5(sk_name.encode("utf-8")).hexdigest()[:8]
        sk_item = {
            "name": sk_name,
            "rank": idx if sk_name in ranked else None,
            "level_target": "",
            "icon_local": "",
        }
        localizer.bind(
            sk_item, "icon_local", sk_info.get("icon_url", "") if isinstance(sk_info, dict) else "",
            f"assets/chars/{sname}/skill_{sk_hash}.png", redownload_if_untracked=False,
        )
        skill_priority.append(sk_item)
    skill_prio_text = " > ".join(ranked)

    # 毕业参考面板（零 Token 翻译 Prydwen endgameStats，缺失时回退基础面板）
    grad_items: list[dict[str, Any]] = []
    for eg in prydwen_data.get("endgameItems") or []:
        if not isinstance(eg, dict):
            continue
        zh_lbl = translate_stat_expr(eg.get("label", ""), terms)
        val_txt = translate_stat_expr(eg.get("value", ""), terms)
        if zh_lbl and val_txt:
            grad_items.append({
                "label": zh_lbl,
                "value": val_txt,
                "sub": eg["sub"] if eg.get("sub") in ("异常队", "暴击队", "可选方案") else "实战毕业参考区间",
                "highlight": len(grad_items) < 2,
            })
        if len(grad_items) >= 8:
            break

    b60 = hoyo_detail.get("base_stats_60") or {}
    base_only = not grad_items and bool(b60)
    if base_only:
        for title, label in (("攻击力", "基础攻击"), ("生命值", "基础生命"), ("防御力", "基础防御")):
            value = b60.get(title)
            if value and value != "-":
                grad_items.append({"label": label, "value": value, "sub": "满级突破基础白值",
                                   "highlight": title == "攻击力"})

    # 驱动盘 4 + 2 与 4/5/6 主词条
    discs_en_norm: dict[str, dict[str, Any]] = dicts.get("discs_en_norm") or {}
    global_discs_by_norm = {
        norm_token(d.get("name") or ""): d
        for d in (prydwen_data.get("global_drive_sets") or [])
        if isinstance(d, dict)
    }

    def _build_disc_entry(en_disc: str, kind_tag: str) -> dict[str, Any]:
        mapped = discs_en_norm.get(norm_token(en_disc)) or {}
        zh_disc = mapped.get("zh_name") or clean_cjk_name(en_disc)
        obc_disc = mapped.get("obc") or (dicts.get("obc_discs_by_norm") or {}).get(norm_token(zh_disc)) or {}
        g_disc = global_discs_by_norm.get(norm_token(en_disc)) or {}
        two_pc = obc_disc.get("two_pc") or ""
        if not two_pc:
            raw_p2 = clean_html_text(g_disc.get("piece_2") or "")
            if has_cjk(raw_p2):
                two_pc = raw_p2
            elif raw_p2 and len(raw_p2) <= 40:
                tr_p2 = translate_stat_expr(raw_p2, terms)
                if has_cjk(tr_p2) and not re.search(r"\b[A-Za-z]{3,}\b", tr_p2):
                    two_pc = tr_p2

        four_pc = obc_disc.get("four_pc") or ""
        if not four_pc:
            raw_p4 = clean_html_text(g_disc.get("piece_4") or "")
            if has_cjk(raw_p4):
                four_pc = raw_p4
        if len(four_pc) > 90:
            four_pc = four_pc[:88] + "…"
        d_hash = hashlib.md5(zh_disc.encode("utf-8")).hexdigest()[:8]
        disc_entry = {
            "name": zh_disc,
            "pieces": kind_tag,
            "two_pc": two_pc,
            "four_pc": four_pc,
            "icon_local": "",
        }
        localizer.bind(
            disc_entry,
            "icon_local",
            mapped.get("icon_url") or str(g_disc.get("image") or ""),
            f"assets/shared/disc_{d_hash}.png",
            redownload_if_untracked=False,
        )
        return disc_entry

    four_pc_sets: list[dict[str, Any]] = []
    two_pc_sets: list[dict[str, Any]] = []
    seen_4pc: set[str] = set()
    seen_2pc: set[str] = set()
    for idx, db in enumerate(prydwen_data.get("diskBuilds") or []):
        if not isinstance(db, dict):
            continue
        s4 = str(db.get("Set") or "").strip()
        if s4 and norm_token(s4) not in seen_4pc and len(four_pc_sets) < 2:
            seen_4pc.add(norm_token(s4))
            pct4 = _parse_pct_float(db.get("Percentage"))
            tag4 = f"4件套首选 · {pct4:.0f}%" if idx == 0 and pct4 else "4件套推荐"
            four_pc_sets.append(_build_disc_entry(s4, tag4))
        for sk_field in ("Set_small_1", "Set_small_2", "Set_small_3"):
            raw_small = str(db.get(sk_field) or "")
            for part in raw_small.split(","):
                p_name = part.strip()
                if p_name and norm_token(p_name) not in seen_2pc and len(two_pc_sets) < 3:
                    seen_2pc.add(norm_token(p_name))
                    two_pc_sets.append(_build_disc_entry(p_name, "2件套优选"))

    stat_builds = prydwen_data.get("statBuilds") or []
    sb0 = stat_builds[0] if stat_builds and isinstance(stat_builds[0], dict) else {}
    main_stats: list[dict[str, str]] = []
    for slot_key, slot_label in (("Disk_4", "4号位"), ("Disk_5", "5号位"), ("Disk_6", "6号位")):
        val = translate_stat_expr(sb0.get(slot_key, ""), terms)
        if val:
            main_stats.append({"slot": slot_label, "stat": val})

    sub_stats: list[str] = []
    sub_stat_separators: list[str] = []
    raw_subs = translate_stat_expr(sb0.get("Substats", ""), terms)
    if raw_subs:
        tokens = re.split(r"\s*([>≥=]+)(?![^()]*\))\s*", raw_subs)
        for i in range(0, len(tokens), 2):
            stat = tokens[i].strip()
            if stat and stat not in sub_stats:
                if sub_stats:
                    sub_stat_separators.append(tokens[i - 1])
                sub_stats.append(stat)
                if len(sub_stats) == 5:
                    break

    # 推荐邦布（优先高频配队中出现的邦布）
    bangboos_en_norm: dict[str, dict[str, Any]] = dicts.get("bangboos_en_norm") or {}
    prydwen_bangboos_by_slug = {
        str(b.get("slug") or ""): b
        for b in (prydwen_data.get("bangboos") or [])
        if isinstance(b, dict)
    }
    shiyu_teams = analytics.get("shiyuTeamsAll")
    deadly_teams = analytics.get("deadlyTeamsAll")
    shiyu_list = [t for t in shiyu_teams if isinstance(t, dict)] if isinstance(shiyu_teams, list) else []
    deadly_list = [t for t in deadly_teams if isinstance(t, dict)] if isinstance(deadly_teams, list) else []

    team_bangboo_slugs: list[str] = []
    for t_row in shiyu_list + deadly_list:
        bs = str(t_row.get("bangboo") or "").strip()
        if bs and bs not in team_bangboo_slugs:
            team_bangboo_slugs.append(bs)

    ordered_bangboo_objs: list[dict[str, Any]] = []
    for bs in team_bangboo_slugs:
        if bs in prydwen_bangboos_by_slug:
            ordered_bangboo_objs.append(prydwen_bangboos_by_slug[bs])
    for b in prydwen_data.get("bangboos") or []:
        if isinstance(b, dict) and b not in ordered_bangboo_objs:
            ordered_bangboo_objs.append(b)

    bangboo_items: list[dict[str, Any]] = []
    seen_bangboos: set[str] = set()
    for b in ordered_bangboo_objs:
        b_en = str(b.get("name") or "").strip()
        b_slug = str(b.get("slug") or "").strip()
        mapped = bangboos_en_norm.get(norm_token(b_en)) or bangboos_en_norm.get(norm_token(b_slug)) or {}
        zh_b = mapped.get("zh_name") or b_en
        if not zh_b or zh_b in seen_bangboos:
            continue
        seen_bangboos.add(zh_b)
        b_rar = _known_grade((mapped.get("obc") or {}).get("rarity_grade"), b.get("rarity"))
        b_hash = hashlib.md5(zh_b.encode("utf-8")).hexdigest()[:8]
        bb_item = {"name": zh_b, "rarity": b_rar, "icon_local": ""}
        localizer.bind(
            bb_item,
            "icon_local",
            mapped.get("icon_url") or str(b.get("thumbnailUrl") or ""),
            f"assets/shared/bangboo_{b_hash}.png",
            redownload_if_untracked=False,
        )
        bangboo_items.append(bb_item)
        if len(bangboo_items) >= 4:
            break

    # 推荐配队方案
    global_chars_by_slug = {
        str(c.get("slug") or ""): c
        for c in (prydwen_data.get("global_characters") or [])
        if isinstance(c, dict)
    }
    team_items: list[dict[str, Any]] = []
    seen_team_keys: set[tuple[str, ...]] = set()

    def _add_team(member_slugs: list[str], bangboo_slug: str, tag: str, note: str) -> None:
        candidates = []
        for ms in member_slugs:
            if ms == char_name:
                info = {"name": char_name, "avatar_url": avatar_url,
                        "role": " · ".join(x for x in (specialty, element) if x)}
            else:
                info = _resolve_agent_display_info(ms, dicts, global_chars_by_slug)
            if not info["name"]:
                return
            candidates.append(info)
        if not full_team(candidates, char_name):
            return
        t_key = tuple(sorted(norm_token(m["name"]) for m in candidates))
        if t_key in seen_team_keys:
            return
        seen_team_keys.add(t_key)

        # 全队身份校验通过后才处理头像，避免无效候选写入同名素材。
        resolved_members = []
        for info in sorted(candidates, key=lambda m: norm_token(m["name"]) != norm_token(char_name)):
            m_sname = safe_filename(info["name"])
            mem_obj = {"name": info["name"], "role": info["role"], "avatar_local": ""}
            localizer.bind(
                mem_obj,
                "avatar_local",
                info["avatar_url"],
                f"assets/chars/{m_sname}/avatar.png",
                redownload_if_untracked=False,
            )
            resolved_members.append(mem_obj)

        bb_obj: dict[str, Any] | None = None
        if bangboo_slug:
            raw_bb = str(bangboo_slug).strip()
            p_bb = prydwen_bangboos_by_slug.get(raw_bb) or {}
            bb_mapped = (
                bangboos_en_norm.get(norm_token(raw_bb))
                or (bangboos_en_norm.get(norm_token(p_bb.get("name") or "")) if p_bb else None)
                or {}
            )
            obc_bb = (
                bb_mapped.get("obc")
                or (dicts.get("obc_bangboos_by_norm") or {}).get(norm_token(raw_bb))
                or {}
            )
            bb_name = bb_mapped.get("zh_name") or obc_bb.get("name") or raw_bb
            bb_icon_url = (
                bb_mapped.get("icon_url")
                or obc_bb.get("icon_url")
                or str(p_bb.get("thumbnailUrl") or "")
            )
            bb_hash = hashlib.md5(bb_name.encode("utf-8")).hexdigest()[:8]
            if bb_name and not detect_english_leak(bb_name):
                bb_obj = {"name": bb_name, "icon_local": ""}
                localizer.bind(
                    bb_obj,
                    "icon_local",
                    bb_icon_url,
                    f"assets/shared/bangboo_{bb_hash}.png",
                    redownload_if_untracked=False,
                )

        team_items.append(
            {
                "name": " · ".join(m["name"] for m in resolved_members),
                "tag": tag,
                "members": resolved_members,
                "bangboo": bb_obj,
                "note": note,
            }
        )

    raw_analytics_teams: list[tuple[str, dict[str, Any]]] = []
    for t in shiyu_list:
        raw_analytics_teams.append(("式舆防卫战", t))
    for t in deadly_list:
        raw_analytics_teams.append(("危局强袭战", t))

    def usage_rate(team: dict) -> float:
        try:
            value = float(team.get("app_rate") or 0)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        return value if 0 <= value <= 100 else 0.0

    raw_analytics_teams.sort(key=lambda x: usage_rate(x[1]), reverse=True)

    for mode_name, t in raw_analytics_teams:
        slugs = [str(t.get("char_one") or ""), str(t.get("char_two") or ""), str(t.get("char_three") or "")]
        rate = usage_rate(t)
        tag = f"{mode_name} · {rate:.1f}%" if rate else mode_name
        note = f"实战高登场阵容（{mode_name}样本使用率 {rate:.2f}%）。" if rate else f"{mode_name}常用搭配阵容。"
        _add_team(slugs, str(t.get("bangboo") or ""), tag, note)
        if len(team_items) >= 4:
            break

    # 若实战统计配队不足，使用 Prydwen 编辑推荐配队（prydwen_data["teams"]）
    if len(team_items) < 4 and prydwen_data.get("teams"):
        default_bb = bangboo_items[0]["name"] if bangboo_items else ""
        for t_idx, t_row in enumerate(prydwen_data.get("teams") or [], start=1):
            if len(team_items) >= 4:
                break
            if not isinstance(t_row, dict):
                continue
            slot_lists: list[list[str]] = []
            for mk in ("Member_1", "Member_2", "Member_3"):
                tokens = [x.strip() for x in str(t_row.get(mk) or "").split(",") if x.strip()]
                if tokens:
                    slot_lists.append(tokens)
            primary_slugs = [toks[0] for toks in slot_lists]
            if len(primary_slugs) < 2:
                continue
            primary_norm_set = {norm_token(s) for s in primary_slugs}
            alt_names: list[str] = []
            for toks in slot_lists:
                for alt in toks[1:]:
                    if norm_token(alt) in primary_norm_set:
                        continue
                    alt_info = _resolve_agent_display_info(alt, dicts, global_chars_by_slug)
                    alt_zh = alt_info["name"]
                    if alt_zh and not detect_english_leak(alt_zh) and alt_zh not in alt_names:
                        alt_names.append(alt_zh)
                    if len(alt_names) >= 3:
                        break
                if len(alt_names) >= 3:
                    break
            note = (
                f"推荐协同配队（可替换位：{' / '.join(alt_names)}）。"
                if alt_names
                else "推荐协同配队方案。"
            )
            _add_team(primary_slugs, default_bb, f"推荐配队 #{t_idx}", note)

    # 若统计配队不足，使用 Prydwen synergies 组合成备用配队
    if len(team_items) < 2 and prydwen_data.get("synergies"):
        syn_groups = [
            [x.strip() for x in str(s.get("Synergy") or "").split(",") if x.strip()]
            for s in prydwen_data["synergies"]
            if isinstance(s, dict)
        ]
        syn_groups = [g for g in syn_groups if g]
        if syn_groups:
            first_mate = syn_groups[0][0]
            second_mate = syn_groups[1][0] if len(syn_groups) > 1 else (syn_groups[0][1] if len(syn_groups[0]) > 1 else "")
            if first_mate and second_mate:
                bb_slug = bangboo_items[0]["name"] if bangboo_items else ""
                _add_team([char_name, first_mate, second_mate], bb_slug, "机制协同推荐", "基于核心特性与额外能力触发条件搭配。")

    # 材料图标本地化
    def _localize_mats(mat_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out_mats: list[dict[str, Any]] = []
        for m in mat_list:
            if not isinstance(m, dict) or not m.get("name"):
                continue
            m_name = m["name"]
            m_hash = hashlib.md5(m_name.encode("utf-8")).hexdigest()[:8]
            mat_item = {
                "name": m_name,
                "count": int(m.get("count") or 0),
                "rarity": int(m.get("rarity") or 0),
                "icon_local": "",
            }
            localizer.bind(
                mat_item,
                "icon_local",
                m.get("icon_url", ""),
                f"assets/shared/mat_{m_hash}.png",
                redownload_if_untracked=False,
            )
            out_mats.append(mat_item)
        return out_mats

    asc_mats = _localize_mats(hoyo_detail.get("ascension_materials") or [])
    sk_mats = _localize_mats(hoyo_detail.get("skill_materials") or [])

    localizer.flush(max_workers=6, save_manifest=(url_manifest is None))
    if game_paths is not None and (
        not char_assets.get("portrait_stand_local") or portrait_stand_url in localizer.failed_urls
    ):
        char_assets["portrait_stand_local"] = ""
        # 预告页可能临时撤回大图。只复用本角色、同条目、标准路径下的原立绘。
        stand = f"assets/chars/{sname}/stand.png"
        path = game_paths.data_dir / stand
        if (previous_card and obc_agent.get("content_id")
                and not has_profile_mismatch("zzz", previous_card, file_stem=sname)
                and str((previous_card.get("meta") or {}).get("entry_id")) == str(obc_agent["content_id"])
                and (previous_card.get("character") or {}).get("name") == char_name
                and previous_card["character"].get("portrait_stand_local") == stand
                and path.is_file() and path.stat().st_size and not path.is_symlink()
                and path.resolve().is_relative_to(game_paths.assets_dir.resolve())):
            char_assets["portrait_stand_local"] = stand
        else:
            # 候选大图使用自己的 URL 指纹。失败的主图不能为来路不明的旧文件背书。
            for alt in (full_image, first_asset_url(hoyo_detail.get("portrait_url"))):
                if not alt or alt == portrait_stand_url or alt in localizer.failed_urls or alt == banner:
                    continue
                localizer.bind(char_assets, "portrait_stand_local", alt, stand, redownload_if_untracked=True)
                localizer.flush(save_manifest=(url_manifest is None))
                if alt not in localizer.failed_urls and char_assets.get("portrait_stand_local"):
                    break
                char_assets["portrait_stand_local"] = ""
            if not char_assets.get("portrait_stand_local") and char_assets.get("avatar_local"):
                char_assets["portrait_stand_local"] = char_assets["avatar_local"]

    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    card_json: dict[str, Any] = {
        "meta": {
            "game_id": "zzz",
            "entry_id": str(obc_agent.get("content_id") or ""),
            "hoyowiki_id": hoyo_id,
            "zzz_guide_version": 1,
            "profile_name": char_name,
            "catalog_update_at": catalog_update_at or obc_agent.get("update_at") or "",
            "template_hash": template_hash,
            "schema_version": SCHEMA_VERSION,
            "fetched_at": fetched_at,
        },
        "character": {
            "name": char_name,
            "en_name": en_name,
            "title": f"代理人 · {faction}" if faction else "代理人",
            "version": version,
            "rarity": rarity,
            "rarity_grade": rarity_grade,
            "element": element,
            "element_key": element_key,
            "specialty": specialty,
            "faction": faction,
            "role_tags": role_tags,
            "role_comment": role_comment,
            "portrait_local": char_assets.get("portrait_local") or char_assets.get("portrait_stand_local", ""),
            "portrait_stand_local": char_assets.get("portrait_stand_local", ""),
            "show_bg_splash": bool(use_banner and char_assets.get("portrait_local") and char_assets.get("portrait_stand_local")),
            "avatar_local": char_assets.get("avatar_local", ""),
            "element_icon_local": char_assets.get("element_icon_local", ""),
            "specialty_icon_local": char_assets.get("specialty_icon_local", ""),
            "mindscapes": mindscapes,
            "mindscape_summary": mindscape_summary,
        },
        "w_engines": {
            "order_text": order_text,
            "note": "精炼阶数与相对输出按来源列示，未标注时不作推断。",
            "items": engine_items,
        },
        "skills": {
            "priority_text": skill_prio_text,
            "priority": skill_priority,
        },
        "graduation_stats": {
            "base_only": base_only,
            "note": "60级基础面板" if base_only else "参考 60 级满突破实战面板推荐区间，具体数值随队伍与驱动盘副词条浮动。",
            "items": grad_items,
        },
        "drive_discs": {
            "four_pc": four_pc_sets,
            "two_pc": two_pc_sets,
            "main_stats": main_stats,
            "sub_stats": sub_stats,
            "sub_stat_separators": sub_stat_separators,
        },
        "bangboos": {
            "items": bangboo_items,
        },
        "teams": {
            "general_note": hoyo_detail.get("team_condition") or "配队时优先满足代理人的额外能力触发条件。",
            "items": team_items,
        },
        "materials": {
            "ascension_60": asc_mats,
            "skill_upgrade": sk_mats,
            "summary_note": "注：技能材料按核心技满级(F) + 3 项常用主动技能满级估算，实际按需分配可更节省。",
        },
    }

    if hoyo_detail.get("materials_pending_upstream") and not asc_mats and not sk_mats:
        card_json["meta"]["hoyowiki_materials_pending"] = True
    elif (asc_mats or sk_mats) and "skill_material_groups" in hoyo_detail:
        incomplete = set(hoyo_detail.get("incomplete_material_groups") or [])
        partial = []
        if not asc_mats or "ascension" in incomplete:
            partial.append("ascension_60")
        if incomplete.intersection(("active", "core")) or not all(hoyo_detail["skill_material_groups"].values()):
            partial.append("skill_upgrade")
        if partial:
            card_json["meta"]["hoyowiki_materials_partial"] = partial
            labels = {"ascension_60": "晋升", "skill_upgrade": "技能与核心技"}
            missing = "、".join(labels[key] for key in partial)
            card_json["materials"]["summary_note"] = f"{missing}材料尚未收齐，所列数量仅含已核实部分。"

    steps = {}
    partial_keys = card_json["meta"].get("hoyowiki_materials_partial") or []
    if "ascension_60" not in partial_keys:
        steps["ascension_60"] = {"晋升": hoyo_detail.get("ascension_steps") or []}
    if "skill_upgrade" not in partial_keys:
        groups = hoyo_detail.get("skill_material_groups") or {}
        steps["skill_upgrade"] = {
            "核心技": [counts(list((groups.get("core") or {}).values()))],
            "主动技能": [counts(list((groups.get("active") or {}).values()))],
        }
    attach_steps("zzz", card_json["materials"], steps)
    # 有的页面只列一个等级和汇总量。保留原有补抓条件，但库存不能据此宣称已备齐。
    if (asc_mats and hoyo_detail.get("has_ascension_levels")
            and "ascension_60" not in card_json["materials"].get("steps", {})):
        card_json["meta"]["hoyowiki_ascension_unverified"] = True

    if hoyo_detail.get("unnumbered_mindscapes") or (hoyo_detail.get("mindscapes") and not raw_ms):
        card_json["meta"]["mindscapes_partial"] = True
    if guide_gaps(card_json):
        card_json["meta"]["guide_pending"] = True
    quality_issues = evaluate_card_quality("zzz", card_json)
    card_json["meta"]["quality_issues"] = quality_issues
    card_json["meta"]["degraded"] = bool(quality_issues)

    kb_md = build_zzz_kb_markdown(card_json)
    return card_json, kb_md


def full_team(members: Any, owner: str) -> bool:
    if not isinstance(members, list) or len(members) != 3:
        return False
    names = {norm_token(m.get("name")) for m in members if isinstance(m, dict)}
    return len(names) == 3 and "" not in names and norm_token(owner) in names


def guide_gaps(card: dict[str, Any]) -> list[str]:
    """用实际推荐判断就绪。通用触发条件、未排序的技能名和重复队员不算攻略。"""
    missing = []
    skills = card.get("skills") or {}
    if not (str(skills.get("priority_text") or "").strip() and skills.get("priority")):
        missing.append("skill_priority")
    if not any(isinstance(w, dict) and w.get("name") for w in (card.get("w_engines") or {}).get("items") or []):
        missing.append("w_engines")
    discs = card.get("drive_discs") or {}
    if not (any(isinstance(d, dict) and d.get("name") for d in discs.get("four_pc") or [])
            or any(isinstance(m, dict) and m.get("stat") for m in discs.get("main_stats") or [])):
        missing.append("drive_discs")
    character = card.get("character") or {}
    allow_unpublished = not (card.get("meta") or {}).get("mindscapes_partial")
    if "mindscapes" in character and mindscapes_incomplete(character["mindscapes"], allow_unpublished=allow_unpublished):
        missing.append("mindscapes")
    own = character.get("name")
    teams = (card.get("teams") or {}).get("items") or []
    if not any(isinstance(team, dict) and full_team(team.get("members"), own) for team in teams):
        missing.append("teams")
    return missing


def build_zzz_kb_markdown(card_json: dict[str, Any]) -> str:
    """生成可供知识库检索的绝区零代理人攻略 Markdown。"""
    ch = card_json.get("character") or {}
    we = card_json.get("w_engines") or {}
    sk = card_json.get("skills") or {}
    dd = card_json.get("drive_discs") or {}
    bb = card_json.get("bangboos") or {}
    tm = card_json.get("teams") or {}

    lines = [
        f"# {ch.get('name', '')}（绝区零代理人一图流攻略）",
        "",
        *([f"- **稀有度**：{ch['rarity_grade']} 级"] if ch.get("rarity_grade") else []),
        f"- **属性**：{ch.get('element', '')}",
        f"- **特性**：{ch.get('specialty', '')}",
        f"- **阵营**：{ch.get('faction', '')}",
        f"- **版本**：{ch.get('version', '')}",
    ]
    if ch.get("role_comment"):
        lines.extend(["", ch["role_comment"]])
    node_lines = []
    for m in ch.get("mindscapes") or []:
        if str(m.get("title") or "").startswith("意象影画 ") and not (m.get("summary") or m.get("gain_text")):
            continue
        rec = "【推荐】" if m.get("recommended") else ""
        gain = f"（{m['gain_text']}）" if m.get("gain_text") else ""
        node_lines.append(f"- **{m.get('node')} · {m.get('title')}**{gain}{rec}：{m.get('summary', '')}")
    if node_lines:
        lines.extend(["", "## 意象影画", ch.get("mindscape_summary", ""), *node_lines])

    if (card_json.get("meta") or {}).get("guide_pending"):
        lines.extend(["", "当前仅列出已核实的资料，完整攻略待补充。"])
    if we.get("items"):
        lines.extend(["", "## 音擎推荐", f"- 推荐顺序：{we.get('order_text', '')}"])
    for w in we.get("items") or []:
        lines.append(f"- **{w.get('name')}**（{w.get('tier')}）：{w.get('note', '')}")

    if sk.get("priority_text"):
        lines.extend(["", "## 技能加点", f"- 优先级：{sk.get('priority_text', '')}"])
    if any(dd.values()):
        lines.extend(["", "## 驱动盘配置"])
    for d in dd.get("four_pc") or []:
        lines.append(f"- 4件套：{d.get('name')}（4件套：{d.get('four_pc', '')}）")
    if dd.get("two_pc"):
        lines.append("- 2件套优选：" + "、".join(d.get("name", "") for d in dd["two_pc"]))
    for ms in dd.get("main_stats") or []:
        lines.append(f"- {ms.get('slot')}：{ms.get('stat')}")
    if dd.get("sub_stats"):
        separators = dd.get("sub_stat_separators") or []
        parts = [dd["sub_stats"][0]]
        for i, stat in enumerate(dd["sub_stats"][1:]):
            parts.extend([separators[i] if i < len(separators) else ">", stat])
        lines.append("- 副词条：" + " ".join(parts))

    if bb.get("items"):
        lines.extend(["", "## 推荐邦布", "- " + "、".join(x["name"] + (f"({x['rarity']})" if x.get("rarity") else "") for x in bb["items"])])

    if tm.get("items"):
        lines.extend(["", "## 推荐配队"])
    if tm.get("items") and tm.get("general_note"):
        lines.append(tm["general_note"])
    for t in tm.get("items") or []:
        b_txt = f" | 邦布：{t['bangboo']['name']}" if t.get("bangboo") else ""
        lines.append(f"- **{t.get('name')}**（{t.get('tag', '')}{b_txt}）：{t.get('note', '')}")

    materials = card_json.get("materials") or {}
    for key, title in (("ascension_60", "晋升材料"), ("skill_upgrade", "技能与核心技材料")):
        if materials.get(key):
            lines.extend(["", f"## {title}"])
            lines.extend(f"- {m['name']} × {m['count']}" for m in materials[key] if m.get("count"))
    if (materials.get("ascension_60") or materials.get("skill_upgrade")) and materials.get("summary_note"):
        lines.append(materials["summary_note"])

    return "\n".join(lines).strip() + "\n"
