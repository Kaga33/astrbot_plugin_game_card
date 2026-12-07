"""基于 Jinja2 + Playwright Chromium 的多游戏高清一图流卡片渲染器（零 AstrBot 依赖）。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import urllib.parse
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .aliases import AliasResolver, safe_filename
from .dict_cache import are_same_portrait_assets, trim_portrait_file_if_needed
from .paths import (
    DEFAULT_GAME_ID,
    TEMPLATE_PATH,
    TEMPLATES_DIR,
    WEAPON_TYPES_DIR,
    GameRuntimePaths,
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
    """计算当前 HTML 模板摘要（含 base.html 与 card_ww.html 继承链），用于增量渲染判断。"""
    target = Path(template_path)
    if target.name == "card.html":
        ww_path = target.parent / "card_ww.html"
        if ww_path.is_file():
            target = ww_path
    hasher = hashlib.sha256()
    base_path = target.parent / "base.html"
    if base_path.is_file() and base_path.resolve() != target.resolve():
        hasher.update(base_path.read_bytes())
    hasher.update(target.read_bytes())
    return hasher.hexdigest()[:16]


def create_jinja_env(templates_dir: Path = TEMPLATES_DIR) -> Environment:
    """初始化配置好自定义过滤器的 Jinja2 模板环境。"""
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["fmt_count"] = fmt_count
    return env


def rewrite_paths_for_render(
    obj: Any,
    base_dir: Path | None = None,
    *,
    fallback_base_dirs: Sequence[Path] | None = None,
) -> Any:
    """将 JSON 中的本地相对资源路径转换为 file:// URI，供无头浏览器离线加载（限制在允许目录内）。"""
    resolved_base = get_runtime_paths().assets_dir.parent if base_dir is None else Path(base_dir)
    fallbacks = [Path(d) for d in (fallback_base_dirs or ())]
    allowed_roots = [resolved_base.resolve(), *(d.resolve() for d in fallbacks)]

    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k.endswith("_local") and isinstance(v, str) and v:
                p = Path(v)
                if p.is_absolute():
                    try:
                        rp = p.resolve()
                        if rp.exists() and any(rp.is_relative_to(root) for root in allowed_roots):
                            out[k] = rp.as_uri()
                        else:
                            out[k] = ""
                    except OSError:
                        out[k] = ""
                else:
                    matched = ""
                    for candidate_base in (resolved_base, *fallbacks):
                        try:
                            root_resolved = candidate_base.resolve()
                            cand = (candidate_base / p).resolve()
                            if cand.is_relative_to(root_resolved) and cand.exists():
                                matched = cand.as_uri()
                                break
                        except OSError:
                            continue
                    out[k] = matched
            else:
                out[k] = rewrite_paths_for_render(
                    v,
                    base_dir=resolved_base,
                    fallback_base_dirs=fallbacks,
                )
        return out
    if isinstance(obj, list):
        return [
            rewrite_paths_for_render(
                x,
                base_dir=resolved_base,
                fallback_base_dirs=fallbacks,
            )
            for x in obj
        ]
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


def _resolve_game_and_root_paths(
    runtime_paths: RuntimePaths | GameRuntimePaths | None,
    game_id: str,
) -> tuple[RuntimePaths, GameRuntimePaths]:
    if isinstance(runtime_paths, GameRuntimePaths):
        root_paths = RuntimePaths.from_data_dir(runtime_paths.root_data_dir)
        return root_paths, runtime_paths
    root_paths = runtime_paths or get_runtime_paths()
    return root_paths, root_paths.for_game(game_id)


def _resolve_local_asset_path(
    val: str,
    allowed_roots: Sequence[Path],
) -> Path | None:
    """将 file:// URI、绝对或相对资产路径安全解析为存在且位于允许根目录内的本地文件路径。"""
    if not isinstance(val, str) or not val.strip():
        return None
    raw = val.strip()
    roots = [Path(r).resolve() for r in allowed_roots]
    try:
        if raw.startswith("file://"):
            parsed = urllib.parse.urlparse(raw)
            cand = Path(urllib.request.url2pathname(parsed.path))
        else:
            p = Path(raw)
            if p.is_absolute():
                cand = p
            else:
                for root in roots:
                    joined = (root / p).resolve()
                    if joined.is_relative_to(root) and joined.is_file() and joined.stat().st_size > 0:
                        return joined
                return None
        rp = cand.resolve()
        if not rp.is_file() or rp.stat().st_size == 0:
            return None
        if roots and not any(rp.is_relative_to(root) for root in roots):
            return None
        return rp
    except OSError:
        return None


