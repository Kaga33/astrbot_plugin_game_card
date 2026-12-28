"""库街区《鸣潮》WIKI 数据抓取、清洗与 JSON 解析模块（零 AstrBot 依赖）。"""

from __future__ import annotations

import hashlib
import io
import tempfile
from copy import deepcopy
import re
from collections import OrderedDict
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

from ...material_steps import WW_SKILLS, attach_steps, counts
from ...sync_result import read_local_profile
from ...aliases import normalize_key
from ...dict_cache import (
    first_asset_url,
    trim_transparent_image,
    load_url_manifest,
    should_redownload_asset,
    update_url_manifest_entry,
)
from ...paths import DEFAULT_GAME_ID, GameRuntimePaths, RuntimePaths, get_runtime_paths
from ...quality import evaluate_card_quality, has_profile_mismatch

HOME_URL = "https://wiki.kurobbs.com/mc/home"
CATALOGUE_API_URL = "https://api.kurobbs.com/wiki/core/catalogue/item/getPage"
SCHEMA_VERSION = 2
WW_SOURCE_REVISION = 2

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

# 保留 core.syncer 兼容导出的变量及三元组结构。技能名只用于定位槽位。
MATERIAL_RARITY_KEYWORDS: list[tuple[int, list[str]]] = []
CANONICAL_SKILLS = [
    (name, "", name) for name in ("固有技能", "共鸣回路", "共鸣解放", "变奏技能", "共鸣技能", "常态攻击")
]
_LEGACY_ORDER = "固有技能 > 共鸣回路 > 共鸣解放 > 共鸣技能 > 变奏技能 > 常态攻击"


def safe_int(val: Any, default: int = 0) -> int:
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


def parse_rarity(value: Any) -> int:
    stars = safe_int(value)
    return stars if not isinstance(value, (bool, float)) and 1 <= stars <= 5 else 0


def _resolve_ww_paths(runtime_paths: RuntimePaths | GameRuntimePaths | None) -> GameRuntimePaths:
    if isinstance(runtime_paths, GameRuntimePaths):
        return runtime_paths
    root = runtime_paths or get_runtime_paths()
    return root.for_game(DEFAULT_GAME_ID)


def download_image(
    context,
    url: str,
    target_path: Path,
    *,
    data_dir: Path | None = None,
) -> tuple[str, tuple[int, int] | None]:
    from PIL import Image

    url = first_asset_url(url)
    if not url:
        return "", None
    base_dir = Path(data_dir).resolve() if data_dir is not None else get_runtime_paths().for_game(DEFAULT_GAME_ID).data_dir.resolve()
    try:
        rel_key = target_path.resolve().relative_to(base_dir).as_posix()
    except ValueError:
        return "", None
    target_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path = base_dir / "assets" / ".url_manifest.json"
    manifest = load_url_manifest(manifest_path)
    need_download = should_redownload_asset(target_path, url, manifest, rel_key)
    if need_download:
        tmp_path = None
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
                raise RuntimeError(f"HTTP {resp.status}")
            raw = resp.body()
            # verify 校验容器，load 还会发现截断的像素数据。两步均成功后才允许替换旧图。
            with Image.open(io.BytesIO(raw)) as im:
                im.verify()
            with Image.open(io.BytesIO(raw)) as im:
                im.load()
                if target_path.stem == "portrait_stand":
                    trimmed = trim_transparent_image(im)
                    if trimmed.size != im.size:
                        buf = io.BytesIO()
                        trimmed.save(buf, format="WEBP" if target_path.suffix == ".webp" else "PNG", lossless=True)
                        raw = buf.getvalue()
            with tempfile.NamedTemporaryFile(dir=target_path.parent, delete=False) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(raw)
            tmp_path.replace(target_path)
            update_url_manifest_entry(manifest_path, manifest, rel_key, url)
        except Exception as exc:
            print(f"  [WARN] Image download failed ({target_path.name}): {exc}")
            # 只有稳定槽位的旧素材可以继续使用。保留原指纹，下轮仍会重试。
            if not target_path.is_file():
                return "", None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    try:
        with Image.open(target_path) as img:
            img.load()
            return rel_key, img.size
    except (OSError, ValueError):
        # 已缓存文件损坏时，下次同步必须重下。
        target_path.unlink(missing_ok=True)
        return "", None


def url_ext(url: str) -> str:
    clean_u = url.split("?")[0]
    ext = Path(clean_u).suffix.lower()
    return ext if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif") else ".png"


