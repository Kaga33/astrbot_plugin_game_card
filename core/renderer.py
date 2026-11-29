"""基于 Jinja2 + Playwright Chromium 的鸣潮角色一图流卡片渲染器。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image
from playwright.sync_api import sync_playwright

from .aliases import AliasResolver, safe_filename
from .paths import (
    TEMPLATE_PATH,
    TEMPLATES_DIR,
    WEAPON_TYPES_DIR,
    RuntimePaths,
    get_runtime_paths,
)


def fmt_count(value: int | str) -> str:
    """将材料数量格式化为紧凑中文单位（如 170000 -> 17万）。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return str(value)
    if n >= 10000:
        w = n / 10000
        return f"{int(w)}万" if w.is_integer() else f"{w:.1f}万"
    return str(n)


def get_template_hash(template_path: Path = TEMPLATE_PATH) -> str:
    """计算当前 HTML 模板摘要，用于增量渲染判断。"""
    return hashlib.sha256(Path(template_path).read_bytes()).hexdigest()[:16]


def create_jinja_env(templates_dir: Path = TEMPLATES_DIR) -> Environment:
    """初始化配置好自定义过滤器的 Jinja2 模板环境。"""
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["fmt_count"] = fmt_count
    return env


def rewrite_paths_for_render(obj: Any, base_dir: Path | None = None) -> Any:
    """将 JSON 中的本地相对资源路径转换为 file:// URI，供无头浏览器离线加载。"""
    resolved_base = get_runtime_paths().data_dir if base_dir is None else Path(base_dir)
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k.endswith("_local") and isinstance(v, str) and v:
                p = Path(v)
                if not p.is_absolute():
                    p = resolved_base / p
                out[k] = p.resolve().as_uri() if p.exists() else ""
            else:
                out[k] = rewrite_paths_for_render(v, base_dir=resolved_base)
        return out
    if isinstance(obj, list):
        return [rewrite_paths_for_render(x, base_dir=resolved_base) for x in obj]
    return obj


def load_weapon_type_icon_uri(
    weapon_type: str,
    weapon_types_dir: Path = WEAPON_TYPES_DIR,
) -> str:
    """读取武器类型单色图标并内联为 Base64 Data URI（绕过 file:// 下 CSS mask 跨域限制）。"""
    wt = (weapon_type or "").strip()
    if not wt:
        return ""
    icon_path = Path(weapon_types_dir) / f"{wt}.png"
    if not icon_path.is_file():
        return ""
    encoded = base64.b64encode(icon_path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def render_card_png(
    render_page,
    jinja_env: Environment,
    char_json: dict[str, Any],
    png_out: Path,
    *,
    runtime_paths: RuntimePaths | None = None,
) -> tuple[int, int]:
    """将单份角色结构化 JSON 渲染为 2x 高清 PNG 长图并返回像素尺寸。"""
    paths = runtime_paths or get_runtime_paths()
    template = jinja_env.get_template("card.html")
    render_ctx = rewrite_paths_for_render(char_json, base_dir=paths.data_dir)
    char_info = render_ctx.get("character")
    if isinstance(char_info, dict):
        char_info["weapon_type_icon_uri"] = load_weapon_type_icon_uri(
            char_info.get("weapon_type", "")
        )
    rendered_html = template.render(**render_ctx)

    paths.output_dir.mkdir(parents=True, exist_ok=True)
    tmp_html = paths.output_dir / f"_render_tmp_{os.getpid()}_{threading.get_ident()}.html"
    tmp_html.write_text(rendered_html, encoding="utf-8")

    try:
        render_page.goto(tmp_html.resolve().as_uri(), wait_until="networkidle")
        render_page.evaluate("() => document.fonts.ready")
        render_page.wait_for_timeout(300)

        broken = render_page.evaluate(
            "() => Array.from(document.querySelectorAll('img')).filter(i => !i.complete || i.naturalWidth === 0).map(i => i.getAttribute('src'))"
        )
        if broken:
            char_name = (char_json.get("character") or {}).get("name", "unknown")
            raise RuntimeError(f"Broken images in {char_name}: {broken}")

        png_out.parent.mkdir(parents=True, exist_ok=True)
        render_page.locator("#card-root").screenshot(path=str(png_out))
    finally:
        tmp_html.unlink(missing_ok=True)

    with Image.open(png_out) as im:
        return im.size


def render_single_json(
    json_path: Path,
    png_out: Path | None = None,
    *,
    update_template_hash: bool = True,
    data_dir: Path | str | None = None,
) -> tuple[Path, tuple[int, int]]:
    """独立渲染单个角色 JSON 为卡片 PNG（自动启停 Playwright）。"""
    jp = Path(json_path)
    if not jp.is_file():
        raise FileNotFoundError(f"角色数据文件不存在: {jp}")

    paths = get_runtime_paths(data_dir)
    char_json = json.loads(jp.read_text(encoding="utf-8"))
    target_png = Path(png_out) if png_out else (paths.cards_dir / f"{jp.stem}.png")
    jinja_env = create_jinja_env()
    template_hash = get_template_hash()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            render_page = browser.new_page(
                viewport={"width": 900, "height": 1200},
                device_scale_factor=2,
            )
            size = render_card_png(
                render_page,
                jinja_env,
                char_json,
                target_png,
                runtime_paths=paths,
            )
        finally:
            browser.close()

    if update_template_hash:
        char_json.setdefault("meta", {})["template_hash"] = template_hash
        jp.write_text(json.dumps(char_json, ensure_ascii=False, indent=2), encoding="utf-8")

    return target_png, size


def render_local_cards(
    char_names: list[str] | None = None,
    limit: int = 0,
    *,
    data_dir: Path | str | None = None,
) -> dict[str, int]:
    """跳过网络爬取，离线重渲染本地已同步的角色卡片 PNG。"""
    paths = get_runtime_paths(data_dir)
    paths.cards_dir.mkdir(parents=True, exist_ok=True)
    template_hash = get_template_hash()
    jinja_env = create_jinja_env()
    resolver = AliasResolver()

    json_files = sorted(paths.chars_dir.glob("*.json"))
    if char_names:
        wanted = {safe_filename(resolver.resolve_name(c)) for c in char_names if c and c.strip()}
        wanted |= {safe_filename(c) for c in char_names if c and c.strip()}
        json_files = [p for p in json_files if p.stem in wanted]
    if limit > 0:
        json_files = json_files[:limit]

    stats = {"total": len(json_files), "updated": 0, "skipped": 0, "failed": 0}
    if not json_files:
        return stats

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            render_page = browser.new_page(
                viewport={"width": 900, "height": 1200},
                device_scale_factor=2,
            )
            for idx, jp in enumerate(json_files, start=1):
                try:
                    char_json = json.loads(jp.read_text(encoding="utf-8"))
                    png_path = paths.cards_dir / f"{jp.stem}.png"
                    pw, ph = render_card_png(
                        render_page,
                        jinja_env,
                        char_json,
                        png_path,
                        runtime_paths=paths,
                    )
                    char_json.setdefault("meta", {})["template_hash"] = template_hash
                    jp.write_text(
                        json.dumps(char_json, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    print(f"[{idx}/{len(json_files)}] [RENDER] {jp.stem} -> {png_path.name} ({pw}x{ph})")
                    stats["updated"] += 1
                except Exception as e:
                    print(f"[{idx}/{len(json_files)}] [ERROR] {jp.stem}: {e}")
                    stats["failed"] += 1
        finally:
            browser.close()

    return stats
