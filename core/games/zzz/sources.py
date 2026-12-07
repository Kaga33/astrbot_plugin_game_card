"""《绝区零》三层零 Token 混合数据源采集、中英词典映射与标准化拼装（零 AstrBot 依赖）。"""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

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

OBC_CATALOG_URL = (
    "https://act-api-takumi-static.mihoyo.com/common/blackboard/zzz_wiki/v1/home/content/list"
    "?app_sn=zzz_wiki&channel_id=2"
)
HOYOWIKI_LIST_URL = "https://sg-wiki-api.hoyolab.com/hoyowiki/zzz/wapi/get_entry_page_list"
HOYOWIKI_DETAIL_URL = "https://sg-wiki-api-static.hoyolab.com/hoyowiki/zzz/wapi/entry_page"
BWIKI_API_URL = "https://wiki.biligame.com/zzz/api.php"
PRYDWEN_CHARS_URL = "https://www.prydwen.gg/zenless/characters/"
PRYDWEN_CHAR_URL = "https://www.prydwen.gg/zenless/characters/{slug}"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SCHEMA_VERSION = 2
I18N_TERMS_PATH = Path(__file__).resolve().parent / "i18n_terms.json"

_PERCENT_STATS = frozenset(
    {
        "Attack",
        "Attack%",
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
        "HP%",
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

_SKILL_TARGET_BY_RANK = ("Lv.11~12", "Lv.11", "Lv.9~11", "Lv.7~9", "Lv.1~7")

_MATERIAL_RARITY_KEYWORDS = [
    (5, ["笼中", "高维数据", "仓鼠笼", "浊蚀", "终幕", "狂信", "铁律", "星徽"]),
    (4, ["先行者", "掌控者", "特化", "统治者", "裁决者", "破局者", "认证章", "组件"]),
    (3, ["丁尼", "进阶", "高阶", "正式"]),
    (2, ["初阶", "基础"]),
]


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
                rarity_str = tags.get("稀有度", "S").upper()
                rarity = 5 if rarity_str == "S" else 4
                result["agents"].append(
                    {
                        "content_id": cid,
                        "name": name,
                        "raw_title": raw_title,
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
                        "rarity_grade": tags.get("稀有度", "A").upper(),
                        "icon_url": str(it.get("icon") or ""),
                    }
                )
        elif ch_id == 45:
            for it in items:
                name = clean_cjk_name(it.get("title") or "")
                if not name:
                    continue
                tags = _parse_obc_filter_tags(it.get("ext"), "c_45")
                rar = tags.get("稀有度", "A").upper()
                result["w_engines"].append(
                    {
                        "content_id": str(it.get("content_id") or ""),
                        "name": name,
                        "rarity_grade": rar,
                        "rarity": 5 if rar == "S" else (4 if rar == "A" else 3),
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
                rar_str = tags.get("稀有度", "B").upper()
                rar_num = 5 if rar_str == "S" else (4 if rar_str == "A" else 3)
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
    """拉取米游社观测枢绝区零全量目录。"""
    payload = http_get_json(
        OBC_CATALOG_URL,
        headers={"Referer": "https://baike.mihoyo.com/"},
        proxy=proxy,
        timeout=timeout,
    )
    return parse_obc_catalog(payload)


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
    for page_num in range(1, 15):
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
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.0 * (2**attempt))
        if last_exc is not None:
            raise last_exc
        lst = ((data.get("data") or {}).get("list")) or []
        if not lst:
            break
        items.extend(lst)
        if len(lst) < 50:
            break
    return items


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
                    if not p_name:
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
        zn = norm_token(zh_name)
        if len(zn) < 2:
            return None
        cands = [
            obj
            for obj in obc_by_norm.values()
            if clean_cjk_name(obj.get("name") or "").startswith(f"{zh_name}·")
            or clean_cjk_name(obj.get("name") or "").startswith(f"{zh_name}&")
            or norm_token(obj.get("name") or "").startswith(zn)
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
            mapping[norm_token(en_name)] = info
        return mapping

    agents_map = _pair_category("agents", obc_agents_by_norm, allow_prefix=True)
    hoyo_en_agents_by_norm = {
        norm_token(x.get("name") or ""): x
        for x in (hoyo_lists.get("agents") or {}).get("en") or []
        if x.get("entry_page_id") and x.get("name")
    }
    # 补充 character_overrides 静态映射与单语 HoYoWiki 条目对齐
    for k, zh_target in (terms.get("character_overrides") or {}).items():
        nk = norm_token(k)
        canonical_zh = clean_cjk_name(zh_target)
        obc_hit = obc_agents_by_name.get(canonical_zh) or obc_agents_by_norm.get(norm_token(canonical_zh))
        existing = dict(agents_map.get(nk) or {})
        if not existing or not existing.get("entry_page_id"):
            # 反查 HoYoWiki ep_id（含前缀匹配如 星徽·比利 -> 星徽·比利·奇德 / 卢西娅 -> 卢西娅·艾洛温）
            for v in list(agents_map.values()):
                v_zh = v.get("zh_name") or ""
                if v_zh and (v_zh == canonical_zh or canonical_zh.startswith(v_zh)):
                    if not existing:
                        existing = dict(v)
                    else:
                        existing.setdefault("entry_page_id", v.get("entry_page_id") or "")
                        if not existing.get("entry_page_id"):
                            existing["entry_page_id"] = v.get("entry_page_id") or ""
                        if not existing.get("icon_url"):
                            existing["icon_url"] = v.get("icon_url") or ""
                        if not existing.get("en_name"):
                            existing["en_name"] = v.get("en_name") or ""
                    break
        if not existing.get("entry_page_id"):
            en_hit = hoyo_en_agents_by_norm.get(nk)
            if not en_hit:
                tokens = [t for t in re.split(r"[^a-z0-9]+", str(k or "").lower()) if len(t) >= 3]
                for en_k, en_item in hoyo_en_agents_by_norm.items():
                    if tokens and all(t in en_k for t in tokens):
                        en_hit = en_item
                        break
            if en_hit:
                existing["entry_page_id"] = str(en_hit.get("entry_page_id") or "")
                existing.setdefault("en_name", str(en_hit.get("name") or k))
                if not existing.get("icon_url"):
                    existing["icon_url"] = str(en_hit.get("icon_url") or "")
        agents_map[nk] = {
            "zh_name": canonical_zh,
            "en_name": existing.get("en_name") or k,
            "entry_page_id": existing.get("entry_page_id") or "",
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

    agents_zh_to_ep: dict[str, str] = {}
    for v in agents_map.values():
        zh_n = v.get("zh_name")
        ep = v.get("entry_page_id")
        if zh_n and ep:
            agents_zh_to_ep[zh_n] = ep
            agents_zh_to_ep.setdefault(norm_token(zh_n), ep)

    return {
        "agents_en_norm": agents_map,
        "agents_zh_to_ep": agents_zh_to_ep,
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
    """解析 HoYoWiki '$[{...}]$' 格式材料条目。"""
    if isinstance(raw_item, dict):
        return [raw_item]
    if isinstance(raw_item, list):
        out: list[dict[str, Any]] = []
        for sub in raw_item:
            out.extend(_parse_dollar_material_list(sub))
        return out
    if not isinstance(raw_item, str):
        return []
    s = raw_item.strip()
    if s.startswith("$") and s.endswith("$"):
        s = s[1:-1].strip()
    if not s:
        return []
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
        if isinstance(parsed, dict):
            return [parsed]
    except Exception:
        pass
    return []


def infer_material_rarity(name: str, obc_mats_by_norm: dict[str, dict[str, Any]] | None = None) -> int:
    if obc_mats_by_norm:
        hit = obc_mats_by_norm.get(norm_token(name))
        if hit and hit.get("rarity"):
            return int(hit["rarity"])
    for r, kws in _MATERIAL_RARITY_KEYWORDS:
        if any(k in (name or "") for k in kws):
            return r
    return 3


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
) -> None:
    ep_id = str(entry.get("ep_id") or "").strip()
    amount = int(entry.get("amount") or 0) * multiplier
    if amount <= 0:
        return

    resolved = (materials_by_ep_id or {}).get(ep_id) if ep_id else None
    raw_name = _normalize_zzz_material_name(entry.get("nickname") or entry.get("name") or "")
    resolved_name = _normalize_zzz_material_name((resolved or {}).get("name") or "")
    name = resolved_name or raw_name
    if not name or has_japanese_kana(name):
        return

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


def _sort_material_list(bucket: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items = list(bucket.values())
    items.sort(key=lambda x: (x["name"] == "丁尼", -int(x.get("rarity") or 3), -int(x.get("count") or 0), x["name"]))
    return items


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
        return str((vtypes[0] or {}).get("icon") or "") if vtypes else ""

    def _first_filter_val(key: str) -> str:
        vals = (filter_vals.get(key) or {}).get("values") or []
        return str(vals[0] or "") if vals else ""

    desc_text = clean_html_text(page.get("desc") or "")
    quote_lines = [ln for ln in desc_text.splitlines() if ln and not ln.startswith("——")]
    quote = quote_lines[0] if quote_lines else ""
    if len(quote) > 80:
        quote = quote[:78] + "…"

    base_info: dict[str, str] = {}
    mindscapes: list[dict[str, Any]] = []
    skills_info: dict[str, dict[str, Any]] = {}
    portrait_stand_url = ""
    portrait_url = str(page.get("header_img_url") or "")
    base_stats_60: dict[str, str] = {}
    ascension_bucket: dict[str, dict[str, Any]] = {}
    skill_bucket: dict[str, dict[str, Any]] = {}

    for mod in page.get("modules") or []:
        mod_name = str(mod.get("name") or "")
        for comp in mod.get("components") or []:
            cid = comp.get("component_id")
            raw_d = comp.get("data") or ""
            if not raw_d:
                continue
            try:
                cdata = json.loads(raw_d) if isinstance(raw_d, str) else raw_d
            except Exception:
                continue
            if not isinstance(cdata, dict):
                continue

            if cid == "baseInfo":
                for row in cdata.get("list") or []:
                    k = str(row.get("key") or "").strip()
                    vals = row.get("value") or []
                    if k and vals:
                        base_info[k] = clean_html_text(str(vals[0]))

            elif cid == "gallery_character":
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
                if not portrait_stand_url and cdata.get("pic"):
                    portrait_stand_url = str(cdata["pic"])

            elif cid == "summaryList" and ("影画" in mod_name or len(cdata.get("list") or []) == 6):
                for idx, ms in enumerate(cdata.get("list") or [], start=1):
                    ms_name = clean_cjk_name(ms.get("name") or f"{idx}画")
                    ms_desc = clean_html_text(ms.get("desc") or "").replace("\n", " ")
                    if len(ms_desc) > 90:
                        ms_desc = ms_desc[:88] + "…"
                    mindscapes.append(
                        {
                            "node": f"{idx}画",
                            "node_num": idx,
                            "title": ms_name,
                            "summary": ms_desc,
                            "recommended": False,
                            "icon_url": str(ms.get("icon_url") or ""),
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
                    for mat_raw in row.get("materials") or []:
                        for entry in _parse_dollar_material_list(mat_raw):
                            _accumulate_material(
                                ascension_bucket,
                                entry,
                                materials_by_ep_id=materials_by_ep_id,
                                obc_mats_by_norm=obc_mats_by_norm,
                            )

            elif cid == "agent_talent":
                active_skill_count = 0
                for sk in cdata.get("list") or []:
                    sk_title = clean_cjk_name(sk.get("title") or "")
                    if not sk_title:
                        continue
                    skills_info[sk_title] = {
                        "name": sk_title,
                        "icon_url": str(sk.get("icon_url") or ""),
                    }
                    mats = sk.get("materials") or []
                    is_core = "核心" in sk_title
                    if is_core:
                        for entry in _parse_dollar_material_list(mats):
                            _accumulate_material(
                                skill_bucket,
                                entry,
                                materials_by_ep_id=materials_by_ep_id,
                                obc_mats_by_norm=obc_mats_by_norm,
                            )
                    elif active_skill_count == 0 and mats:
                        # 5 个主动技能消耗相同，按常用 3 项核心主动技能升满（×3）汇总参考用量
                        active_skill_count += 1
                        for entry in _parse_dollar_material_list(mats):
                            _accumulate_material(
                                skill_bucket,
                                entry,
                                multiplier=3,
                                materials_by_ep_id=materials_by_ep_id,
                                obc_mats_by_norm=obc_mats_by_norm,
                            )

    if not portrait_stand_url:
        portrait_stand_url = portrait_url
    if not portrait_url:
        portrait_url = portrait_stand_url

    return {
        "name": clean_cjk_name(page.get("name") or ""),
        "icon_url": str(page.get("icon_url") or ""),
        "portrait_url": portrait_url,
        "portrait_stand_url": portrait_stand_url,
        "element_icon_url": _first_filter_icon("agent_stats"),
        "specialty_icon_url": _first_filter_icon("agent_specialties"),
        "faction_icon_url": _first_filter_icon("agent_faction"),
        "faction": base_info.get("阵营") or _first_filter_val("agent_faction"),
        "quote": quote,
        "mindscapes": mindscapes[:6],
        "skills_info": skills_info,
        "base_stats_60": base_stats_60,
        "ascension_materials": _sort_material_list(ascension_bucket)[:7],
        "skill_materials": _sort_material_list(skill_bucket)[:7],
    }


class _RetryableHoYoWikiError(RuntimeError):
    """HoYoWiki 接口限流或瞬态空页，触发指数退避重试。"""


def _fetch_hoyowiki_page_payload(
    url: str,
    headers: dict[str, str],
    *,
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
            if not isinstance(page, dict) or not page:
                raise _RetryableHoYoWikiError("HoYoWiki returned empty page payload")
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
        proxy=proxy,
        timeout=timeout,
        max_attempts=4,
    )
    parsed = parse_hoyowiki_agent_detail(
        payload,
        materials_by_ep_id=materials_by_ep_id,
        obc_mats_by_norm=obc_mats_by_norm,
    )
    zh_page_ok = bool(parsed)
    en_page_ok = False
    needs_en_fallback = (
        not parsed.get("portrait_url")
        or not parsed.get("skills_info")
        or not parsed.get("mindscapes")
        or (not parsed.get("ascension_materials") and not parsed.get("skill_materials"))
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
            proxy=proxy,
            timeout=timeout,
            max_attempts=3,
        )
        en_parsed = parse_hoyowiki_agent_detail(
            en_payload,
            materials_by_ep_id=materials_by_ep_id,
            obc_mats_by_norm=obc_mats_by_norm,
        )
        en_page_ok = bool(en_parsed)
    except Exception:
        return parsed

    if not en_parsed:
        return parsed

    for field in (
        "icon_url",
        "portrait_url",
        "portrait_stand_url",
        "element_icon_url",
        "specialty_icon_url",
        "faction_icon_url",
    ):
        if not parsed.get(field) and en_parsed.get(field):
            parsed[field] = en_parsed[field]

    if not parsed.get("ascension_materials"):
        parsed["ascension_materials"] = [
            m for m in en_parsed.get("ascension_materials") or [] if _has_cjk(m.get("name", ""))
        ]
    if not parsed.get("skill_materials"):
        parsed["skill_materials"] = [
            m for m in en_parsed.get("skill_materials") or [] if _has_cjk(m.get("name", ""))
        ]

    if not parsed.get("skills_info") and en_parsed.get("skills_info"):
        skill_map = (terms if terms is not None else load_i18n_terms()).get("skills") or {}
        skill_norm_map = {norm_token(k): v for k, v in skill_map.items()}
        mapped_skills: dict[str, dict[str, Any]] = {}
        for raw_sk, sk_obj in en_parsed["skills_info"].items():
            zh_sk = skill_map.get(raw_sk) or skill_norm_map.get(norm_token(raw_sk))
            if zh_sk and zh_sk not in mapped_skills:
                mapped_skills[zh_sk] = {
                    "name": zh_sk,
                    "icon_url": sk_obj.get("icon_url") or "",
                }
        parsed["skills_info"] = mapped_skills

    if not parsed.get("mindscapes") and en_parsed.get("mindscapes"):
        parsed["mindscapes"] = [
            {
                "node": f"{idx}画",
                "node_num": idx,
                "title": f"意象影画 {idx}",
                "summary": "",
                "recommended": False,
                "icon_url": str(ms.get("icon_url") or ""),
            }
            for idx, ms in enumerate(en_parsed["mindscapes"][:6], start=1)
        ]

    if (
        zh_page_ok
        and en_page_ok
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
    for attempt in range(2):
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
            if is_bwiki_retryable_error(exc) and attempt == 0:
                time.sleep(2.0)
                continue
            return {}

        wt = ((data.get("parse") or {}).get("wikitext") or {}).get("*", "")
        if not wt:
            return {}
        redir = re.match(r"#重定向\s*\[\[([^\]]+)\]\]", wt.strip())
        if redir:
            page_title = redir.group(1).strip()
            continue

        kv = _extract_template_kv(wt)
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
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html or "", re.S)
    parts: list[str] = []
    for chunk in chunks:
        try:
            parts.append(json.loads(f'"{chunk}"'))
        except Exception:
            parts.append(chunk)
    return "".join(parts)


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
        if len(rest) > 500 and rest.startswith(("[", "{")):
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
    endgame_items: list[dict[str, str]] = []
    for li in re.findall(r"<li>(.*?)</li>", endgame_raw, flags=re.I | re.S):
        txt = clean_html_text(li).replace("\n", " ").strip()
        if ":" in txt:
            lbl, val = txt.split(":", 1)
            val = val.strip()
            sub = ""
            m_paren = re.search(r"\(([^)]+)\)", val)
            if m_paren:
                sub = m_paren.group(1).strip()
                val = re.sub(r"\s*\([^)]+\)", "", val).strip()
            endgame_items.append({"label": lbl.strip(), "value": val, "sub": sub})

    analytics_obj = resolve_rsc_value(char_bundle.get("analytics"), rsc_lines, expect_type=dict)
    if analytics_obj:
        analytics_obj = dict(analytics_obj)
        analytics_obj["builds"] = resolve_rsc_value(analytics_obj.get("builds"), rsc_lines, expect_type=dict)
        analytics_obj["shiyuTeamsAll"] = resolve_rsc_value(analytics_obj.get("shiyuTeamsAll"), rsc_lines, expect_type=list)
        analytics_obj["deadlyTeamsAll"] = resolve_rsc_value(analytics_obj.get("deadlyTeamsAll"), rsc_lines, expect_type=list)

    stats_data = resolve_rsc_value(char_bundle.get("statsData"), rsc_lines)
    if not isinstance(stats_data, list):
        stats_data = []

    return {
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
    }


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
    text = re.sub(r"\s*>=\s*", " ≥ ", text)
    text = re.sub(r"\s*>\s*", " > ", text)
    text = re.sub(r"\s*=\s*", " = ", text)
    text = re.sub(r"\s*\bif\s+using\b[^)]*", "", text, flags=re.I)
    text = re.sub(r"\(\s*Until\s+([^)]+?)\s*\)", r"(达\1)", text, flags=re.I)
    text = re.sub(r"\baim\s+for\s+([0-9.+%]+)", r"目标 \1", text, flags=re.I)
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
            en_tokens = [t for t in re.split(r"[^a-z0-9]+", str(info.get("en_name") or "").lower()) if len(t) >= 3]
            for s in prydwen_slugs:
                s_parts = s.split("-")
                if any(tok in s_parts for tok in en_tokens):
                    return s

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
    hit = agents_en_norm.get(norm_token(raw)) or agents_en_norm.get(norm_token(en_name))
    if not hit:
        tokens = [t for t in re.split(r"[^a-z0-9]+", en_name.lower()) if len(t) >= 3]
        for v in agents_en_norm.values():
            v_en = str(v.get("en_name") or "").lower()
            if tokens and all(t in v_en for t in tokens):
                hit = v
                break

    obc = (hit or {}).get("obc") or {}
    zh_name = (hit or {}).get("zh_name") or clean_cjk_name(raw)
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
    try:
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
        return dest_path.is_file() and dest_path.stat().st_size > 0
    except Exception:
        return False


def _asset_referer(url: str) -> str:
    if "prydwen.gg" in url:
        return "https://www.prydwen.gg/"
    if "hoyoverse.com" in url or "hoyolab.com" in url:
        return "https://wiki.hoyolab.com/"
    return "https://baike.mihoyo.com/"


def _localize_asset(
    url: str,
    rel_path: str,
    game_paths: GameRuntimePaths | None,
    *,
    proxy: str | None = None,
    url_manifest: dict[str, str] | None = None,
    failed_urls: set[str] | None = None,
    redownload_if_untracked: bool | None = None,
) -> str:
    if not url or game_paths is None:
        return ""
    dest = game_paths.data_dir / rel_path
    existing_ok = dest.is_file() and dest.stat().st_size > 0
    if failed_urls is not None and url in failed_urls:
        return rel_path if existing_ok else ""
    manifest_path = game_paths.assets_dir / ".url_manifest.json"
    local_manifest = url_manifest if url_manifest is not None else load_url_manifest(manifest_path)
    if redownload_if_untracked is None:
        redownload_if_untracked = rel_path.endswith(("/portrait.png", "/stand.png"))
    need_download = should_redownload_asset(
        dest,
        url,
        local_manifest,
        rel_path,
        redownload_if_untracked=redownload_if_untracked,
    )
    if not need_download and existing_ok:
        seed_url_manifest_entry(local_manifest, rel_path, url)
        if url_manifest is None:
            save_url_manifest(manifest_path, local_manifest)
        return rel_path
    ok = _download_image_png(
        url,
        dest,
        referer=_asset_referer(url),
        proxy=proxy,
        force=need_download,
    )
    if ok:
        update_url_manifest_entry(
            None if url_manifest is not None else manifest_path,
            local_manifest,
            rel_path,
            url,
        )
        return rel_path
    if failed_urls is not None:
        failed_urls.add(url)
    if existing_ok:
        return rel_path
    return ""


def _parse_pct_float(val: Any) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)", str(val or ""))
    return float(m.group(1)) if m else 0.0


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
) -> tuple[dict[str, Any], str]:
    """零 Token 合并 Layer A + Layer B 数据为标准 ZZZ 卡片 JSON 与 KB Markdown。"""
    hoyo_detail = hoyo_detail if isinstance(hoyo_detail, dict) else {}
    prydwen_data = prydwen_data if isinstance(prydwen_data, dict) else {}
    bwiki_data = bwiki_data if isinstance(bwiki_data, dict) else {}
    localizer = AssetLocalizer(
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

    p_char_raw = prydwen_data.get("character")
    p_char: dict[str, Any] = p_char_raw if isinstance(p_char_raw, dict) else {}

    char_name = clean_cjk_name(obc_agent.get("name") or hoyo_detail.get("name") or "")
    sname = re.sub(r'[\\/:*?"<>|]+', "_", char_name).strip()
    rarity_grade = str(obc_agent.get("rarity_grade") or p_char.get("rarity") or "S").upper()
    rarity = 5 if rarity_grade == "S" else 4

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
    for tag in (specialty, element):
        if tag and tag not in role_tags:
            role_tags.append(tag)
    role_tags = role_tags[:3]

    role_comment = hoyo_detail.get("quote") or bwiki_data.get("role_comment") or ""
    if len(role_comment) > 95:
        role_comment = role_comment[:93] + "…"

    # 资产下载与本地化（统一收集，末尾并发下载）
    portrait_url = hoyo_detail.get("portrait_url") or str(p_char.get("fullImage") or "") or obc_agent.get("icon_url", "")
    portrait_stand_url = hoyo_detail.get("portrait_stand_url") or str(p_char.get("fullImage") or "") or portrait_url
    if portrait_stand_url.lower().endswith(".gif") and p_char.get("fullImage"):
        portrait_stand_url = str(p_char["fullImage"])
    avatar_url = obc_agent.get("icon_url") or hoyo_detail.get("icon_url") or str(p_char.get("thumbnailUrl") or "")

    el_hash = hashlib.md5(element.encode("utf-8")).hexdigest()[:8] if element else "none"
    sp_hash = hashlib.md5(specialty.encode("utf-8")).hexdigest()[:8] if specialty else "none"
    char_assets: dict[str, str] = {}
    localizer.bind(char_assets, "portrait_local", portrait_url, f"assets/chars/{sname}/portrait.png", redownload_if_untracked=True)
    localizer.bind(char_assets, "portrait_stand_local", portrait_stand_url, f"assets/chars/{sname}/stand.png", redownload_if_untracked=True)
    localizer.bind(char_assets, "avatar_local", avatar_url, f"assets/chars/{sname}/avatar.png", redownload_if_untracked=False)
    localizer.bind(char_assets, "element_icon_local", hoyo_detail.get("element_icon_url", ""), f"assets/shared/elem_{el_hash}.png", redownload_if_untracked=False)
    localizer.bind(char_assets, "specialty_icon_local", hoyo_detail.get("specialty_icon_url", ""), f"assets/shared/spec_{sp_hash}.png", redownload_if_untracked=False)

    # 影画 1~6 与推荐节点（基于 Prydwen 持有率或默认关键节点）
    analytics_raw = prydwen_data.get("analytics")
    analytics: dict[str, Any] = analytics_raw if isinstance(analytics_raw, dict) else {}
    an_builds_raw = analytics.get("builds")
    an_builds: dict[str, Any] = an_builds_raw if isinstance(an_builds_raw, dict) else {}
    rec_nodes: set[int] = set()
    if an_builds:
        app_vals = [(n, float(an_builds.get(f"app_{n}") or 0.0)) for n in (1, 2, 4, 6)]
        app_vals.sort(key=lambda x: x[1], reverse=True)
        for n, val in app_vals[:2]:
            if val >= 4.0:
                rec_nodes.add(n)
    if not rec_nodes:
        rec_nodes = {1, 2, 6} if rarity_grade == "S" else {2, 4, 6}

    mindscapes: list[dict[str, Any]] = []
    raw_ms = hoyo_detail.get("mindscapes") or []
    for idx in range(1, 7):
        raw_src = raw_ms[idx - 1] if idx - 1 < len(raw_ms) else {}
        src = raw_src if isinstance(raw_src, dict) else {}
        ms_item = {
            "node": f"{idx}画",
            "node_num": idx,
            "title": src.get("title") or f"意象影画 {idx}",
            "summary": src.get("summary") or "",
            "recommended": idx in rec_nodes,
            "icon_local": "",
        }
        localizer.bind(
            ms_item,
            "icon_local",
            src.get("icon_url", ""),
            f"assets/chars/{sname}/m{idx}.png",
            redownload_if_untracked=False,
        )
        mindscapes.append(ms_item)

    rec_str = " / ".join(f"{n}画" for n in sorted(rec_nodes))
    mindscape_summary = (
        f"推荐关键影画：{rec_str}（{'0画机制完整，按预算补强' if rarity_grade == 'S' else 'A级推荐逐步补高影画'}）。"
    )

    # 音擎推荐
    engines_en_norm: dict[str, dict[str, Any]] = dicts.get("engines_en_norm") or {}
    global_engines_by_name = {
        norm_token(e.get("name") or ""): e
        for e in (prydwen_data.get("global_engines") or [])
        if isinstance(e, dict)
    }
    engine_items: list[dict[str, Any]] = []
    seen_engines: set[str] = set()

    for idx, eb in enumerate(prydwen_data.get("engineBuilds") or []):
        if not isinstance(eb, dict):
            continue
        en_eng = str(eb.get("Engine") or "").strip()
        if not en_eng or norm_token(en_eng) in seen_engines:
            continue
        seen_engines.add(norm_token(en_eng))
        mapped = engines_en_norm.get(norm_token(en_eng)) or {}
        zh_eng = mapped.get("zh_name") or en_eng
        g_eng = global_engines_by_name.get(norm_token(en_eng)) or {}
        e_rar_grade = str((mapped.get("obc") or {}).get("rarity_grade") or g_eng.get("rarity") or ("S" if idx == 0 and rarity_grade == "S" else "A")).upper()
        e_rar = 5 if e_rar_grade == "S" else (4 if e_rar_grade == "A" else 3)
        pct = _parse_pct_float(eb.get("Percentage_top") or eb.get("Percentage_bottom"))
        dupes = int(eb.get("Dupes") or 1)

        if idx == 0 and pct >= 99.0:
            tier_label = f"专武首推 · {e_rar_grade}级"
        elif e_rar_grade == "S":
            tier_label = f"S级优选 · {pct:.1f}%" if pct else "S级优选"
        else:
            tier_label = f"{e_rar_grade}级替代 · {pct:.1f}%" if pct else f"{e_rar_grade}级替代"

        e_stats_raw = g_eng.get("stats")
        e_stats = e_stats_raw if isinstance(e_stats_raw, dict) else {}
        atk_60 = str(e_stats.get("max_atk") or e_stats.get("base_atk") or "")
        sub_stat = _format_engine_substat(e_stats, terms)
        e_icon_url = mapped.get("icon_url") or str(g_eng.get("image") or "")
        e_hash = hashlib.md5(zh_eng.encode("utf-8")).hexdigest()[:8]

        note_parts = [f"精炼 P{dupes}"]
        if sub_stat:
            note_parts.append(f"副属性 {sub_stat}")
        if pct and idx > 0:
            note_parts.append(f"相对专武输出约 {pct:.1f}%")

        eng_item = {
            "name": zh_eng,
            "rarity": e_rar,
            "rarity_grade": e_rar_grade,
            "tier": tier_label,
            "phase": f"P{dupes}",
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
    ordered_skills: list[str] = ["核心技"]
    skill_order_raw = prydwen_data.get("skillOrder")
    skill_order_obj = skill_order_raw if isinstance(skill_order_raw, dict) else {}
    raw_order = str(skill_order_obj.get("Order") or "")
    for tok in raw_order.split(","):
        zh_sk = skill_map.get(tok.strip())
        if zh_sk and zh_sk not in ordered_skills:
            ordered_skills.append(zh_sk)
    for fallback_sk in ("普通攻击", "特殊技", "连携技", "支援技", "闪避"):
        if fallback_sk not in ordered_skills:
            ordered_skills.append(fallback_sk)

    skill_priority: list[dict[str, Any]] = []
    for idx, sk_name in enumerate(ordered_skills[:6], start=1):
        sk_info_raw = hoyo_skills.get(sk_name)
        sk_info = sk_info_raw if isinstance(sk_info_raw, dict) else {}
        sk_hash = hashlib.md5(sk_name.encode("utf-8")).hexdigest()[:8]
        lvl_target = "核心 F" if sk_name == "核心技" else _SKILL_TARGET_BY_RANK[min(idx - 2, len(_SKILL_TARGET_BY_RANK) - 1)]
        sk_item = {
            "name": sk_name,
            "rank": idx,
            "level_target": lvl_target,
            "icon_local": "",
        }
        localizer.bind(
            sk_item,
            "icon_local",
            sk_info.get("icon_url", ""),
            f"assets/chars/{sname}/skill_{sk_hash}.png",
            redownload_if_untracked=False,
        )
        skill_priority.append(sk_item)
    skill_prio_text = " > ".join(s["name"] for s in skill_priority[:4])

    # 毕业参考面板（零 Token 翻译 Prydwen endgameStats，缺失时回退基础面板）
    grad_items: list[dict[str, Any]] = []
    priority_labels = ("攻击力", "贯穿力", "暴击率", "暴击伤害", "异常精通", "异常掌控", "冲击力", "能量自动回复", "生命值")
    translated_endgame: list[dict[str, str]] = []
    for eg in prydwen_data.get("endgameItems") or []:
        if not isinstance(eg, dict):
            continue
        zh_lbl = translate_stat_expr(eg.get("label", ""), terms)
        val_txt = str(eg.get("value") or "").strip()
        if zh_lbl and val_txt:
            translated_endgame.append({"label": zh_lbl, "value": val_txt, "sub": "实战毕业参考区间"})
    translated_endgame.sort(
        key=lambda x: priority_labels.index(x["label"]) if x["label"] in priority_labels else 99
    )
    for idx, item in enumerate(translated_endgame[:4]):
        grad_items.append(
            {
                "label": item["label"],
                "value": item["value"],
                "sub": item["sub"],
                "highlight": idx < 2,
            }
        )

    b60 = hoyo_detail.get("base_stats_60") or {}
    if not grad_items and b60:
        grad_items = [
            {"label": "60级基础攻击", "value": b60.get("攻击力", "-"), "sub": "满级突破基础白值", "highlight": True},
            {"label": "60级基础生命", "value": b60.get("生命值", "-"), "sub": "满级突破基础白值", "highlight": False},
            {"label": "60级基础防御", "value": b60.get("防御力", "-"), "sub": "满级突破基础白值", "highlight": False},
            {"label": "初始双暴面板", "value": "5% / 50%", "sub": "不含音擎与驱动盘加成", "highlight": False},
        ]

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
    raw_subs = translate_stat_expr(sb0.get("Substats", ""), terms)
    if raw_subs:
        for tok in re.split(r"\s*[>≥=]+\s*", raw_subs):
            t = tok.strip()
            if t and t not in sub_stats:
                sub_stats.append(t)
        sub_stats = sub_stats[:5]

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
        b_rar = str((mapped.get("obc") or {}).get("rarity_grade") or b.get("rarity") or "S").upper()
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
        resolved_members: list[dict[str, Any]] = []
        for ms in member_slugs:
            if not ms:
                continue
            info = _resolve_agent_display_info(ms, dicts, global_chars_by_slug)
            m_sname = re.sub(r'[\\/:*?"<>|]+', "_", info["name"]).strip()
            mem_obj = {"name": info["name"], "role": info["role"], "avatar_local": ""}
            localizer.bind(
                mem_obj,
                "avatar_local",
                info["avatar_url"],
                f"assets/chars/{m_sname}/avatar.png",
                redownload_if_untracked=False,
            )
            resolved_members.append(mem_obj)
        # 确保当前主角色排在首位
        resolved_members.sort(key=lambda m: 0 if m["name"] == char_name else 1)
        resolved_members = resolved_members[:3]
        if len(resolved_members) < 2:
            return
        t_key = tuple(sorted(m["name"] for m in resolved_members))
        if t_key in seen_team_keys:
            return
        seen_team_keys.add(t_key)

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
            if bb_name:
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
    raw_analytics_teams.sort(key=lambda x: float((x[1] or {}).get("app_rate") or 0.0), reverse=True)

    for mode_name, t in raw_analytics_teams:
        slugs = [str(t.get("char_one") or ""), str(t.get("char_two") or ""), str(t.get("char_three") or "")]
        rate = float(t.get("app_rate") or 0.0)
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
                    if alt_zh and alt_zh not in alt_names:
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
                "rarity": int(m.get("rarity") or 3),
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

    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    card_json: dict[str, Any] = {
        "meta": {
            "game_id": "zzz",
            "entry_id": str(obc_agent.get("content_id") or ""),
            "hoyowiki_id": str(
                (dicts.get("agents_zh_to_ep") or {}).get(char_name)
                or (dicts.get("agents_zh_to_ep") or {}).get(norm_token(char_name))
                or ""
            ),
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
            "portrait_local": char_assets.get("portrait_local", ""),
            "portrait_stand_local": char_assets.get("portrait_stand_local", ""),
            "show_bg_splash": bool(
                portrait_url and portrait_stand_url and portrait_url != portrait_stand_url
            )
            if (portrait_url and portrait_stand_url)
            else False,
            "avatar_local": char_assets.get("avatar_local", ""),
            "element_icon_local": char_assets.get("element_icon_local", ""),
            "specialty_icon_local": char_assets.get("specialty_icon_local", ""),
            "mindscapes": mindscapes,
            "mindscape_summary": mindscape_summary,
        },
        "w_engines": {
            "order_text": order_text,
            "note": "默认按 P1（精炼1阶）面板对比；下位 A 级音擎可满精炼作为过渡。",
            "items": engine_items,
        },
        "skills": {
            "priority_text": skill_prio_text,
            "priority": skill_priority,
        },
        "graduation_stats": {
            "note": "参考 60 级满突破实战面板推荐区间，具体数值随队伍与驱动盘副词条浮动。",
            "items": grad_items,
        },
        "drive_discs": {
            "four_pc": four_pc_sets,
            "two_pc": two_pc_sets,
            "main_stats": main_stats,
            "sub_stats": sub_stats,
        },
        "bangboos": {
            "items": bangboo_items,
        },
        "teams": {
            "general_note": "优先满足代理人额外能力（同属性 / 同阵营 / 同特性）的 3 人协同编队。",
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

    quality_issues = evaluate_card_quality("zzz", card_json)
    card_json["meta"]["quality_issues"] = quality_issues
    card_json["meta"]["degraded"] = bool(quality_issues)

    kb_md = build_zzz_kb_markdown(card_json)
    return card_json, kb_md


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
        f"- **稀有度**：{ch.get('rarity_grade', 'S')} 级",
        f"- **属性**：{ch.get('element', '')}",
        f"- **特性**：{ch.get('specialty', '')}",
        f"- **阵营**：{ch.get('faction', '')}",
        f"- **版本**：{ch.get('version', '')}",
        "",
        "## 意象影画",
        ch.get("mindscape_summary", ""),
    ]
    for m in ch.get("mindscapes") or []:
        rec = "【推荐】" if m.get("recommended") else ""
        lines.append(f"- **{m.get('node')} · {m.get('title')}**{rec}：{m.get('summary', '')}")

    lines.extend(["", "## 音擎推荐", f"- 推荐顺序：{we.get('order_text', '')}"])
    for w in we.get("items") or []:
        lines.append(f"- **{w.get('name')}**（{w.get('tier')}）：{w.get('note', '')}")

    lines.extend(["", "## 技能加点", f"- 优先级：{sk.get('priority_text', '')}"])
    lines.extend(["", "## 驱动盘配置"])
    for d in dd.get("four_pc") or []:
        lines.append(f"- 4件套：{d.get('name')}（4件套：{d.get('four_pc', '')}）")
    if dd.get("two_pc"):
        lines.append("- 2件套优选：" + "、".join(d.get("name", "") for d in dd["two_pc"]))
    for ms in dd.get("main_stats") or []:
        lines.append(f"- {ms.get('slot')}：{ms.get('stat')}")
    if dd.get("sub_stats"):
        lines.append("- 副词条：" + " > ".join(dd["sub_stats"]))

    if bb.get("items"):
        lines.extend(["", "## 推荐邦布", "- " + "、".join(f"{x['name']}({x['rarity']})" for x in bb["items"])])

    lines.extend(["", "## 推荐配队"])
    for t in tm.get("items") or []:
        b_txt = f" | 邦布：{t['bangboo']['name']}" if t.get("bangboo") else ""
        lines.append(f"- **{t.get('name')}**（{t.get('tag', '')}{b_txt}）：{t.get('note', '')}")

    return "\n".join(lines).strip() + "\n"