def download_shared(
    context,
    url: str,
    prefix: str = "img",
    *,
    runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
) -> tuple[str, tuple[int, int] | None]:
    url = first_asset_url(url)
    if not url:
        return "", None
    paths = _resolve_ww_paths(runtime_paths)
    h = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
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
    runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
) -> tuple[str, tuple[int, int] | None]:
    url = first_asset_url(url)
    if not url or not re.fullmatch(r"[0-9]+", str(entry_id)):
        return "", None
    paths = _resolve_ww_paths(runtime_paths)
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
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=18000)
        except Exception:
            pass
        page.wait_for_timeout(1200)
        return captured
    finally:
        page.remove_listener("response", on_resp)


def _success(payload: Any) -> bool:
    return (isinstance(payload, dict) and payload.get("success") is not False
            and str(payload.get("code", 200)) in ("0", "200"))


def catalogue_page(
    payload: dict[str, Any], *, expected_page: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    if not _success(payload):
        raise RuntimeError("库街区目录接口返回错误")
    results = (payload.get("data") or {}).get("results") or {}
    records = results.get("records") or []
    if not isinstance(records, list) or not records:
        raise RuntimeError("库街区目录缺页或目录为空")
    total = safe_int(results.get("total"), -1)
    if total < len(records) or any(not isinstance(row, dict) for row in records):
        raise RuntimeError("库街区目录分页计数或记录格式无效")
    if expected_page is not None:
        if safe_int(results.get("current", expected_page)) != expected_page:
            raise RuntimeError("库街区目录分页不完整，返回页码不符")
        # 库街区可以忽略请求的 limit=100，以响应中的 size 为准。
        if "size" in results:
            size = safe_int(results["size"])
            expected_count = min(size, total - (expected_page - 1) * size)
            if size <= 0 or len(records) != expected_count:
                raise RuntimeError("库街区目录分页不完整，返回条数不符")
            if "pages" in results and safe_int(results["pages"]) != (total + size - 1) // size:
                raise RuntimeError("库街区目录分页不完整，总页数不符")
    return records, total


def _catalogue_item(row: dict[str, Any]) -> dict[str, Any]:
    """部分武器用同站网页链接代替 entryId。目录行自己的 id 不是条目号。"""
    name = str(row.get("name") or "").strip()
    if not name or row.get("invalid"):
        raise RuntimeError("库街区目录含无效项目")
    content = row.get("content") or {}
    link = content.get("linkConfig") or {}
    if row.get("entryId"):
        if link.get("entryId") and str(link["entryId"]) != str(row["entryId"]):
            raise RuntimeError(f"库街区目录「{name}」条目 ID 冲突")
        return row
    url = content.get("linkUrl") or ""
    match = re.fullmatch(r"https://wiki\.kurobbs\.com/mc/item/([1-9][0-9]*)/?", url)
    if (not match or content.get("linkType") != 2 or link.get("linkType") != 2
            or link.get("linkUrl") != url or link.get("entryId") or content.get("title") != name):
        raise RuntimeError(f"库街区目录「{name}」缺少可核实的条目 ID")
    return {**row, "entryId": match[1], "_linked_item": True}


def _request_catalogue(context, sid: int, page_num: int) -> dict[str, Any]:
    resp = context.request.post(
        CATALOGUE_API_URL,
        headers={
            "wiki_type": "9", "source": "h5", "Referer": "https://wiki.kurobbs.com/",
            "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
        },
        data=f"catalogueId={sid}&page={page_num}&limit=100",
        timeout=15000,
    )
    if not resp.ok:
        raise RuntimeError(f"库街区目录请求失败 HTTP {resp.status}")
    return resp.json()


def fetch_catalogue_records(page, fid: int, sid: int, min_expected: int = 1) -> list[dict[str, Any]]:
    """阶段二沿用页面会话，直接分页读取目录，不能把首屏列表当作完整目录。"""
    records: dict[str, dict[str, Any]] = {}
    total = 0
    for num in range(1, 51):
        for attempt in range(3):
            try:
                batch, count = catalogue_page(_request_catalogue(page.context, sid, num), expected_page=num)
                break
            except Exception:
                if attempt == 2:
                    raise
                page.wait_for_timeout(1500)
        if total and total != count:
            raise RuntimeError(f"库街区目录 {fid}/{sid} 翻页时总数变化")
        total = count
        for row in batch:
            rec = _catalogue_item(row)
            eid = str(rec["entryId"])
            if eid in records:
                raise RuntimeError(f"库街区目录 {fid}/{sid} 含重复或冲突的 ID {eid}")
            records[eid] = rec
        if len(records) == total and total >= min_expected:
            return list(records.values())
        if len(records) >= total:
            break
    raise RuntimeError(f"库街区目录 {fid}/{sid} 不完整，仅收到 {len(records)}/{total} 项")


def fetch_entry_cached(page, entry_id: str, cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """同一页面会连续导航，延迟到达的上一条响应不能进入当前 ID 的缓存。"""
    eid = str(entry_id)
    if not re.fullmatch(r"[0-9]+", eid):
        raise ValueError("库街区条目 ID 无效")
    cached = cache.get(eid) or {}
    if str(cached.get("entryId") or cached.get("id")) == eid and cached.get("name"):
        return cached
    resps = fetch_api_on_goto(page, f"https://wiki.kurobbs.com/mc/item/{eid}", ("getEntryDetail",))
    for item in resps.get("getEntryDetail") or []:
        if not _success(item):
            continue
        data = item.get("data")
        if not isinstance(data, dict) or str(data.get("entryId") or data.get("id")) != eid:
            continue
        if not data.get("name") or not (data.get("content") or {}).get("modules"):
            continue
        cache[eid] = data
        return data
    return {}


def _weapon_detail(page, wid: str, row: dict[str, Any], cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    detail = fetch_entry_cached(page, wid, cache) if wid else {}
    if row.get("_linked_item") and (detail.get("orgFullName") or "").split(">")[-1].strip() != "武器":
        raise ValueError(f"武器 {wid} 的链接目标无法核实")
    if row and detail and normalize_key(row.get("name")) != normalize_key(detail.get("name")):
        raise ValueError(f"武器 {wid} 的目录与详情不一致")
    return detail


def _check_character_entry(entry: dict[str, Any], eid: str, name: str, *, topic: bool = False) -> None:
    if not entry or str(entry.get("entryId") or entry.get("id")) != eid:
        raise ValueError(f"库街区条目 {eid} 缺失或 ID 不符")
    if not (entry.get("content") or {}).get("modules"):
        raise ValueError(f"库街区条目 {eid} 未完成")
    expected = {normalize_key(name)}
    if topic and "漂泊者" in name:
        expected.add(normalize_key(name.replace("-男-", "-").replace("-女-", "-")))
    title = normalize_key(entry.get("name"))
    if topic:
        # 专题名可带栏目名，但不能用任意子串匹配（如不同形态、后缀或联名专题）。
        label = r"(?:鸣潮|wiki|共鸣者|角色|养成|攻略|专题页?|一图流|图鉴|图文|[|丨：:/])+"
        title = re.sub(rf"^{label}|{label}$", "", title)
    role = (find_component(entry, comp_type="role-component") or {}).get("role") or {}
    # 实际角色组件使用 title，部分旧页面使用 name。任一明确身份都须吻合。
    if title not in expected or any(
        role.get(key) and normalize_key(role[key]) not in expected for key in ("name", "title")
    ):
        raise ValueError(f"库街区条目 {eid} 与「{name}」身份不符")
    if not topic and not any(role.get(key) for key in ("info", "figures", "roleDescription", "subtitle")):
        raise ValueError(f"库街区条目 {eid} 缺少角色档案")


def find_component(entry: dict[str, Any], *, comp_type: str | None = None, title: str | None = None) -> dict[str, Any] | None:
    for m in (entry.get("content") or {}).get("modules") or []:
        for cp in m.get("components") or []:
            if comp_type and cp.get("type") == comp_type:
                return cp
            if title and cp.get("title") == title:
                return cp
    return None


def find_module(entry: dict[str, Any], keyword: str) -> dict[str, Any] | None:
    for m in (entry.get("content") or {}).get("modules") or []:
        if keyword in (m.get("title") or ""):
            return m
    return None


def _echo_links(html: str) -> list[str]:
    return list(dict.fromkeys(re.findall(
        r"""href=["']https?://wiki\.kurobbs\.com/mc/item/(\d+)["']""", html or "",
    )))


def _echo_skill_note(html: str) -> str:
    """只取首档说明，保留首位装配或接续延奏等增益条件。"""
    parts = []
    for line in clean_html_text(html).splitlines():
        if parts and ("★" in line or "冷却时间" in line):
            break
        if not parts:
            if re.search(r"(?:使用|短按|长按)\s*声骸技能|首位装配", line):
                parts.append(line)
        elif any(key in line for key in ("首位装配", "延奏技能", "最后一段命中")):
            parts.append(line)
            break
    note = " ".join(parts)
    return note[:158] + "…" if len(note) > 160 else note


def _echo_options(
    context, page, cache: dict[str, dict[str, Any]], paths: GameRuntimePaths,
    overview: str, tab: str, set_name: str,
) -> tuple[list[dict[str, Any]], bool]:
    """逐套读取专题行和分页。声骸详情须反向链接到同名合鸣条目。"""
    links = []
    if set_name:
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", overview, flags=re.S):
            cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, flags=re.S)
            if len(cells) >= 2 and normalize_key(clean_html_text(cells[0])) == normalize_key(set_name):
                links.extend(_echo_links(row))
    else:
        links.extend(_echo_links(overview))
    links.extend(_echo_links(tab))
    set_ids = set()
    candidates = []
    partial = False
    for eid in dict.fromkeys(links):
        entry = fetch_entry_cached(page, eid, cache)
        if not entry:
            partial = True
            continue
        title = entry["name"]
        if title.endswith("（合鸣）"):
            if normalize_key(title.removesuffix("（合鸣）")) == normalize_key(set_name):
                set_ids.add(eid)
            continue
        info = find_component(entry, title="声骸信息")
        skill = find_component(entry, title="声骸技能")
        if info or skill:
            candidates.append((entry, info or {}, skill or {}))
            if not set_name:
                break
        elif title.endswith("（声骸）"):
            partial = True

    options = []
    for entry, info, skill in candidates:
        html = info.get("content") or ""
        if set_name:
            backrefs = {eid for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, flags=re.S)
                        if "合鸣效果" in clean_html_text(row) for eid in _echo_links(row)}
            if len(set_ids) != 1 or not set_ids.intersection(backrefs):
                partial = True
                continue
        text = clean_html_text(html)
        cost = re.search(r"「?COST」?\s*(\d)", text)
        tier = re.search(r"声骸等级\s*(\S+)", text)
        tabs = (find_component(entry, title="声骸展示") or {}).get("tabs") or []
        image = re.search(r"""<img[^>]*src=["']([^"']+)["']""", tabs[0].get("content") or "") if tabs else None
        icon, _ = download_shared(context, image.group(1) if image else "", "echo", runtime_paths=paths)
        options.append({
            "name": entry["name"].removesuffix("（声骸）"),
            "cost": int(cost.group(1)) if cost else "",
            "tier": tier.group(1) if tier else "",
            "note": _echo_skill_note(skill.get("content") or ""),
            "icon_local": icon,
        })
    return options, partial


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
    # 不截取小数、带单位的缩写或含分隔符数字的整数前缀。
    pattern = re.compile(r"@@IMG:([^\s@]+)@@\s*([^\s@xX×\*]+)\s*[xX×\*]\s*([1-9][0-9]{0,11})(?=\s|$)")
    items = []
    for img_url, raw_name, count_str in pattern.findall(plain):
        items.append({"name": raw_name.strip(), "count": int(count_str), "icon_url": img_url})
    return items


def _material_row(html: str) -> dict[str, int]:
    parsed = parse_materials_from_html(html)
    if len(parsed) != len(re.findall(r"<img\b", html, re.I)):
        return {}
    return counts(parsed)


def _ascension_steps(tabs: list[dict]) -> dict:
    """按明确的突破阶数与等级上限定位，不依赖标签页顺序。"""
    by_stage = {}
    levels = (20, 40, 50, 60, 70, 80, 90)
    labels = [n + "阶突破" for n in "一二三四五六"]
    for tab in tabs:
        label = tab.get("title")
        if label not in labels or label in by_stage:
            return {}
        i = labels.index(label)
        html = tab.get("content") or ""
        text = re.sub(r"\s+", "", clean_html_text(html))
        if not text.startswith(f"所需等级{levels[i]}等级上限{levels[i+1]}突破素材"):
            return {}
        row = _material_row(html)
        if not row or "贝币" not in row:
            return {}
        by_stage[label] = row
    return {"突破": [by_stage[k] for k in labels]} if len(by_stage) == 6 else {}


def _skill_steps(tabs: list[dict]) -> dict:
    """等级表和分支消耗分开保留。识别不出九个连续等级时仅使用旧版总量。"""
    result, branches = {}, {}
    for tab in tabs:
        title = tab.get("title")
        if title not in WW_SKILLS or title in result:
            return {}
        html = tab.get("content") or ""
        rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.S)
        if len(rows) < 3 or not clean_html_text(html).startswith("分支强化材料消耗"):
            return {}
        headers, cells = [re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S) for tr in rows[-2:]]
        if ([clean_html_text(c).upper() for c in headers] != [f"LV.{n}" for n in range(2, 11)]
                or len(cells) != 9 or clean_html_text(rows[-3]) != "等级"):
            return {}
        result[title] = [_material_row(cell) for cell in cells]
        if any("贝币" not in row for row in result[title]):
            return {}
        branch = "".join(rows[:-3])
        items = parse_materials_from_html(branch)
        if not items or len(items) != len(re.findall(r"<img\b", branch, re.I)):
            return {}
        for entry in items:
            name = entry["name"]
            branches[name] = branches.get(name, 0) + entry["count"]
    return {**result, "分支": [branches]} if len(result) == len(WW_SKILLS) else {}