def prepare_portrait_assets_for_render(
    render_ctx: dict[str, Any],
    allowed_roots: Sequence[Path] = (),
) -> None:
    """渲染前统一检测同图重影（设置 show_bg_splash=False）并裁剪前景立绘多余透明留白。"""
    try:
        char_info = render_ctx.get("character")
        if not isinstance(char_info, dict):
            return
        portrait_val = char_info.get("portrait_local") or ""
        stand_val = char_info.get("portrait_stand_local") or ""
        portrait_path = _resolve_local_asset_path(portrait_val, allowed_roots) if portrait_val else None
        stand_path = _resolve_local_asset_path(stand_val, allowed_roots) if stand_val else None

        if portrait_path is not None and stand_path is not None:
            if are_same_portrait_assets(portrait_path, stand_path):
                char_info["show_bg_splash"] = False

        if stand_path is not None:
            if stand_path.name in ("stand.png", "portrait_stand.png"):
                trim_portrait_file_if_needed(stand_path)
        elif portrait_path is not None and portrait_path.name == "portrait.png":
            trim_portrait_file_if_needed(portrait_path)
    except Exception:
        pass


def render_card_png(
    render_page,
    jinja_env: Environment,
    char_json: dict[str, Any],
    png_out: Path,
    *,
    runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
    template_name: str | None = None,
    game_id: str = DEFAULT_GAME_ID,
    adapter: Any = None,
) -> tuple[int, int]:
    """将单份角色结构化 JSON 渲染为 2x 高清 PNG 长图并返回像素尺寸。"""
    effective_gid = (
        getattr(adapter, "game_id", None)
        or (char_json.get("meta") or {}).get("game_id")
        or game_id
        or DEFAULT_GAME_ID
    )
    root_paths, game_paths = _resolve_game_and_root_paths(runtime_paths, effective_gid)

    resolved_tpl = (
        template_name
        or (getattr(adapter, "template_name", None))
        or ("card_ww.html" if effective_gid == DEFAULT_GAME_ID else f"card_{effective_gid}.html")
    )
    template = jinja_env.get_template(resolved_tpl)

    render_ctx = rewrite_paths_for_render(
        char_json,
        base_dir=game_paths.data_dir,
        fallback_base_dirs=(root_paths.data_dir,),
    )
    if adapter is not None and hasattr(adapter, "prepare_render_context"):
        render_ctx = adapter.prepare_render_context(render_ctx, game_paths=game_paths)
    else:
        prepare_portrait_assets_for_render(
            render_ctx,
            allowed_roots=(game_paths.data_dir, root_paths.data_dir),
        )
        if resolved_tpl in ("card.html", "card_ww.html"):
            char_info = render_ctx.get("character")
            if isinstance(char_info, dict) and not char_info.get("weapon_type_icon_uri"):
                char_info["weapon_type_icon_uri"] = load_weapon_type_icon_uri(
                    char_info.get("weapon_type", "")
                )

    rendered_html = template.render(**render_ctx)

    game_paths.output_dir.mkdir(parents=True, exist_ok=True)
    tmp_html = game_paths.output_dir / f"_render_tmp_{os.getpid()}_{threading.get_ident()}.html"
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

    from PIL import Image

    with Image.open(png_out) as im:
        return im.size


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """原子写入文本文件：先写同目录临时文件再 os.replace，避免半写入或残缺状态。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(content, encoding=encoding)
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def render_and_commit_character(
    render_page,
    jinja_env: Environment,
    char_json: dict[str, Any],
    kb_md: str,
    json_path: Path,
    md_path: Path,
    png_path: Path,
    *,
    runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
    template_name: str | None = None,
    game_id: str = DEFAULT_GAME_ID,
    adapter: Any = None,
) -> tuple[int, int]:
    """先渲染 PNG 到临时文件，成功后再依次原子替换 PNG、KB Markdown 与 JSON。"""
    png_target = Path(png_path)
    png_target.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = png_target.with_name(
        f".{png_target.stem}.{os.getpid()}.{threading.get_ident()}.tmp.png"
    )
    try:
        pw, ph = render_card_png(
            render_page,
            jinja_env,
            char_json,
            tmp_png,
            runtime_paths=runtime_paths,
            template_name=template_name,
            game_id=game_id,
            adapter=adapter,
        )
        os.replace(tmp_png, png_target)
    except Exception:
        tmp_png.unlink(missing_ok=True)
        raise

    atomic_write_text(md_path, kb_md)
    atomic_write_text(json_path, json.dumps(char_json, ensure_ascii=False, indent=2))
    return pw, ph


def _resolve_adapter_and_template(
    game_id: str,
    template_name: str | None,
) -> tuple[Any, str, Path]:
    adapter = None
    try:
        from .registry import get_adapter

        adapter = get_adapter(game_id)
    except Exception:
        adapter = None

    resolved_tpl = (
        template_name
        or (adapter.template_name if adapter is not None else None)
        or ("card_ww.html" if game_id == DEFAULT_GAME_ID else f"card_{game_id}.html")
    )
    tpl_path = TEMPLATES_DIR / resolved_tpl
    if not tpl_path.is_file():
        tpl_path = TEMPLATE_PATH
    return adapter, resolved_tpl, tpl_path


def render_single_json(
    json_path: Path,
    png_out: Path | None = None,
    *,
    update_template_hash: bool = True,
    data_dir: Path | str | None = None,
    game_id: str = DEFAULT_GAME_ID,
    template_name: str | None = None,
) -> tuple[Path, tuple[int, int]]:
    """独立渲染单个角色 JSON 为卡片 PNG（自动启停 Playwright）。"""
    jp = Path(json_path)
    if not jp.is_file():
        raise FileNotFoundError(f"角色数据文件不存在: {jp}")

    root_paths = get_runtime_paths(data_dir)
    char_json = json.loads(jp.read_text(encoding="utf-8"))
    effective_gid = (char_json.get("meta") or {}).get("game_id") or game_id or DEFAULT_GAME_ID
    game_paths = root_paths.for_game(effective_gid)
    adapter, resolved_tpl, tpl_path = _resolve_adapter_and_template(effective_gid, template_name)

    target_png = Path(png_out) if png_out else (game_paths.cards_dir / f"{jp.stem}.png")
    jinja_env = create_jinja_env()
    template_hash = get_template_hash(tpl_path)

    from playwright.sync_api import sync_playwright

    target_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = target_png.with_name(
        f".{target_png.stem}.{os.getpid()}.{threading.get_ident()}.tmp.png"
    )
    try:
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
                    tmp_png,
                    runtime_paths=game_paths,
                    template_name=resolved_tpl,
                    game_id=effective_gid,
                    adapter=adapter,
                )
            finally:
                browser.close()
        os.replace(tmp_png, target_png)
    except Exception:
        tmp_png.unlink(missing_ok=True)
        raise

    if update_template_hash:
        char_json.setdefault("meta", {})["template_hash"] = template_hash
        atomic_write_text(jp, json.dumps(char_json, ensure_ascii=False, indent=2))

    return target_png, size


def render_local_cards(
    char_names: list[str] | None = None,
    limit: int = 0,
    *,
    data_dir: Path | str | None = None,
    game_id: str = DEFAULT_GAME_ID,
    template_name: str | None = None,
) -> dict[str, int]:
    """跳过网络爬取，离线重渲染本地已同步的角色卡片 PNG。"""
    root_paths = get_runtime_paths(data_dir)
    game_paths = root_paths.for_game(game_id)
    game_paths.cards_dir.mkdir(parents=True, exist_ok=True)

    adapter, resolved_tpl, tpl_path = _resolve_adapter_and_template(game_id, template_name)
    template_hash = get_template_hash(tpl_path)
    jinja_env = create_jinja_env()
    resolver = adapter.get_resolver(runtime_paths=root_paths) if adapter is not None else AliasResolver()

    json_files = sorted(game_paths.chars_dir.glob("*.json"))
    if char_names:
        wanted = {safe_filename(resolver.resolve_name(c)) for c in char_names if c and c.strip()}
        wanted |= {safe_filename(c) for c in char_names if c and c.strip()}
        json_files = [p for p in json_files if p.stem in wanted]
    if limit > 0:
        json_files = json_files[:limit]

    stats = {"total": len(json_files), "updated": 0, "skipped": 0, "failed": 0}
    if not json_files:
        return stats

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            render_page = browser.new_page(
                viewport={"width": 900, "height": 1200},
                device_scale_factor=2,
            )
            for idx, jp in enumerate(json_files, start=1):
                tmp_png: Path | None = None
                try:
                    char_json = json.loads(jp.read_text(encoding="utf-8"))
                    png_path = game_paths.cards_dir / f"{jp.stem}.png"
                    tmp_png = png_path.with_name(
                        f".{png_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.png"
                    )
                    pw, ph = render_card_png(
                        render_page,
                        jinja_env,
                        char_json,
                        tmp_png,
                        runtime_paths=game_paths,
                        template_name=resolved_tpl,
                        game_id=game_id,
                        adapter=adapter,
                    )
                    os.replace(tmp_png, png_path)
                    tmp_png = None
                    char_json.setdefault("meta", {})["template_hash"] = template_hash
                    atomic_write_text(
                        jp,
                        json.dumps(char_json, ensure_ascii=False, indent=2),
                    )
                    print(f"[{idx}/{len(json_files)}] [RENDER] {jp.stem} -> {png_path.name} ({pw}x{ph})")
                    stats["updated"] += 1
                except Exception as e:
                    if tmp_png is not None:
                        tmp_png.unlink(missing_ok=True)
                    print(f"[{idx}/{len(json_files)}] [ERROR] {jp.stem}: {e}")
                    stats["failed"] += 1
        finally:
            browser.close()

    return stats
