"""库街区《鸣潮》WIKI 角色图鉴与攻略同步引擎（不依赖 AstrBot）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import time
from collections import OrderedDict
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

from PIL import Image
from playwright.sync_api import sync_playwright

from .aliases import AliasResolver, safe_filename
from .paths import (
    RuntimePaths,
    ensure_runtime_dirs,
    get_runtime_paths,
)
from .renderer import (
    create_jinja_env,
    get_template_hash,
    render_card_png,
    render_local_cards,
    render_single_json,
)

HOME_URL = "https://wiki.kurobbs.com/mc/home"
SCHEMA_VERSION = 2

ELEMENT_KEY_MAP = {
    "衍射": "spectro",
    "湮灭": "havoc",
    "热熔": "fusion",
    "冷凝": "glacio",
    "导电": "electro",
    "气动": "aero",
}

SKILL_ATTR_MAP = {
    "2": "气动",
    "3": "导电",
    "4": "冷凝",
    "5": "热熔",
    "6": "衍射",
    "7": "湮灭",
}

MATERIAL_RARITY_KEYWORDS = [
    (5, ["全频", "回音", "异构", "忆中沉金", "岁时", "冥扉", "鸢尾", "深洋"]),
    (4, ["高频", "残响", "极化", "指尖", "选择", "谎言", "碑文", "金羊毛", "海蚀碎晶"]),
    (3, ["中频", "余音", "活性", "贝币"]),
    (2, ["低频", "缺损", "惰性"]),
]

CANONICAL_SKILLS = [
    ("固有技能", "全解锁", "固有技能"),
    ("共鸣回路", "Lv.10", "共鸣回路"),
    ("共鸣解放", "Lv.8~10", "共鸣解放"),
    ("变奏技能", "Lv.8~10", "变奏技能"),
    ("共鸣技能", "Lv.6~8", "共鸣技能"),
    ("常态攻击", "Lv.1~6", "常态攻击"),
]


def safe_int(val: Any, default: int = 5) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def clean_html_text(html: str) -> str:
    if not html:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
    text = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def html_to_markdown(html: str) -> str:
    """Convert Kuro Wiki rich HTML into clean, chunk-friendly Markdown."""
    if not html:
        return ""
    text = html
    text = re.sub(r"<img[^>]*>", "", text, flags=re.I)
    text = re.sub(r"<a[^>]*>\s*</a>", "", text, flags=re.I | re.S)

    def _table_repl(match: re.Match) -> str:
        tbl_html = match.group(0)
        rows = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tbl_html, flags=re.I | re.S):
            cells = []
            for cell_html in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.I | re.S):
                c = re.sub(r"<br\s*/?>", " / ", cell_html, flags=re.I)
                c = re.sub(r"</(p|div|li)>", "；", c, flags=re.I)
                c = re.sub(r"<[^>]+>", "", c)
                c = unescape(c).replace("\xa0", " ").replace("|", "\\|")
                c = re.sub(r"\s+", " ", c)
                c = re.sub(r"(?:[；/]\s*){2,}", "；", c).strip(" ；/")
                cells.append(c)
            if any(cells):
                rows.append(cells)
        if not rows:
            return "\n"
        col_count = max(len(r) for r in rows)
        norm_rows = [r + [""] * (col_count - len(r)) for r in rows]
        if col_count == 2 and all(len(r[0]) <= 18 for r in norm_rows):
            md_lines = []
            for r in norm_rows:
                k, v = r[0].strip(" /；"), r[1].strip(" /；")
                if k and v:
                    md_lines.append(f"- **{k}**：{v}")
                elif v:
                    md_lines.append(f"- {v}")
                elif k:
                    md_lines.append(f"- **{k}**")
            return "\n" + "\n".join(md_lines) + "\n"
        header = "| " + " | ".join(norm_rows[0]) + " |"
        sep = "| " + " | ".join(["---"] * col_count) + " |"
        body = ["| " + " | ".join(r) + " |" for r in norm_rows[1:]]
        return "\n" + "\n".join([header, sep, *body]) + "\n"

    text = re.sub(r"<table[^>]*>.*?</table>", _table_repl, text, flags=re.I | re.S)
    text = re.sub(r"<hr\s*/?>", "\n---\n", text, flags=re.I)
    for lvl in range(1, 7):
        text = re.sub(
            rf"<h{lvl}[^>]*>(.*?)</h{lvl}>",
            lambda m, l=lvl: f"\n{'#' * min(l + 2, 6)} {clean_html_text(m.group(1))}\n",
            text,
            flags=re.I | re.S,
        )
    text = re.sub(r"<li[^>]*>(.*?)</li>", lambda m: f"- {clean_html_text(m.group(1))}\n", text, flags=re.I | re.S)
    text = re.sub(r"<(strong|b)[^>]*>(.*?)</\1>", r"**\2**", text, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text).replace("\xa0", " ")
    text = re.sub(r"\*{3,}", "**", text)
    text = re.sub(r"\*\*\s*\*\*", "", text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    cleaned = []
    for ln in lines:
        if ln == "" and (not cleaned or cleaned[-1] == ""):
            continue
        cleaned.append(ln)
    return "\n".join(cleaned).strip()


def infer_rarity(name: str, default: int = 3) -> int:
    if any(k in name for k in ("全频", "回音", "异构")):
        return 5
    if any(k in name for k in ("高频", "残响", "极化")):
        return 4
    if any(k in name for k in ("中频", "余音", "活性")):
        return 3
    if any(k in name for k in ("低频", "缺损", "惰性")):
        return 2
    for r, kws in MATERIAL_RARITY_KEYWORDS:
        if any(k in name for k in kws):
            return r
    return default


def download_image(
    context,
    url: str,
    target_path: Path,
    *,
    data_dir: Path | None = None,
) -> tuple[str, tuple[int, int] | None]:
    if not url:
        return "", None
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if not target_path.exists() or target_path.stat().st_size == 0:
        try:
            resp = context.request.get(
                url,
                headers={
                    "Referer": "https://wiki.kurobbs.com/",
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                },
                timeout=30000,
            )
            if not resp.ok:
                print(f"  [WARN] Image HTTP {resp.status}: {url}")
                return "", None
            target_path.write_bytes(resp.body())
        except Exception as e:
            print(f"  [WARN] Image download failed ({url}): {e}")
            return "", None

    try:
        with Image.open(target_path) as img:
            img.verify()
        with Image.open(target_path) as img:
            size = img.size
    except Exception as e:
        print(f"  [WARN] Invalid image {target_path}: {e}")
        target_path.unlink(missing_ok=True)
        return "", None

    base_dir = Path(data_dir).resolve() if data_dir is not None else get_runtime_paths().data_dir
    rel = target_path.resolve().relative_to(base_dir).as_posix()
    return rel, size


def url_ext(url: str) -> str:
    clean_u = url.split("?")[0]
    ext = Path(clean_u).suffix.lower()
    return ext if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif") else ".png"


def download_shared(
    context,
    url: str,
    prefix: str = "img",
    *,
    runtime_paths: RuntimePaths | None = None,
) -> tuple[str, tuple[int, int] | None]:
    if not url:
        return "", None
    paths = runtime_paths or get_runtime_paths()
    h = hashlib.md5(url.split("?")[0].encode("utf-8")).hexdigest()[:12]
    return download_image(
        context,
        url,
        paths.shared_assets_dir / f"{prefix}_{h}{url_ext(url)}",
        data_dir=paths.data_dir,
    )


def download_char_asset(
    context,
    entry_id: str,
    url: str,
    stem: str,
    *,
    runtime_paths: RuntimePaths | None = None,
) -> tuple[str, tuple[int, int] | None]:
    if not url:
        return "", None
    paths = runtime_paths or get_runtime_paths()
    return download_image(
        context,
        url,
        paths.char_assets_dir / str(entry_id) / f"{stem}{url_ext(url)}",
        data_dir=paths.data_dir,
    )


def fetch_api_on_goto(
    page, url: str, substr_list: tuple[str, ...], post_contains: str | None = None
) -> dict[str, list[Any]]:
    captured: dict[str, list[Any]] = {s: [] for s in substr_list}

    def on_resp(resp):
        u = resp.url
        ct = (resp.headers.get("content-type") or "").lower()
        if "json" not in ct:
            return
        if post_contains and post_contains not in (resp.request.post_data or ""):
            return
        for s in substr_list:
            if s in u:
                try:
                    captured[s].append(resp.json())
                except Exception:
                    pass

    page.on("response", on_resp)
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=18000)
    except Exception:
        pass
    page.wait_for_timeout(1200)
    page.remove_listener("response", on_resp)
    return captured


def fetch_catalogue_records(page, fid: int, sid: int, min_expected: int = 1) -> list[dict[str, Any]]:
    url = f"https://wiki.kurobbs.com/mc/catalogue/list?fid={fid}&sid={sid}"
    for _ in range(3):
        res_api = fetch_api_on_goto(
            page, url, ("catalogue/item/getPage",), post_contains=f"catalogueId={sid}"
        )
        for r in res_api.get("catalogue/item/getPage") or []:
            recs = (r.get("data") or {}).get("results", {}).get("records", [])
            if len(recs) >= min_expected:
                return recs
        page.wait_for_timeout(1500)
    raise RuntimeError(f"Failed to fetch catalogue records for fid={fid}, sid={sid}")


def fetch_entry_cached(page, entry_id: str, cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    eid = str(entry_id)
    if eid in cache:
        return cache[eid]
    resps = fetch_api_on_goto(page, f"https://wiki.kurobbs.com/mc/item/{eid}", ("getEntryDetail",))
    items = resps.get("getEntryDetail") or []
    data = items[0].get("data") if items and isinstance(items[0], dict) else {}
    cache[eid] = data or {}
    return cache[eid]


def find_component(entry: dict[str, Any], *, comp_type: str | None = None, title: str | None = None) -> dict[str, Any] | None:
    for m in entry.get("content", {}).get("modules", []):
        for cp in m.get("components", []):
            if comp_type and cp.get("type") == comp_type:
                return cp
            if title and cp.get("title") == title:
                return cp
    return None


def find_module(entry: dict[str, Any], keyword: str) -> dict[str, Any] | None:
    for m in entry.get("content", {}).get("modules", []):
        if keyword in (m.get("title") or ""):
            return m
    return None


def parse_kv_rows(html: str) -> list[tuple[str, str]]:
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.S):
        cells = [clean_html_text(td) for td in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)]
        if len(cells) >= 2:
            rows.append((cells[0], cells[1]))
    return rows


def parse_materials_from_html(html: str) -> list[dict[str, Any]]:
    marked = re.sub(
        r'<img[^>]*src=["\']([^"\']+)["\'][^>]*>',
        lambda m: f" @@IMG:{m.group(1)}@@ ",
        html,
        flags=re.S,
    )
    plain = clean_html_text(marked)
    pattern = re.compile(r"@@IMG:([^\s@]+)@@\s*([^\s@xX×\*]+)\s*[xX×\*]\s*(\d+)")
    items = []
    for img_url, raw_name, count_str in pattern.findall(plain):
        items.append({"name": raw_name.strip(), "count": int(count_str), "icon_url": img_url})
    return items


def aggregate_materials(
    context,
    raw_items: list[dict[str, Any]],
    *,
    runtime_paths: RuntimePaths | None = None,
) -> list[dict[str, Any]]:
    merged: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for it in raw_items:
        name = it["name"]
        if name not in merged:
            merged[name] = {"name": name, "count": 0, "icon_url": it["icon_url"]}
        merged[name]["count"] += it["count"]

    result = []
    for name, info in merged.items():
        local_path, _ = download_shared(
            context,
            info["icon_url"],
            "mat",
            runtime_paths=runtime_paths,
        )
        result.append(
            {
                "name": name,
                "count": info["count"],
                "rarity": infer_rarity(name),
                "icon_local": local_path,
            }
        )
    result.sort(key=lambda x: (1 if "贝币" in x["name"] else 0, -x["rarity"]))
    return result


def build_chain_summary(chains: list[dict[str, Any]]) -> str:
    if not chains:
        return "暂无共鸣链解析数据。"
    parts = ["0链核心机制完整"]
    for c in chains:
        if not c["recommended"]:
            continue
        first_sent = re.split(r"[。；]", c["summary"])[0].strip()
        if len(first_sent) > 42:
            first_sent = first_sent[:40] + "…"
        parts.append(f"{c['node']}({first_sent})")
    return "；".join(parts[:5]) + "。"


def find_topic_id(
    context,
    detail_entry: dict[str, Any],
    char_name: str,
    entry_id: str,
    guide_cat_map: dict[str, int],
) -> str | None:
    """从详情页全模块或攻略目录树中定位角色专题页 entryId。"""
    for mod in detail_entry.get("content", {}).get("modules", []):
        m_title = mod.get("title") or ""
        for cp in mod.get("components", []):
            chunks = [cp.get("content") or ""]
            for tab in cp.get("tabs") or []:
                chunks.append(tab.get("content") or "")
            joined = "\n".join(chunks)
            if "攻略" in m_title or "攻略" in joined or "专题页" in joined:
                for gid in re.findall(r"wiki\.kurobbs\.com/mc/item/(\d+)", joined):
                    if gid != entry_id:
                        return gid

    if not guide_cat_map:
        return None
    candidates = [char_name]
    if "漂泊者" in char_name:
        no_gender = re.sub(r"-(?:男|女)-", "-", char_name)
        candidates.extend([no_gender, no_gender.replace("-", "·")])
    norm_map = {re.sub(r"[\s·•\-_]+", "", k): v for k, v in guide_cat_map.items()}
    cid = None
    for cand in candidates:
        cid = guide_cat_map.get(cand) or norm_map.get(re.sub(r"[\s·•\-_]+", "", cand))
        if cid:
            break
    if not cid:
        return None

    try:
        resp = context.request.post(
            "https://api.kurobbs.com/wiki/core/catalogue/item/getPage",
            headers={
                "wiki_type": "9",
                "source": "h5",
                "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Referer": "https://wiki.kurobbs.com/",
            },
            data=f"catalogueId={cid}&page=1&limit=100",
            timeout=15000,
        )
        if resp.ok:
            recs = (resp.json().get("data") or {}).get("results", {}).get("records", [])
            valid = [r for r in recs if r.get("entryId") and str(r.get("entryId")) != entry_id]
            for r in valid:
                rname = r.get("name") or ""
                if "WIKI" in rname.upper() or "角色攻略" in rname:
                    return str(r["entryId"])
            if valid:
                return str(valid[0]["entryId"])
    except Exception:
        pass
    return None


def is_char_missing_data(json_path: Path, template_hash: str) -> bool:
    """判断角色 JSON 是否存在武器/声骸/配队数据缺失或需要补刷。"""
    if not json_path.exists() or json_path.stat().st_size == 0:
        return True
    try:
        d = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return True
    weapons = (d.get("weapons") or {}).get("items") or []
    echoes = d.get("echoes") or {}
    has_echo = bool(
        (echoes.get("sets") or [])
        or (echoes.get("main_echo") or {}).get("name")
        or (echoes.get("main_stats") or [])
    )
    teams = d.get("teams") or {}
    t_items = teams.get("items") or []
    t_note = (teams.get("general_note") or "").strip()
    meta_hash = (d.get("meta") or {}).get("template_hash")
    if not weapons or not has_echo:
        return True
    if not t_items and (not t_note or meta_hash != template_hash):
        return True
    return False


def parse_character_bundle(
    context,
    page,
    rec: dict[str, Any],
    weapon_by_id: dict[str, dict[str, Any]],
    weapon_by_name: dict[str, dict[str, Any]],
    resonator_by_name: dict[str, dict[str, Any]],
    guide_cat_map: dict[str, int],
    entry_cache: dict[str, dict[str, Any]],
    template_hash: str,
    *,
    runtime_paths: RuntimePaths | None = None,
) -> tuple[dict[str, Any], str]:
    paths = runtime_paths or get_runtime_paths()
    char_name = rec["name"]
    entry_id = str(rec["entryId"])
    rec_content = rec.get("content") or {}
    rec_update_at = rec_content.get("updateAt")
    rarity = safe_int(rec_content.get("star"), 5)

    detail_url = f"https://wiki.kurobbs.com/mc/item/{entry_id}"
    detail_entry = fetch_entry_cached(page, entry_id, entry_cache)

    topic_id = find_topic_id(context, detail_entry, char_name, entry_id, guide_cat_map)
    topic_url = f"https://wiki.kurobbs.com/mc/item/{topic_id}" if topic_id else ""
    topic_entry = fetch_entry_cached(page, topic_id, entry_cache) if topic_id else {}

    # 1. Role & Base Info
    detail_role_comp = find_component(detail_entry, comp_type="role-component") or {}
    detail_role = detail_role_comp.get("role") or {}
    topic_role_comp = find_component(topic_entry, comp_type="role-component") or {}
    topic_role = topic_role_comp.get("role") or {}

    info_map = {}
    for item in (detail_role.get("info") or []) + (topic_role.get("info") or []):
        txt = item.get("text", "")
        if "：" in txt:
            k, v = txt.split("：", 1)
            info_map[k.strip()] = v.strip()

    other_comp = find_component(detail_entry, title="其他信息") or {}
    other_kv = dict(parse_kv_rows(other_comp.get("content") or ""))

    element = info_map.get("属性") or SKILL_ATTR_MAP.get(str(rec_content.get("skillAttr") or ""), "衍射")
    element_key = ELEMENT_KEY_MAP.get(element, "default")
    weapon_type = info_map.get("武器", "")
    en_name = detail_role.get("subtitle") or topic_role.get("subtitle") or ""

    style_comp = find_component(topic_entry, title="战斗风格") or find_component(detail_entry, title="战斗风格") or {}
    role_tags: list[str] = []
    for _, desc in parse_kv_rows(style_comp.get("content") or ""):
        lines = [ln.strip() for ln in desc.splitlines() if ln.strip()]
        if lines and lines[0] not in role_tags:
            role_tags.append(lines[0])
    if info_map.get("定位") and info_map["定位"] not in role_tags:
        role_tags.insert(0, info_map["定位"])
    if info_map.get("伤害") and info_map["伤害"] not in role_tags:
        role_tags.append(info_map["伤害"])
    role_tags = role_tags[:5]

    fig_by_name = {f.get("name"): f for f in (detail_role.get("figures") or [])}
    figs_list = detail_role.get("figures") or topic_role.get("figures") or []
    first_fig_url = figs_list[0].get("url", "") if figs_list else ""

    banner_url = (fig_by_name.get("海报立绘") or {}).get("url") or (fig_by_name.get("编队立绘") or {}).get("url") or first_fig_url
    stand_url = (fig_by_name.get("编队立绘") or {}).get("url") or (fig_by_name.get("立绘") or {}).get("url") or first_fig_url
    avatar_url = rec_content.get("contentUrl") or (fig_by_name.get("基本信息") or {}).get("url") or stand_url
    camp_url = detail_role.get("campIcon") or topic_role.get("campIcon") or ""

    portrait_local, portrait_size = download_char_asset(context, entry_id, banner_url, "portrait_banner", runtime_paths=paths)
    portrait_stand_local, _ = download_char_asset(context, entry_id, stand_url, "portrait_stand", runtime_paths=paths)
    avatar_local, _ = download_char_asset(context, entry_id, avatar_url, "avatar", runtime_paths=paths)
    camp_icon_local, _ = download_char_asset(context, entry_id, camp_url, "camp_icon", runtime_paths=paths)

    # 2. Resonance Chains
    chain_comp = find_component(detail_entry, title="共鸣链") or {}
    chain_rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", chain_comp.get("content") or "", flags=re.S):
        tds = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)
        if len(tds) < 2:
            continue
        col0 = clean_html_text(tds[0])
        col1 = clean_html_text(tds[1])
        if col0 in ("名称", "效果") or not col0:
            continue
        node_num = len(chain_rows) + 1
        img_m = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', tds[0])
        icon_local, _ = download_char_asset(context, entry_id, img_m.group(1), f"chain_{node_num}", runtime_paths=paths) if img_m else ("", None)
        chain_rows.append(
            {
                "node": f"{node_num}链",
                "node_num": node_num,
                "title": col0,
                "summary": col1.replace("\n", " "),
                "recommended": node_num in (1, 2, 3, 6),
                "icon_local": icon_local,
            }
        )
    chain_summary = build_chain_summary(chain_rows)

    # 3. Weapons
    weapon_mod = find_module(topic_entry, "武器推荐")
    weapon_comp = (weapon_mod.get("components") or [{}])[0] if weapon_mod else {}
    weapon_tab0_html = (weapon_comp.get("tabs") or [{}])[0].get("content", "") if weapon_comp.get("tabs") else weapon_comp.get("content", "")

    weapon_trs = re.findall(r"<tr[^>]*>(.*?)</tr>", weapon_tab0_html, flags=re.S)
    order_text = ""
    weapons_list: list[dict[str, Any]] = []
    seen_w_ids: set[str] = set()

    if weapon_trs:
        row0_lines = clean_html_text(weapon_trs[0]).splitlines()
        order_text = next((ln for ln in row0_lines if ">" in ln or "＞" in ln or "≈" in ln), "")

        for tr in weapon_trs[1:]:
            if len(weapons_list) >= 4:
                break
            tds = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)
            if len(tds) < 2:
                continue
            links_in_row = re.findall(r'href="https?://wiki\.kurobbs\.com/mc/item/(\d+)"[^>]*>(.*?)</a>', tr, re.S)
            wid = links_in_row[0][0] if links_in_row else ""
            if wid and wid in seen_w_ids:
                continue
            if wid:
                seen_w_ids.add(wid)

            text_lines = clean_html_text(tds[1]).splitlines()
            skill_title = text_lines[0] if text_lines else ""
            passive_desc = " ".join(text_lines[2:]) if len(text_lines) > 2 else " ".join(text_lines)
            short_note = re.sub(r"\s+", " ", passive_desc).strip()
            if len(short_note) > 84:
                short_note = short_note[:82] + "…"

            cat_w = weapon_by_id.get(wid) or {}
            sub_w = fetch_entry_cached(page, wid, entry_cache) if wid else {}
            w_name = cat_w.get("name") or sub_w.get("name") or skill_title
            w_rarity = safe_int((cat_w.get("content") or {}).get("star"), 5 if len(weapons_list) == 0 else 4)

            w_atk = ""
            w_substat = ""
            w_icon_url = (cat_w.get("content") or {}).get("contentUrl") or ""
            if sub_w:
                base_cp = find_component(sub_w, title="基础信息") or {}
                if not w_icon_url:
                    im = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', base_cp.get("content") or "")
                    if im:
                        w_icon_url = im.group(1)
                panel_cp = find_component(sub_w, title="详细面板") or {}
                for tab in panel_cp.get("tabs") or []:
                    if "90" in str(tab.get("title", "")):
                        t_txt = clean_html_text(tab.get("content") or "")
                        for ln in t_txt.splitlines():
                            if "攻击力" in ln and "%" not in ln and not w_atk:
                                m_atk = re.search(r"(\d+)", ln)
                                if m_atk:
                                    w_atk = m_atk.group(1)
                            elif ("：" in ln or ":" in ln) and "详细数值" not in ln:
                                w_substat = ln.replace("：", " ").replace(":", " ").strip()
            if not w_icon_url:
                im = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', tds[0])
                if im:
                    w_icon_url = im.group(1)

            icon_local, _ = download_shared(context, w_icon_url, "wpn", runtime_paths=paths)
            idx = len(weapons_list)
            tier = f"首推武器 · {w_rarity}★" if idx == 0 else f"{'五星' if w_rarity == 5 else '四星' if w_rarity == 4 else '三星'}替代 · {w_rarity}★"
            weapons_list.append(
                {
                    "name": w_name,
                    "skill_name": skill_title,
                    "rarity": w_rarity,
                    "tier": tier,
                    "atk_90": w_atk,
                    "main_stat": w_substat,
                    "note": short_note,
                    "full_desc": passive_desc,
                    "icon_local": icon_local,
                }
            )

        row0_links = re.findall(r'href="https?://wiki\.kurobbs\.com/mc/item/(\d+)"[^>]*>(.*?)</a>', weapon_trs[0], re.S)
        for wid, raw_label in row0_links:
            if len(weapons_list) >= 4:
                break
            label = clean_html_text(raw_label)
            if not label or wid in seen_w_ids:
                continue
            seen_w_ids.add(wid)
            clean_label = re.sub(r"^\d+阶", "", label).strip()
            cat_w = weapon_by_id.get(wid) or weapon_by_name.get(label) or weapon_by_name.get(clean_label) or {}
            sub_w = fetch_entry_cached(page, wid, entry_cache)
            w_name = cat_w.get("name") or sub_w.get("name") or label
            w_rarity = safe_int((cat_w.get("content") or {}).get("star"), 4)
            w_atk, w_substat, w_desc = "", "", ""
            w_icon_url = (cat_w.get("content") or {}).get("contentUrl") or ""
            if sub_w:
                desc_cp = find_component(sub_w, title="武器描述") or {}
                d_lines = clean_html_text(desc_cp.get("content") or "").splitlines()
                w_desc = " ".join(d_lines[2:4]) if len(d_lines) > 2 else " ".join(d_lines[:2])
                if len(w_desc) > 84:
                    w_desc = w_desc[:82] + "…"
                panel_cp = find_component(sub_w, title="详细面板") or {}
                for tab in panel_cp.get("tabs") or []:
                    if "90" in str(tab.get("title", "")):
                        for ln in clean_html_text(tab.get("content") or "").splitlines():
                            if "攻击力" in ln and "%" not in ln and not w_atk:
                                m_atk = re.search(r"(\d+)", ln)
                                if m_atk:
                                    w_atk = m_atk.group(1)
                            elif ("：" in ln or ":" in ln) and "详细数值" not in ln:
                                w_substat = ln.replace("：", " ").replace(":", " ").strip()
            icon_local, _ = download_shared(context, w_icon_url, "wpn", runtime_paths=paths)
            weapons_list.append(
                {
                    "name": w_name,
                    "skill_name": "",
                    "rarity": w_rarity,
                    "tier": f"{'五星' if w_rarity == 5 else '四星' if w_rarity == 4 else '三星'}替代 · {w_rarity}★",
                    "atk_90": w_atk,
                    "main_stat": w_substat,
                    "note": w_desc or "专题页推荐备选武器",
                    "full_desc": w_desc,
                    "icon_local": icon_local,
                }
            )

    # 4. Skills Priority & Lv.90 Benchmark
    growth_comp = find_component(topic_entry, title="角色养成") or {}
    topic_growth_kv = dict(parse_kv_rows(growth_comp.get("content") or ""))
    priority_text = topic_growth_kv.get("加点推荐", "固有技能 > 共鸣回路 > 共鸣解放 > 共鸣技能 > 变奏技能 > 常态攻击")

    skill_intro_comp = find_component(detail_entry, title="技能介绍") or {}
    skill_icon_map: dict[str, str] = {}
    for tab in skill_intro_comp.get("tabs") or []:
        t_title = tab.get("title", "")
        imgs = re.findall(r'<img[^>]*src=["\']([^"\']+)["\']', tab.get("content") or "")
        if imgs:
            skill_icon_map[t_title] = imgs[0]
        if t_title == "共鸣回路":
            d_imgs = [u for u in imgs if "Icon" in u and u != imgs[0]]
            if len(d_imgs) >= 1:
                skill_icon_map["固有技能"] = d_imgs[-1]

    ranked_skills = []
    for s_name, default_lvl, icon_key in CANONICAL_SKILLS:
        pos = priority_text.find(s_name)
        ranked_skills.append((pos if pos >= 0 else 999, s_name, default_lvl, icon_key))
    ranked_skills.sort(key=lambda x: x[0])

    skill_priority = []
    for idx, (_, s_name, default_lvl, icon_key) in enumerate(ranked_skills, start=1):
        lvl = "全解锁" if s_name == "固有技能" else ("Lv.10" if idx <= 2 else ("Lv.8~10" if idx <= 4 else ("Lv.6~8" if idx == 5 else "Lv.1~6")))
        url = skill_icon_map.get(icon_key, "")
        icon_local, _ = download_char_asset(context, entry_id, url, f"skill_{idx}", runtime_paths=paths) if url else ("", None)
        skill_priority.append({"name": s_name, "rank": idx, "level_target": lvl, "icon_local": icon_local})

    mech_comp = find_component(topic_entry, title="角色机制") or {}
    rotation_text = ""
    for tab in mech_comp.get("tabs") or []:
        if tab.get("title") == "输出流程":
            lines = [ln for ln in clean_html_text(tab.get("content") or "").splitlines() if "输出流程" not in ln and "技能缩写" not in ln]
            rotation_text = " ".join(lines[:2])

    stats_comp = find_component(detail_entry, title="角色统计") or {}
    lv90_txt = ""
    for tab in stats_comp.get("tabs") or []:
        if str(tab.get("title")) == "90":
            lv90_txt = clean_html_text(tab.get("content") or "")
            break
    base_hp = re.search(r"基础生命\s*(\d+)", lv90_txt)
    base_atk = re.search(r"基础攻击\s*(\d+)", lv90_txt)
    base_def = re.search(r"基础防御\s*(\d+)", lv90_txt)

    # 5. Echoes
    echo_mod = find_module(topic_entry, "声骸套装推荐")
    echo_comp = (echo_mod.get("components") or [{}])[0] if echo_mod else {}
    echo_tabs = echo_comp.get("tabs") or []
    echo_tab0_html = echo_tabs[0].get("content", "") if echo_tabs else (echo_comp.get("content") or "")
    echo_kv = dict(parse_kv_rows(echo_tab0_html))

    cost_plan_raw = echo_kv.get("COST分配", "毕业：43311")
    cost_m = re.search(r"([134]{5})", cost_plan_raw)
    cost_str = cost_m.group(1) if cost_m else "43311"

    main_stats = []
    for ln in echo_kv.get("COST主词条", "").splitlines():
        if "：" in ln or ":" in ln:
            sep = "：" if "：" in ln else ":"
            c_label, c_val = ln.split(sep, 1)
            main_stats.append({"cost": c_label.strip(), "stat": c_val.strip().replace("\\", "/")})

    sub_stats_raw = echo_kv.get("声骸词条", "")
    sub_core = re.split(r"[（(]", sub_stats_raw)[0].strip()
    sub_tokens = [t.strip() for t in re.split(r"[>＞]", sub_core) if t.strip()]
    sub_stats = sub_tokens[:3] if sub_tokens else []
    er_m = re.search(r"(?:推荐效率|共鸣效率(?:必须|推荐|建议)?(?:达到|需达|≥|>=)?)\s*(\d+%(?:以上)?|≥?\d+%)", sub_stats_raw)

    echo_sets = []
    for tab in echo_tabs[1:3]:
        t_html = tab.get("content") or ""
        t_lines = clean_html_text(t_html).splitlines()
        set_name = tab.get("title", "")
        two_pc = next((ln.split("：", 1)[-1].strip() for ln in t_lines if "二件套" in ln), "")
        five_line = next((ln for ln in t_lines if "五件套" in ln or "三件套" in ln), "")
        main_pc_label = "3件套" if "三件套" in five_line else "5件套"
        five_pc = five_line.split("：", 1)[-1].split(":", 1)[-1].strip() if five_line else ""
        if len(five_pc) > 95:
            five_pc = five_pc[:93] + "…"
        imgs = re.findall(r'<img[^>]*src=["\']([^"\']+)["\']', t_html)
        icon_local, _ = download_shared(context, imgs[0], "eset", runtime_paths=paths) if imgs else ("", None)
        echo_sets.append(
            {
                "name": set_name,
                "pieces": f"{main_pc_label}推荐",
                "two_pc": two_pc,
                "five_pc": five_pc,
                "main_pc_label": main_pc_label,
                "icon_local": icon_local,
            }
        )

    all_echo_links = []
    for raw_h in (echo_tab0_html, echo_tabs[1].get("content", "") if len(echo_tabs) > 1 else ""):
        for eid in re.findall(r'href="https?://wiki\.kurobbs\.com/mc/item/(\d+)"', raw_h):
            if eid not in all_echo_links:
                all_echo_links.append(eid)

    main_echo: dict[str, Any] = {"name": "", "cost": "", "tier": "", "note": "", "icon_local": ""}
    for eid in all_echo_links:
        echo_sub = fetch_entry_cached(page, eid, entry_cache)
        if not echo_sub:
            continue
        raw_ename = echo_sub.get("name", "")
        e_info_cp = find_component(echo_sub, title="声骸信息")
        e_skill_cp = find_component(echo_sub, title="声骸技能")
        if "（合鸣）" in raw_ename or (not e_info_cp and not e_skill_cp):
            continue
        e_name = re.sub(r"（声骸）$", "", raw_ename)
        e_info_txt = clean_html_text((e_info_cp or {}).get("content") or "")
        e_cost_m = re.search(r"「?COST」?\s*(\d)", e_info_txt)
        e_tier_m = re.search(r"声骸等级\s*(\S+)", e_info_txt)
        e_skill_lines = clean_html_text((e_skill_cp or {}).get("content") or "").splitlines()
        e_desc = next((ln for ln in e_skill_lines if "首位装配" in ln or "使用声骸技能" in ln), "")
        if len(e_desc) > 95:
            e_desc = e_desc[:93] + "…"
        show_cp = find_component(echo_sub, title="声骸展示") or {}
        e_img_url = ""
        if show_cp.get("tabs"):
            im = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', show_cp["tabs"][0].get("content") or "")
            if im:
                e_img_url = im.group(1)
        e_icon_local, _ = download_shared(context, e_img_url, "echo", runtime_paths=paths)
        main_echo = {
            "name": e_name,
            "cost": int(e_cost_m.group(1)) if e_cost_m else "",
            "tier": e_tier_m.group(1) if e_tier_m else "",
            "note": e_desc,
            "icon_local": e_icon_local,
        }
        break

    c4_val = next((ms["stat"] for ms in main_stats if "4" in ms["cost"]), "暴击 / 暴伤")
    c3_val = next((ms["stat"] for ms in main_stats if "3" in ms["cost"]), f"{element}伤害加成")
    c1_val = next((ms["stat"] for ms in main_stats if "1" in ms["cost"]), "攻击")
    graduation_stats = {
        "note": sub_stats_raw or "参考专题页声骸主副词条推荐与90级满突破基础属性。",
        "items": [
            {
                "label": "共鸣效率阈值",
                "value": er_m.group(1) if er_m else "视队伍循环",
                "sub": "保证每轮共鸣解放顺畅开启",
                "highlight": bool(er_m),
            },
            {
                "label": "核心主词条",
                "value": c4_val[:14],
                "sub": f"C3: {c3_val[:16]} · C1: {c1_val}",
                "highlight": True,
            },
            {
                "label": "双暴 / 词条重心",
                "value": " > ".join(sub_tokens[:2]) if len(sub_tokens) >= 2 else (sub_core or "双暴优先"),
                "sub": sub_stats_raw[:28] if sub_stats_raw else "优先有效双暴与对应主属性",
                "highlight": False,
            },
            {
                "label": "90级满突破面板",
                "value": f"攻{base_atk.group(1) if base_atk else '-'} · 生{base_hp.group(1) if base_hp else '-'}",
                "sub": f"基础防御 {base_def.group(1) if base_def else '-'} · 初始5%暴/150%暴伤",
                "highlight": False,
            },
        ],
    }

    # 6. Teams
    team_mod = find_module(topic_entry, "编队")
    team_comp = (team_mod.get("components") or [{}])[0] if team_mod else {}
    team_tabs = team_comp.get("tabs") or []
    general_note = ""
    if team_tabs:
        kv0 = dict(parse_kv_rows(team_tabs[0].get("content") or ""))
        comp_lines = [ln for ln in kv0.get("队伍组成", "").splitlines() if not ln.startswith("---")]
        if comp_lines:
            joined_note = " ".join(comp_lines)
            if len(joined_note) > 150:
                joined_note = joined_note[:148] + "…"
            general_note = "配队建议：" + joined_note

    teams_list = []
    for tab in team_tabs[1:5]:
        t_title = tab.get("title", "")
        kv = dict(parse_kv_rows(tab.get("content") or ""))
        desc_lines = [ln for ln in kv.get("队伍输出流程", "").splitlines() if not ln.startswith("技能缩写")]
        rot_raw = kv.get("循环轴") or kv.get("启动轴") or ""
        rot_lines = [ln for ln in rot_raw.splitlines() if ln.strip()]

        member_names: list[str] = []
        raw_cands = [re.sub(r"\s+", "", c) for c in re.findall(r"【([^】]+)】", rot_raw)] + [
            re.sub(r"\s+", "", x) for x in re.split(r"[+/、]", t_title)
        ]
        for candidate in raw_cands:
            if candidate in resonator_by_name and candidate not in member_names:
                member_names.append(candidate)
        if char_name not in member_names:
            member_names.insert(0, char_name)
        member_names = member_names[:3]

        members = []
        for mn in member_names:
            m_rec = resonator_by_name.get(mn) or {}
            mc = m_rec.get("content") or {}
            m_star = mc.get("star") or "5"
            m_elem = SKILL_ATTR_MAP.get(str(mc.get("skillAttr") or ""), "")
            m_av_url = mc.get("contentUrl") or ""
            m_av_local, _ = download_shared(context, m_av_url, "mate", runtime_paths=paths)
            role_label = info_map.get("定位", "当前角色") if mn == char_name else (f"{m_star}★ · {m_elem}" if m_elem else "推荐队友")
            members.append({"name": mn, "role": role_label, "avatar_local": m_av_local})

        note_str = " ".join(desc_lines)
        if len(note_str) > 90:
            note_str = note_str[:88] + "…"
        rot_str = " → ".join(rot_lines[:3])
        if len(rot_str) > 120:
            rot_str = rot_str[:118] + "…"

        teams_list.append(
            {
                "name": f"{char_name} · {t_title}",
                "tag": "推荐配队",
                "members": members,
                "note": note_str,
                "rotation": rot_str,
            }
        )

    # 7. Materials
    asc_cp = find_component(detail_entry, title="角色突破材料") or {}
    raw_asc = []
    for tab in asc_cp.get("tabs") or []:
        raw_asc.extend(parse_materials_from_html(tab.get("content") or ""))
    ascension_90 = aggregate_materials(context, raw_asc, runtime_paths=paths)

    skill_mat_cp = find_component(detail_entry, title="技能突破材料") or {}
    raw_skill_mats = []
    for tab in skill_mat_cp.get("tabs") or []:
        raw_skill_mats.extend(parse_materials_from_html(tab.get("content") or ""))
    skill_upgrade = aggregate_materials(context, raw_skill_mats, runtime_paths=paths)

    char_json = {
        "meta": {
            "entry_id": entry_id,
            "topic_id": topic_id or "",
            "source_detail_url": detail_url,
            "source_topic_url": topic_url,
            "catalog_update_at": rec_update_at,
            "template_hash": template_hash,
            "schema_version": SCHEMA_VERSION,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
        "character": {
            "name": char_name,
            "en_name": en_name,
            "title": f"{other_kv.get('身份', '共鸣者')} · {other_kv.get('所属', '')}".strip(" ·"),
            "version": other_kv.get("实装版本", ""),
            "rarity": rarity,
            "element": element,
            "element_key": element_key,
            "weapon_type": weapon_type,
            "damage_type": info_map.get("伤害", ""),
            "role_tags": role_tags,
            "role_comment": topic_role.get("roleDescription") or detail_role.get("roleDescription") or "",
            "portrait_local": portrait_local,
            "portrait_size": list(portrait_size) if portrait_size else None,
            "portrait_stand_local": portrait_stand_local,
            "avatar_local": avatar_local,
            "camp_icon_local": camp_icon_local,
            "resonance_chains": chain_rows,
            "chain_summary": chain_summary,
        },
        "weapons": {
            "order_text": order_text or " > ".join(w["name"] for w in weapons_list),
            "note": "默认按1阶谐振计算；若需查看完整武器被动与各阶数值，可查询对应角色知识库文档。" if weapons_list else "",
            "items": weapons_list,
        },
        "skills": {
            "priority_text": priority_text,
            "priority": skill_priority,
            "rotation": rotation_text,
        },
        "graduation_stats": graduation_stats,
        "echoes": {
            "sets": echo_sets,
            "main_echo": main_echo,
            "cost_plan": cost_str,
            "cost_slots": [int(d) for d in cost_str],
            "cost_note": cost_plan_raw[:24] + ("…" if len(cost_plan_raw) > 24 else ""),
            "main_stats": main_stats,
            "sub_stats_text": sub_stats_raw,
            "sub_stats": sub_stats,
        },
        "teams": {
            "general_note": general_note,
            "items": teams_list,
        },
        "materials": {
            "ascension_90": ascension_90,
            "skill_upgrade": skill_upgrade,
            "summary_note": "角色突破为1→90级（含6阶突破）总量；技能升级为5项技能全满Lv.10+全部分支强化总量。",
        },
    }

    # 8. Clean Markdown for KB
    md_lines = [
        f"# {char_name}" + (f"（{en_name}）" if en_name else "") + " - 鸣潮角色攻略",
        "",
        "## 基础档案",
        f"- **星级**：{rarity}★",
        f"- **属性**：{element}",
        f"- **武器类型**：{weapon_type}",
        f"- **身份/所属**：{char_json['character']['title']}",
        f"- **定位标签**：{' / '.join(role_tags)}",
    ]
    if other_kv.get("实装版本"):
        md_lines.append(f"- **实装版本**：{other_kv['实装版本']}")
    if char_json["character"]["role_comment"]:
        md_lines.append(f"- **角色简评**：{char_json['character']['role_comment']}")
    md_lines.append(f"- **图鉴详情**：{detail_url}")
    if topic_url:
        md_lines.append(f"- **攻略专题**：{topic_url}")

    if topic_entry:
        for mod in topic_entry.get("content", {}).get("modules", []):
            m_title = (mod.get("title") or "").strip()
            if not m_title or "仅供参考" in m_title:
                continue
            md_lines.extend(["", f"## {m_title}"])
            for cp in mod.get("components", []):
                if cp.get("type") == "role-component":
                    continue
                if cp.get("tabs"):
                    for tab in cp["tabs"]:
                        t_name = (tab.get("title") or "").strip()
                        md_body = html_to_markdown(tab.get("content") or "")
                        if md_body:
                            md_lines.extend(["", f"### {t_name}", "", md_body])
                else:
                    md_body = html_to_markdown(cp.get("content") or "")
                    if md_body:
                        md_lines.extend(["", md_body])

    if lv90_txt:
        md_lines.extend(["", "## 90级满突破基础属性", "", f"- {lv90_txt.replace(chr(10), ' | ')}"])

    if chain_rows:
        md_lines.extend(["", "## 共鸣链详情"])
        for c in chain_rows:
            md_lines.append(f"- **{c['node']} · {c['title']}**：{c['summary']}")

    if ascension_90 or skill_upgrade:
        md_lines.extend(["", "## 养成材料汇总"])
        if ascension_90:
            md_lines.append("- **1→90级角色突破**：" + "、".join(f"{m['name']}×{m['count']}" for m in ascension_90))
        if skill_upgrade:
            md_lines.append("- **全技能满级+分支强化**：" + "、".join(f"{m['name']}×{m['count']}" for m in skill_upgrade))

    kb_markdown = "\n".join(md_lines).strip() + "\n"
    return char_json, kb_markdown


def sync_wiki(
    *,
    chars: list[str] | None = None,
    limit: int = 0,
    force: bool = False,
    fix_missing: bool = False,
    render_only: bool = False,
    min_delay: float = 1.5,
    max_delay: float = 3.0,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """执行全量/增量同步，或离线重渲染卡片；返回汇总统计字典。"""
    paths = ensure_runtime_dirs(data_dir)
    template_hash = get_template_hash()

    if render_only:
        stats = render_local_cards(char_names=chars, limit=limit, data_dir=paths.data_dir)
        print(
            f"\n[DONE] total={stats['total']}, updated={stats['updated']}, "
            f"skipped={stats['skipped']}, failed={stats['failed']}"
        )
        if stats["failed"] > 0:
            raise SystemExit(1)
        return stats

    jinja_env = create_jinja_env()
    resolver = AliasResolver()
    wanted: set[str] = set()
    if chars:
        for c in chars:
            if c and c.strip():
                wanted.add(c.strip())
                wanted.add(resolver.resolve_name(c))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="zh-CN",
            )
            fetch_page = context.new_page()
            render_page = browser.new_page(viewport={"width": 900, "height": 1200}, device_scale_factor=2)

            print("[INIT] Opening Kuro Wiki home:", HOME_URL)
            home_resps = fetch_api_on_goto(fetch_page, HOME_URL, ("homepage/getPage", "catalogue/config/getTree"))
            fid, resonator_sid, weapon_sid = 1099, 1105, 1106
            for hp in home_resps.get("homepage/getPage") or []:
                for mod in (hp.get("data") or {}).get("contentJson", {}).get("mainModules", []):
                    if mod.get("title") == "游戏图鉴":
                        for child in (mod.get("content") or {}).get("children", []):
                            if child.get("name") == "共鸣者":
                                fid = child.get("parentId", fid)
                                resonator_sid = child.get("id", resonator_sid)
                            elif child.get("name") == "武器":
                                weapon_sid = child.get("id", weapon_sid)

            guide_cat_map: dict[str, int] = {}
            for tr in home_resps.get("catalogue/config/getTree") or []:
                root = tr.get("data") or {}
                for c in root.get("children") or []:
                    for cc in c.get("children") or []:
                        if cc.get("name") == "角色攻略":
                            for ccc in cc.get("children") or []:
                                if ccc.get("name") and ccc.get("id"):
                                    guide_cat_map[ccc["name"].strip()] = int(ccc["id"])
            print(f"[INIT] Cached {len(guide_cat_map)} guide categories from tree.")

            print(f"[INIT] Fetching resonator catalog (fid={fid}, sid={resonator_sid})...")
            resonator_records = fetch_catalogue_records(fetch_page, fid, resonator_sid, min_expected=50)
            resonator_by_name = {r["name"]: r for r in resonator_records if r.get("name")}
            print(f"[INIT] Discovered {len(resonator_records)} resonators.")

            print(f"[INIT] Fetching weapon catalog (fid={fid}, sid={weapon_sid})...")
            weapon_records = fetch_catalogue_records(fetch_page, fid, weapon_sid, min_expected=50)
            weapon_by_id = {str(w["entryId"]): w for w in weapon_records if w.get("entryId")}
            weapon_by_name = {w["name"]: w for w in weapon_records if w.get("name")}
            print(f"[INIT] Cached {len(weapon_records)} weapons.")

            targets = resonator_records
            if wanted:
                targets = [r for r in targets if r.get("name") in wanted]
            if fix_missing:
                targets = [
                    r
                    for r in targets
                    if is_char_missing_data(paths.chars_dir / f"{safe_filename(r.get('name', ''))}.json", template_hash)
                ]
                print(f"[INIT] --fix-missing matched {len(targets)} characters with missing data.")
            if limit > 0:
                targets = targets[:limit]

            entry_cache: dict[str, dict[str, Any]] = {}
            stats = {"total": len(targets), "updated": 0, "skipped": 0, "failed": 0}

            for idx, rec in enumerate(targets):
                name = rec.get("name", "")
                sname = safe_filename(name)
                json_path = paths.chars_dir / f"{sname}.json"
                png_path = paths.cards_dir / f"{sname}.png"
                md_path = paths.kb_docs_dir / f"{sname}.md"
                rec_upd = (rec.get("content") or {}).get("updateAt")

                if not force and not fix_missing and json_path.exists() and png_path.exists() and md_path.exists():
                    if json_path.stat().st_size > 0 and png_path.stat().st_size > 0 and md_path.stat().st_size > 0:
                        try:
                            old = json.loads(json_path.read_text(encoding="utf-8"))
                            meta = old.get("meta") or {}
                            if (
                                meta.get("catalog_update_at") == rec_upd
                                and meta.get("template_hash") == template_hash
                                and meta.get("schema_version") == SCHEMA_VERSION
                            ):
                                print(f"[{idx + 1}/{len(targets)}] [SKIP] {name} (up-to-date)")
                                stats["skipped"] += 1
                                continue
                        except Exception:
                            pass

                print(f"[{idx + 1}/{len(targets)}] [SYNC] {name} (entryId={rec.get('entryId')})...")
                try:
                    char_json, kb_md = parse_character_bundle(
                        context,
                        fetch_page,
                        rec,
                        weapon_by_id,
                        weapon_by_name,
                        resonator_by_name,
                        guide_cat_map,
                        entry_cache,
                        template_hash,
                        runtime_paths=paths,
                    )
                    json_path.write_text(json.dumps(char_json, ensure_ascii=False, indent=2), encoding="utf-8")
                    md_path.write_text(kb_md, encoding="utf-8")
                    pw, ph = render_card_png(
                        render_page,
                        jinja_env,
                        char_json,
                        png_path,
                        runtime_paths=paths,
                    )
                    print(f"  -> OK: {json_path.name} | {md_path.name} | {png_path.name} ({pw}x{ph})")
                    stats["updated"] += 1
                except Exception as e:
                    print(f"  -> [ERROR] {name}: {e}")
                    stats["failed"] += 1

                if idx < len(targets) - 1:
                    delay = random.uniform(min_delay, max_delay)
                    print(f"  [SLEEP] {delay:.2f}s")
                    time.sleep(delay)
        finally:
            tmp_html = paths.output_dir / "_render_tmp.html"
            if tmp_html.exists():
                tmp_html.unlink()
            browser.close()

    print(
        f"\n[DONE] total={stats['total']}, updated={stats['updated']}, "
        f"skipped={stats['skipped']}, failed={stats['failed']}"
    )
    if stats["failed"] > 0:
        raise SystemExit(1)
    return stats


def ensure_character_card(
    raw_name: str,
    *,
    force_render: bool = False,
    force_sync: bool = False,
    allow_online_sync: bool = True,
    data_dir: Path | str | None = None,
) -> tuple[str, Path]:
    """根据角色名/外号返回对应一图流 PNG 路径；缺失时按需离线渲染或在线抓取生成。"""
    paths = get_runtime_paths(data_dir)
    resolver = AliasResolver()
    canonical, card_path = resolver.resolve_card_path(raw_name, cards_dir=paths.cards_dir)
    if not canonical:
        raise ValueError("角色名不能为空")

    if force_sync:
        if not allow_online_sync:
            raise PermissionError("当前未允许在线抓取同步")
        sync_wiki(chars=[canonical], force=True, data_dir=paths.data_dir)
        resolved_name, new_card = resolver.resolve_card_path(canonical, cards_dir=paths.cards_dir)
        if new_card:
            return resolved_name, new_card
        raise FileNotFoundError(f"在线同步完成，但未找到角色「{canonical}」的数据，请检查名称是否正确。")

    if not force_render and card_path is not None:
        return canonical, card_path

    json_name, json_path = resolver.resolve_json_path(canonical, data_chars_dir=paths.chars_dir)
    if json_path is not None:
        target_png = paths.cards_dir / f"{json_path.stem}.png"
        render_single_json(json_path, target_png, data_dir=paths.data_dir)
        return json_name, target_png

    if allow_online_sync:
        sync_wiki(chars=[canonical], data_dir=paths.data_dir)
        resolved_name, new_card = resolver.resolve_card_path(canonical, cards_dir=paths.cards_dir)
        if new_card:
            return resolved_name, new_card

    raise FileNotFoundError(
        f"未找到角色「{raw_name}」（归一化：{canonical}）的本地数据或卡片；"
        "请先执行全量/单角色同步，或确认角色名称。"
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="全量/增量同步库街区鸣潮角色图鉴与攻略数据")
    parser.add_argument("--limit", type=int, default=0, help="仅处理前 N 个角色（0 表示全部）")
    parser.add_argument("--force", action="store_true", help="强制全量重刷（忽略增量缓存）")
    parser.add_argument("--fix-missing", action="store_true", help="仅重新抓取并渲染目前缺少武器/声骸/配队数据的角色")
    parser.add_argument("--render-only", action="store_true", help="跳过网络抓取，仅从本地 JSON 重渲染卡片 PNG")
    parser.add_argument("--char", nargs="*", help="仅同步指定角色名")
    parser.add_argument("--min-delay", type=float, default=1.5, help="角色间最小随机休眠秒数")
    parser.add_argument("--max-delay", type=float, default=3.0, help="角色间最大随机休眠秒数")
    parser.add_argument("--data-dir", default=None, help="覆盖持久化数据目录路径（默认自动解析至 data/plugin_data/astrbot_plugin_ww_card）")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    sync_wiki(
        chars=args.char,
        limit=args.limit,
        force=args.force,
        fix_missing=args.fix_missing,
        render_only=args.render_only,
        min_delay=args.min_delay,
        max_delay=args.max_delay,
        data_dir=args.data_dir,
    )


if __name__ == "__main__":
    main()