def _material_tables(tabs: list[dict], *, skill: bool) -> tuple[list[dict], dict]:
    """分阶表缺少页签或含无法识别的材料时，不把剩余各行的和当作满级消耗。"""
    if not tabs or not all(isinstance(t, dict) and isinstance(t.get("content"), str) for t in tabs):
        return [], {}
    steps = _skill_steps(tabs) if skill else _ascension_steps(tabs)
    labels = WW_SKILLS if skill else tuple(n + "阶突破" for n in "一二三四五六")
    if not steps and any(t.get("title") in labels for t in tabs):
        return [], {}
    items = []
    for tab in tabs:
        html = tab["content"]
        parsed = parse_materials_from_html(html)
        if not parsed or len(parsed) != len(re.findall(r"<img\b", html, re.I)):
            return [], {}
        items.extend(parsed)
    return items, steps


def aggregate_materials(
    context,
    raw_items: list[dict[str, Any]],
    *,
    runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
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
                "rarity": 0,
                "icon_local": local_path,
            }
        )
    result.sort(key=lambda x: "贝币" in x["name"])
    return result


def find_topic_id(
    context,
    detail_entry: dict[str, Any],
    char_name: str,
    entry_id: str,
    guide_cat_map: dict[str, int],
) -> str | None:
    """从详情页全模块或攻略目录树中定位角色专题页 entryId。"""
    for mod in (detail_entry.get("content") or {}).get("modules") or []:
        m_title = mod.get("title") or ""
        for cp in mod.get("components") or []:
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
        payload = _request_catalogue(context, cid, 1)
        if _success(payload):
            recs, _ = catalogue_page(payload)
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
    d = read_local_profile(json_path)
    if d is None:
        return True
    if not isinstance(d, dict) or has_profile_mismatch(DEFAULT_GAME_ID, d, file_stem=json_path.stem):
        return True
    meta = d.get("meta") or {}
    return meta.get("schema_version") != SCHEMA_VERSION or has_profile_gaps(d)


def needs_recommendation_review(data: dict[str, Any]) -> bool:
    """只对含旧解析器默认值特征的资料发起补查，不依据模板是否已重绘。"""
    meta = data.get("meta") or {}
    if meta.get("ww_source_revision") or meta.get("overrides_applied"):
        return False
    ch = data.get("character") or {}
    weapons = data.get("weapons") or {}
    return bool(
        (ch.get("chain_summary") or "").startswith("0链核心机制完整")
        or (data.get("skills") or {}).get("priority_text") == _LEGACY_ORDER
        or (data.get("echoes") or {}).get("cost_note") == "毕业：43311"
        or (weapons.get("note") or "").startswith("默认按1阶谐振计算")
        or (meta.get("source_detail_url") and (ch.get("rarity") == 5 or ch.get("element") == "衍射"))
        or any(row.get("label") in {"核心主词条", "双暴 / 词条重心", "90级满突破面板"}
               for row in (data.get("graduation_stats") or {}).get("items") or [])
    )


def verified_legacy_view(data: dict[str, Any]) -> dict[str, Any]:
    """去除旧解析器合成的字段。只处理展示/比较用副本，不改动已存档的 JSON。"""
    meta = data.get("meta") or {}
    if meta.get("ww_source_revision") or meta.get("overrides_applied"):
        return data
    out = deepcopy(data)
    ch = out.get("character") or {}
    if (ch.get("chain_summary") or "").startswith("0链核心机制完整"):
        ch["chain_summary"] = ""
        for node in ch.get("resonance_chains") or []:
            node["recommended"] = False
    skills = out.get("skills") or {}
    if skills.get("priority_text") == _LEGACY_ORDER:
        skills["priority_text"] = ""
    for sk in skills.get("priority") or []:
        sk["level_target"] = ""
        if not sk.get("name") or sk["name"] not in (skills.get("priority_text") or ""):
            sk["rank"] = None
    if skills.get("priority"):
        skills["priority"] = [sk for sk in skills["priority"] if sk.get("rank") or sk.get("icon_local")]
    echoes = out.get("echoes") or {}
    if echoes.get("cost_note") == "毕业：43311":
        echoes.update(cost_plan="", cost_note="", cost_slots=[])
    stats = out.get("graduation_stats") or {}
    if stats.get("items"):
        stats["items"] = [
            row for row in stats["items"]
            if row.get("label") not in {"核心主词条", "双暴 / 词条重心", "90级满突破面板"}
            and row.get("value") != "视队伍循环"
        ]
    weapons = out.get("weapons") or {}
    if (weapons.get("note") or "").startswith("默认按1阶谐振计算"):
        weapons["note"] = ""
        for weapon in weapons.get("items") or []:
            weapon.update(tier="", rarity=0)
    teams = out.get("teams") or {}
    if teams.get("items"):
        teams["items"] = [team for team in teams["items"] if len(team.get("members") or []) > 1]
        for team in teams["items"]:
            for member in team["members"]:
                member["role"] = re.sub(r"^5★ · ", "", member.get("role") or "")
    if meta.get("source_detail_url"):
        # 旧解析器在目录缺星级/属性时写死五星、衍射。历史文件没有标识区分这两种来源。
        if ch.get("rarity") == 5:
            ch["rarity"] = 0
        if ch.get("element") == "衍射":
            ch.update(element="", element_key="default")
        for group in (out.get("materials") or {}).values():
            if isinstance(group, list):
                for mat in group:
                    mat["rarity"] = 0
    return out


def guide_gaps(data: dict[str, Any]) -> list[str]:
    """资料缺口和推送共用判断，模板摘要不参与。"""
    d = verified_legacy_view(data)
    missing = ["unverified_recommendations"] if needs_recommendation_review(data) else []
    if not any(w.get("name") for w in (d.get("weapons") or {}).get("items") or []):
        missing.append("weapons")
    echoes = d.get("echoes") or {}
    if not (echoes.get("sets") or (echoes.get("main_echo") or {}).get("name") or echoes.get("main_stats")):
        missing.append("echoes")
    meta = d.get("meta") or {}
    sets = echoes.get("sets") or []
    if meta.get("ww_echoes_partial") or (
        len(sets) > 1 and not meta.get("overrides_applied")
        and (meta.get("ww_source_revision") in (None, 1)
             or any("main_echoes" not in item for item in sets))
    ):
        missing.append("main_echoes")
    teams = d.get("teams") or {}
    if not (any(len(team.get("members") or []) >= 2 for team in teams.get("items") or [])
            or (teams.get("general_note") or "").strip()):
        missing.append("teams")
    skills = d.get("skills") or {}
    if not (skills.get("priority") and (skills.get("priority_text") or any(
        item.get("rank") for item in skills["priority"]
    ))):
        missing.append("skills")
    chains = (d.get("character") or {}).get("resonance_chains") or []
    known = {node.get("node_num") for node in chains if node.get("title") and node.get("summary")}
    if len(chains) != 6 or known != set(range(1, 7)):
        missing.append("resonance_chains")
    if not all((d.get("materials") or {}).get(k) for k in ("ascension_90", "skill_upgrade")):
        missing.append("materials")
    return missing + evaluate_card_quality(DEFAULT_GAME_ID, d)


def has_profile_gaps(d: dict[str, Any]) -> bool:
    return bool(guide_gaps(d))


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
    runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
) -> tuple[dict[str, Any], str]:
    paths = _resolve_ww_paths(runtime_paths)
    char_name = rec["name"]
    entry_id = str(rec["entryId"])
    rec_content = rec.get("content") or {}
    rec_update_at = rec_content.get("updateAt")
    rarity = parse_rarity(rec_content.get("star"))

    detail_url = f"https://wiki.kurobbs.com/mc/item/{entry_id}"
    detail_entry = fetch_entry_cached(page, entry_id, entry_cache)
    _check_character_entry(detail_entry, entry_id, char_name)

    topic_id = find_topic_id(context, detail_entry, char_name, entry_id, guide_cat_map)
    topic_url = f"https://wiki.kurobbs.com/mc/item/{topic_id}" if topic_id else ""
    topic_entry = fetch_entry_cached(page, topic_id, entry_cache) if topic_id else {}
    if topic_id:
        _check_character_entry(topic_entry, topic_id, char_name, topic=True)

    # 1. Role & Base Info
    detail_role_comp = find_component(detail_entry, comp_type="role-component") or {}
    detail_role = detail_role_comp.get("role") or {}
    topic_role_comp = find_component(topic_entry, comp_type="role-component") or {}
    topic_role = topic_role_comp.get("role") or {}

    info_map = {}
    for item in (detail_role.get("info") or []) + (topic_role.get("info") or []):
        txt = item.get("text") or ""
        if "：" in txt:
            k, v = txt.split("：", 1)
            if v.strip():
                info_map.setdefault(k.strip(), v.strip())

    other_comp = find_component(detail_entry, title="其他信息") or {}
    other_kv = dict(parse_kv_rows(other_comp.get("content") or ""))

    element = info_map.get("属性") or SKILL_ATTR_MAP.get(str(rec_content.get("skillAttr") or ""), "")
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

    figs_list = detail_role.get("figures") or topic_role.get("figures") or []
    fig_by_name = {f.get("name"): f for f in figs_list}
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
                "recommended": False,
                "icon_local": icon_local,
            }
        )

    # 3. Weapons
    weapon_mod = find_module(topic_entry, "武器推荐")
    weapon_comp = (weapon_mod.get("components") or [{}])[0] if weapon_mod else {}
    weapon_tab0_html = (weapon_comp.get("tabs") or [{}])[0].get("content", "") if weapon_comp.get("tabs") else weapon_comp.get("content", "")

    weapon_trs = re.findall(r"<tr[^>]*>(.*?)</tr>", weapon_tab0_html or "", flags=re.S)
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
            sub_w = _weapon_detail(page, wid, cat_w, entry_cache)
            w_name = cat_w.get("name") or sub_w.get("name")
            if not w_name:
                continue
            w_rarity = parse_rarity((cat_w.get("content") or {}).get("star"))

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
                            elif not w_substat and ("：" in ln or ":" in ln) and "详细数值" not in ln:
                                w_substat = ln.replace("：", " ").replace(":", " ").strip()
            if not w_icon_url:
                im = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', tds[0])
                if im:
                    w_icon_url = im.group(1)

            icon_local, _ = download_shared(context, w_icon_url, "wpn", runtime_paths=paths)
            tier = f"{w_rarity}★" if w_rarity else ""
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
            cat_w = weapon_by_id.get(wid) or {}
            sub_w = _weapon_detail(page, wid, cat_w, entry_cache)
            w_name = cat_w.get("name") or sub_w.get("name") or clean_label
            w_rarity = parse_rarity((cat_w.get("content") or {}).get("star"))
            w_atk, w_substat, w_desc = "", "", ""
            w_icon_url = (cat_w.get("content") or {}).get("contentUrl") or ""
            if sub_w:
                if not w_icon_url:
                    base_cp = find_component(sub_w, title="基础信息") or {}
                    icon_match = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', base_cp.get("content") or "")
                    if icon_match:
                        w_icon_url = icon_match.group(1)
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
                            elif not w_substat and ("：" in ln or ":" in ln) and "详细数值" not in ln:
                                w_substat = ln.replace("：", " ").replace(":", " ").strip()
            icon_local, _ = download_shared(context, w_icon_url, "wpn", runtime_paths=paths)
            weapons_list.append(
                {
                    "name": w_name,
                    "skill_name": "",
                    "rarity": w_rarity,
                    "tier": f"{w_rarity}★" if w_rarity else "",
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
    priority_text = topic_growth_kv.get("加点推荐", "")

    skill_intro_comp = find_component(detail_entry, title="技能介绍") or {}
    skill_icon_map: dict[str, str] = {}
    skill_names: set[str] = set()
    for tab in skill_intro_comp.get("tabs") or []:
        t_title = tab.get("title") or ""
        skill_names.add(t_title)
        imgs = re.findall(r'<img[^>]*src=["\']([^"\']+)["\']', tab.get("content") or "")
        if imgs:
            skill_icon_map[t_title] = imgs[0]

    # 相同优先级共享序号；图鉴只给名称、没有加点依据的技能不显示排名和目标等级。
    skill_priority = []
    priority_groups = re.split(r"[＞>]+", priority_text)
    for slot, (name, _, icon_key) in enumerate(CANONICAL_SKILLS, 1):
        rank = next((n for n, group in enumerate(priority_groups, 1) if name in group), None)
        url = skill_icon_map.get(icon_key)
        if not rank and not url and name not in skill_names:
            continue
        icon_local, _ = download_char_asset(
            context, entry_id, url, f"skill_slot_{slot}", runtime_paths=paths
        ) if url else ("", None)
        skill_priority.append({
            "name": name, "rank": rank if len(priority_groups) > 1 else None,
            "level_target": "", "icon_local": icon_local,
        })
    skill_priority.sort(key=lambda sk: sk["rank"] or 99)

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
    echo_kv = dict(parse_kv_rows(echo_tab0_html or ""))

    cost_plan_raw = echo_kv.get("COST分配", "")
    cost_m = re.search(r"([134]{5})", cost_plan_raw)
    cost_str = cost_m.group(1) if cost_m else ""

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
    set_tabs = [tab for tab in echo_tabs[1:3] if tab.get("title")]
    for tab in set_tabs:
        t_html = tab.get("content") or ""
        t_lines = clean_html_text(t_html).splitlines()
        set_name = tab["title"]
        two_pc = next((ln.split("：", 1)[-1].strip() for ln in t_lines if "二件套" in ln), "")
        five_line = next((ln for ln in t_lines if "五件套" in ln or "三件套" in ln), "")
        main_pc_label = "3件套" if "三件套" in five_line else ("5件套" if five_line else "")
        five_pc = re.split(r"[：:]", five_line, maxsplit=1)[-1].strip() if five_line else ""
        if len(five_pc) > 160:
            five_pc = five_pc[:158] + "…"
        imgs = re.findall(r'<img[^>]*src=["\']([^"\']+)["\']', t_html)
        icon_local, _ = download_shared(context, imgs[0], "eset", runtime_paths=paths) if imgs else ("", None)
        echo_sets.append(
            {
                "name": set_name,
                "pieces": main_pc_label,
                "two_pc": two_pc,
                "five_pc": five_pc,
                "main_pc_label": main_pc_label,
                "icon_local": icon_local,
            }
        )

    # 旧结构只存一只主声骸。多套装按各自的来源展示，保留首项兼容旧读取器。
    partial_echoes = False
    main_echo = {"name": "", "cost": "", "tier": "", "note": "", "icon_local": ""}
    for item, tab in zip(echo_sets, set_tabs):
        options, partial = _echo_options(
            context, page, entry_cache, paths, echo_tab0_html or "", tab.get("content") or "", item["name"],
        )
        item["main_echoes"] = options
        partial_echoes |= partial
        if options and not main_echo["name"]:
            main_echo = options[0]
    if not echo_sets:
        options, _ = _echo_options(context, page, entry_cache, paths, echo_tab0_html or "", "", "")
        if options:
            main_echo = options[0]

    gauges = []
    if er_m:
        gauges.append({"label": "共鸣效率阈值", "value": er_m.group(1), "highlight": True})
    if sub_tokens:
        gauges.append({"label": "副词条", "value": " > ".join(sub_tokens[:2])})
    for label, value in (("基础攻击", base_atk), ("基础生命", base_hp), ("基础防御", base_def)):
        if value:
            gauges.append({"label": f"90级{label}", "value": value.group(1)})
    graduation_stats = {"note": sub_stats_raw, "items": gauges}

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
        t_title = tab.get("title") or ""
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
        if len(member_names) not in (2, 3):
            continue

        members = []
        for mn in member_names:
            m_rec = resonator_by_name.get(mn) or {}
            mc = m_rec.get("content") or {}
            m_star = parse_rarity(mc.get("star"))
            m_elem = SKILL_ATTR_MAP.get(str(mc.get("skillAttr") or ""), "")
            m_av_url = mc.get("contentUrl") or ""
            m_av_local, _ = download_shared(context, m_av_url, "mate", runtime_paths=paths)
            role_label = info_map.get("定位", "当前角色") if mn == char_name else " · ".join(
                filter(None, [f"{m_star}★" if m_star else "", m_elem])
            )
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
    raw_asc, asc_steps = _material_tables(asc_cp.get("tabs") or [], skill=False)
    ascension_90 = aggregate_materials(context, raw_asc, runtime_paths=paths)

    skill_mat_cp = find_component(detail_entry, title="技能突破材料") or {}
    raw_skill_mats, skill_steps = _material_tables(skill_mat_cp.get("tabs") or [], skill=True)
    skill_upgrade = aggregate_materials(context, raw_skill_mats, runtime_paths=paths)

    char_json = {
        "meta": {
            "game_id": DEFAULT_GAME_ID,
            "entry_id": entry_id,
            "profile_name": detail_entry["name"],
            "ww_source_revision": WW_SOURCE_REVISION,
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
            "show_bg_splash": bool(banner_url and stand_url and banner_url != stand_url)
            if (banner_url and stand_url)
            else False,
            "avatar_local": avatar_local,
            "camp_icon_local": camp_icon_local,
            "resonance_chains": chain_rows,
            "chain_summary": "",
        },
        "weapons": {
            "order_text": order_text,
            "note": "",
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

    attach_steps("wuthering_waves", char_json["materials"], {
        "ascension_90": asc_steps,
        "skill_upgrade": skill_steps,
    })
    if partial_echoes:
        char_json["meta"]["ww_echoes_partial"] = True
    char_json["meta"]["guide_pending"] = has_profile_gaps(char_json)

    # 8. Clean Markdown for KB
    md_lines = [
        f"# {char_name}" + (f"（{en_name}）" if en_name else "") + " - 鸣潮角色攻略",
        "",
        *(["攻略待补，以下仅列已核实资料。", ""] if char_json["meta"]["guide_pending"] else []),
        "## 基础档案",
        *([f"- **星级**：{rarity}★"] if rarity else []),
        *([f"- **属性**：{element}"] if element else []),
        *([f"- **武器类型**：{weapon_type}"] if weapon_type else []),
        *([f"- **身份/所属**：{char_json['character']['title']}"] if char_json["character"]["title"] else []),
        *([f"- **定位标签**：{' / '.join(role_tags)}"] if role_tags else []),
    ]
    if other_kv.get("实装版本"):
        md_lines.append(f"- **实装版本**：{other_kv['实装版本']}")
    if char_json["character"]["role_comment"]:
        md_lines.append(f"- **角色简评**：{char_json['character']['role_comment']}")
    md_lines.append(f"- **图鉴详情**：{detail_url}")
    if topic_url:
        md_lines.append(f"- **攻略专题**：{topic_url}")

    if topic_entry:
        for mod in (topic_entry.get("content") or {}).get("modules") or []:
            m_title = (mod.get("title") or "").strip()
            if not m_title or "仅供参考" in m_title:
                continue
            md_lines.extend(["", f"## {m_title}"])
            for cp in mod.get("components") or []:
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
