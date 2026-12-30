"""基于 Jinja2 + Playwright Chromium 的多游戏高清一图流卡片渲染器（零 AstrBot 依赖）。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from jinja2 import Environment, FileSystemLoader, TemplateSyntaxError, meta, select_autoescape

from .aliases import AliasResolver, _is_public_file, safe_filename, select_sync_targets
from .card_transaction import card_guard, game_for_directory, guard_directory, pending_card
from .storage import durable_write_text as atomic_write_text, file_lock
from .dict_cache import are_same_portrait_assets, should_preserve_existing_card, trim_portrait_file_if_needed
from .quality import evaluate_card_quality, has_profile_mismatch, is_name_index
from .portrait import portrait_focus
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
    if n >= 10000 and n % 100 == 0:
        return f"{n / 10000:g}万"
    return str(n)


@lru_cache(maxsize=64)
def _template_references(source: bytes) -> tuple[str, ...]:
    """仅分析静态引用，按源码缓存语法解析，不缓存文件内容的读取结果。"""
    try:
        tree = Environment().parse(source.decode("utf-8"))
    except TemplateSyntaxError:
        # 摘要仍包含损坏的源码。让实际渲染走统一失败回退，查询旧图时不抛模板异常。
        return ()
    return tuple(name for name in meta.find_referenced_templates(tree) if name)


def get_template_hash(template_path: Path = TEMPLATE_PATH) -> str:
    """追踪游戏模板、共享底板及静态继承、导入和包含的局部模板。"""
    target = Path(template_path)
    if target.name == "card.html":
        ww_path = target.parent / "card_ww.html"
        if ww_path.is_file():
            target = ww_path
    # Python 侧构图规则变化时单独升级。发布版本、同步日期均不参与摘要。
    hasher = hashlib.sha256(b"card-layout-v4\0")
    if target.name == "card_genshin.html":
        hasher.update(b"genshin-portrait-v1\0")
    root = target.parent
    seen: set[str] = set()

    def add_template(name: str) -> None:
        if name in seen or Path(name).anchor or ".." in Path(name).parts:
            return
        seen.add(name)
        # Jinja 会统一换行。同一模板在 Git 的 Windows 检出和 ZIP 安装之间应复用缓存。
        source = (root / name).read_bytes().replace(b"\r\n", b"\n")
        hasher.update(name.encode("utf-8") + b"\0" + source + b"\0")
        for ref in _template_references(source):
            if ref not in seen and (root / ref).is_file():
                add_template(ref)

    if (root / "base.html").is_file():
        add_template("base.html")
    add_template(target.name)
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
    require_assets: bool = False,
    local_files: dict[str, Path] | None = None,
) -> Any:
    """将允许目录内的素材转为统一 URI。可同时记录本次核验过的文件，供浏览器离线内嵌。"""
    base = get_runtime_paths().assets_dir.parent if base_dir is None else Path(base_dir)
    roots = [base.resolve(), *(Path(d).resolve() for d in (fallback_base_dirs or ()))]
    resolved: dict[str, str] = {}

    def asset(value: str) -> str:
        if value in resolved:
            return resolved[value]
        path = Path(value)
        for root in roots:
            try:
                candidate = (root / path).resolve()
                if not candidate.is_relative_to(root) or not candidate.is_file():
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            uri = candidate.as_uri()
            if local_files is not None:
                local_files[uri] = candidate
            resolved[value] = uri
            return uri
        if require_assets:
            raise FileNotFoundError(f"卡片引用的本地素材不可用：{path.name}")
        return ""

    def rewrite(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: asset(v) if k.endswith("_local") and isinstance(v, str) and v else rewrite(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [rewrite(v) for v in value]
        return value

    return rewrite(obj)


_IMAGE_FILE = re.compile(r"""(<img\b[^>]*?\bsrc\s*=\s*["'])(file://[^"']+)(["'])""", re.I)


def _inline_card_images(html: str, files: dict[str, Path]) -> str:
    """只内嵌实际展示且已校验的本地位图，保留原始画质。HTML 文本本身不能指定读取路径。"""
    from PIL import Image

    cache: dict[str, str] = {}

    def inline(match: re.Match[str]) -> str:
        prefix, uri, suffix = match.groups()
        if uri not in cache:
            path = files.get(uri)
            if not path or path.resolve() != path:
                raise ValueError("未核实的卡片素材路径")
            with path.open("rb") as stream:
                with Image.open(stream, formats=("PNG", "JPEG", "WEBP", "GIF", "AVIF")) as img:
                    mime = Image.MIME[img.format]
                    stream.seek(0)
                    encoded = base64.b64encode(stream.read()).decode("ascii")
            cache[uri] = f"data:{mime};base64,{encoded}"
        return prefix + cache[uri] + suffix

    return _IMAGE_FILE.sub(inline, html)


def load_weapon_type_icon_uri(
    weapon_type: str,
    weapon_types_dir: Path = WEAPON_TYPES_DIR,
) -> str:
    """读取武器类型单色图标并内联为 Base64 Data URI（绕过 file:// 下 CSS mask 跨域限制）。"""
    wt = str(weapon_type or "").strip()
    if not wt or wt != safe_filename(wt):
        return ""
    icon_path = Path(weapon_types_dir) / f"{wt}.png"
    if not icon_path.is_file() or icon_path.resolve().parent != Path(weapon_types_dir).resolve():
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
        char_info.pop("portrait_focus", None)
        portrait = char_info.get("portrait_local")
        stand = char_info.get("portrait_stand_local")
        background = char_info.get("portrait_bg_local") or (portrait if stand else "")
        stand_path = _resolve_local_asset_path(stand or portrait, allowed_roots)
        bg_path = _resolve_local_asset_path(background, allowed_roots)
        if stand_path is None:
            return
        if not bg_path or are_same_portrait_assets(bg_path, stand_path):
            char_info["show_bg_splash"] = False
        if (stand_path.stem in ("stand", "portrait_stand", "portrait")
                and stand_path.suffix.lower() in (".png", ".webp")):
            trim_portrait_file_if_needed(stand_path)
        avatar_path = _resolve_local_asset_path(char_info.get("avatar_local"), allowed_roots)
        if avatar_path:
            char_info["portrait_focus"] = portrait_focus(stand_path, avatar_path)
    except (OSError, ValueError, ImportError):
        # 取景是增强项，仍由渲染页统一检查图像是否能解码。
        return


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
    require_assets: bool = False,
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

    local_files: dict[str, Path] = {}
    render_ctx = rewrite_paths_for_render(
        char_json,
        base_dir=game_paths.data_dir,
        fallback_base_dirs=(root_paths.data_dir,),
        require_assets=require_assets,
        local_files=local_files,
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
        if isinstance(char_info, dict):
            # 仅允许由本地白名单目录生成的图标进入 CSS。
            char_info["weapon_type_icon_uri"] = load_weapon_type_icon_uri(char_info.get("weapon_type", ""))

    # 旧缓存可由适配器先做展示层中文化，仍有明显未翻译字段时不得刷新成功标记。
    if require_assets:
        invalid = [issue for issue in evaluate_card_quality(effective_gid, render_ctx)
                   if issue.startswith(("english_leak:", "dirty_wiki_markup:"))]
        if invalid:
            raise ValueError(f"旧资料含未处理的展示字段：{', '.join(invalid)}")
    rendered_html = _inline_card_images(template.render(**render_ctx), local_files)
    render_page.set_content(rendered_html, wait_until="load")
    render_page.evaluate("() => document.fonts.ready")
    broken = render_page.evaluate(
        "() => Array.from(document.images).filter(i => !i.complete || !i.naturalWidth)"
        ".map(i => i.alt || i.className || 'image')"
    )
    if broken:
        char_name = (char_json.get("character") or {}).get("name", "unknown")
        raise RuntimeError(f"Broken images in {char_name}: {broken}")

    png_out.parent.mkdir(parents=True, exist_ok=True)
    render_page.locator("#card-root").screenshot(path=str(png_out))

    from PIL import Image

    with Image.open(png_out) as im:
        return im.size


def _file_revision(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns
    except FileNotFoundError:
        return None


@contextmanager
def _restore_on_failure(path: Path) -> Iterator[None]:
    """独立导出到自定义路径时保留原有异常保护，不允许日志指定运行目录外的路径。"""
    if path.is_symlink():
        raise ValueError("拒绝替换卡片文件的符号链接")
    before = _file_revision(path)
    backup = path.with_name(f".{uuid4().hex}.bak")
    if before is not None:
        try:
            os.link(path, backup)
        except OSError:
            # FAT 等不支持硬链接的文件系统仍可保留旧图。
            try:
                shutil.copy2(path, backup)
            except OSError:
                backup.unlink(missing_ok=True)
                raise
    try:
        yield
    except BaseException:
        if before is None:
            path.unlink(missing_ok=True)
        elif _file_revision(path) != before:
            os.replace(backup, path)
        else:
            backup.unlink(missing_ok=True)
        raise
    else:
        if before is not None:
            # JSON 已提交，清理备份失败不能触发外层旧图回滚。
            with suppress(OSError):
                backup.unlink(missing_ok=True)


def _check_latest_data(jp: Path, data: dict[str, Any], game_id: str) -> None:
    """同步进程渲染前的检查可能已过期，提交时复核当前版本。"""
    if not jp.is_file():
        return
    try:
        previous = json.loads(jp.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return
    if has_profile_mismatch(game_id, previous, file_stem=jp.stem):
        return
    if should_preserve_existing_card(previous, data, game_id=game_id):
        raise ValueError("当前卡片资料更完整，取消覆盖")
    before = str((previous.get("meta") or {}).get("fetched_at") or "")
    after = str((data.get("meta") or {}).get("fetched_at") or "")
    if not before or not after:
        return
    try:
        older = (datetime.fromisoformat(after.replace("Z", "+00:00")).astimezone()
                 < datetime.fromisoformat(before.replace("Z", "+00:00")).astimezone())
    except (OverflowError, OSError, ValueError):
        # 旧版并非所有来源都提供 ISO 时间，无法比较时保留原有保护。
        older = before > after
    if older:
        raise ValueError("已有抓取时间更晚的角色资料，取消覆盖")


@contextmanager
def _preview_guard(gp: GameRuntimePaths | None, name: str, adapter=None) -> Iterator[None]:
    """调用方已持卡片锁。仅在本地读写时复查预告，不跨渲染或联网持锁。"""
    if gp and adapter is None:
        from .registry import get_adapter
        with suppress(KeyError):
            adapter = get_adapter(gp.game_id)
    if not gp or not getattr(adapter, "tracks_previews", False):
        yield
        return
    from .preview_state import preview_lock
    paths = RuntimePaths.from_data_dir(gp.root_data_dir)
    with preview_lock(paths, gp.game_id):
        adapter.check_card_delivery(name, paths)
        yield


@contextmanager
def _offline_render(
    jp: Path, png: Path, game_id: str, template_hash: str | None,
) -> Iterator[tuple[dict[str, Any], Path]]:
    """以同一份快照渲染和更新指纹。期间有同步或人工修改时丢弃过期结果。"""
    jp, png = jp.absolute(), png.absolute()
    target_game = game_for_directory(png.parent)
    source_game = game_for_directory(jp.parent)
    gp = target_game or source_game
    if gp and (game_id != gp.game_id or (source_game and source_game != gp)):
        raise ValueError("卡片路径与游戏不符")
    if target_game and (jp != gp.chars_dir / f"{png.stem}.json" or png != gp.cards_dir / f"{jp.stem}.png"):
        raise ValueError("写入本地卡片须使用同一游戏和角色的正式资料")
    if source_game and not target_game:
        # 独立导出没有替换原图，不能让后续查询跳过原卡重绘。
        template_hash = None

    def guard():
        return card_guard(gp) if gp else file_lock(png.parent / ".commit.lock")

    with guard(), _preview_guard(gp, jp.stem):
        revision = (_file_revision(jp), _file_revision(png))
        data = json.loads(jp.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("meta", {}), dict):
        raise ValueError(f"角色元数据损坏：{jp.stem}")
    if has_profile_mismatch(game_id, data, file_stem=jp.stem) or not (data.get("character") or {}).get("name"):
        raise ValueError(f"本地角色资料与文件不符：{jp.stem}")
    if is_name_index(data):
        raise ValueError(f"「{jp.stem}」仅有姓名索引，无法离线重绘，请先同步该角色。")
    tmp = png.with_name(f".{uuid4().hex}.tmp.png")
    try:
        yield data, tmp
        if not tmp.stat().st_size:
            raise ValueError("重绘结果为空")
        texts = {}
        if template_hash and (data.get("meta") or {}).get("template_hash") != template_hash:
            data.setdefault("meta", {})["template_hash"] = template_hash
            texts[jp] = json.dumps(data, ensure_ascii=False, indent=2)
        with guard(), _preview_guard(gp, jp.stem):
            if revision != (_file_revision(jp), _file_revision(png)):
                raise RuntimeError("渲染期间角色数据已更新，保留新版本")
            if target_game:
                transaction = pending_card(target_game, png, tmp, texts)
            else:
                transaction = _restore_on_failure(png)
            with transaction:
                os.replace(tmp, png)
                if texts:
                    atomic_write_text(jp, texts[jp])
    finally:
        tmp.unlink(missing_ok=True)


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
    if (not isinstance(char_json, dict) or not isinstance(char_json.get("meta", {}), dict)
            or has_profile_mismatch(game_id, char_json, file_stem=Path(json_path).stem)
            or not (char_json.get("character") or {}).get("name")):
        raise ValueError("角色资料与目标不符，已取消写入")
    if is_name_index(char_json):
        raise ValueError("仅有姓名索引，已取消写入")
    leaks = [issue for issue in evaluate_card_quality(game_id, char_json)
             if issue.startswith(("english_leak:", "dirty_wiki_markup:"))]
    if leaks:
        raise ValueError(f"发现未翻译或未清洗的展示字段：{', '.join(leaks)}")
    # 只有实际采集成功才记录上游仍未收齐。离线改版不会产生或延长该标记。
    if adapter is not None:
        if adapter.needs_profile_update(char_json):
            char_json.setdefault("meta", {})["profile_checked_at"] = int(time.time())
        else:
            char_json.get("meta", {}).pop("profile_checked_at", None)
    serialized = json.dumps(char_json, ensure_ascii=False, indent=2)
    png_target = Path(png_path).absolute()
    json_path, md_path = Path(json_path).absolute(), Path(md_path).absolute()
    gp = game_for_directory(png_target.parent)
    if gp is None or gp.game_id != game_id or (runtime_paths is not None and
            gp != _resolve_game_and_root_paths(runtime_paths, game_id)[1]):
        raise ValueError("卡片路径与游戏不符")
    if (json_path != gp.chars_dir / f"{png_target.stem}.json"
            or md_path != gp.kb_docs_dir / f"{png_target.stem}.md"
            or png_target != gp.cards_dir / f"{json_path.stem}.png"):
        raise ValueError("卡片文件须同属一个游戏和角色")
    png_target.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = png_target.with_name(f".{uuid4().hex}.tmp.png")
    try:
        pw, ph = render_card_png(
            render_page,
            jinja_env,
            char_json,
            tmp_png,
            runtime_paths=gp,
            template_name=template_name,
            game_id=game_id,
            adapter=adapter,
        )
        if not tmp_png.stat().st_size:
            raise ValueError("渲染结果为空")
        with card_guard(gp), _preview_guard(gp, json_path.stem, adapter):
            _check_latest_data(json_path, char_json, game_id)
            with pending_card(gp, png_target, tmp_png, {md_path: kb_md, json_path: serialized}):
                os.replace(tmp_png, png_target)
                atomic_write_text(md_path, kb_md)
                atomic_write_text(json_path, serialized)
    finally:
        tmp_png.unlink(missing_ok=True)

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
    game_id: str | None = None,
    template_name: str | None = None,
) -> tuple[Path, tuple[int, int]]:
    """独立渲染单个角色 JSON 为卡片 PNG（自动启停 Playwright）。"""
    jp = Path(json_path)
    with guard_directory(jp.parent):
        if not jp.is_file():
            raise FileNotFoundError(f"角色数据文件不存在: {jp}")
        if game_id is None:
            meta = json.loads(jp.read_text(encoding="utf-8")).get("meta") or {}
            game_id = meta.get("game_id")
    root_paths = get_runtime_paths(data_dir)
    effective_gid = game_id or DEFAULT_GAME_ID
    game_paths = root_paths.for_game(effective_gid)
    adapter, resolved_tpl, tpl_path = _resolve_adapter_and_template(effective_gid, template_name)

    target_png = Path(png_out) if png_out else (game_paths.cards_dir / f"{jp.stem}.png")
    jinja_env = create_jinja_env()
    template_hash = get_template_hash(tpl_path)

    from playwright.sync_api import sync_playwright

    with _offline_render(jp, target_png, effective_gid, template_hash if update_template_hash else None) as (char_json, tmp_png):
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                render_page = browser.new_page(
                    viewport={"width": 900, "height": 1200},
                    device_scale_factor=2,
                    offline=True,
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
                    require_assets=target_png.is_file(),
                )
            finally:
                browser.close()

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
    from .games.base import CardDeliveryHeld

    root_paths = get_runtime_paths(data_dir)
    game_paths = root_paths.for_game(game_id)
    game_paths.cards_dir.mkdir(parents=True, exist_ok=True)

    adapter, resolved_tpl, tpl_path = _resolve_adapter_and_template(game_id, template_name)
    template_hash = get_template_hash(tpl_path)
    jinja_env = create_jinja_env()
    resolver = adapter.get_resolver(runtime_paths=root_paths) if adapter is not None else AliasResolver()

    with card_guard(game_paths):
        json_files = sorted(p for p in game_paths.chars_dir.glob("*.json") if _is_public_file(p, ".json"))
    if getattr(adapter, "tracks_previews", False):
        rows = [{"name": p.stem, "path": p} for p in json_files]
        targets = select_sync_targets(rows, resolver, char_names)
        try:
            targets, stats = adapter.filter_sync_targets(
                targets, root_paths, explicit=bool(char_names), limit=limit,
            )
        except CardDeliveryHeld as exc:
            print(f"[SKIP] {exc}")
            return {"total": 1, "updated": 0, "skipped": 0, "failed": 1}
        json_files = [row["path"] for row in targets]
    else:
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
                offline=True,
            )
            for idx, jp in enumerate(json_files, start=1):
                try:
                    png_path = game_paths.cards_dir / f"{jp.stem}.png"
                    with _offline_render(jp, png_path, game_id, template_hash) as (char_json, tmp_png):
                        pw, ph = render_card_png(
                            render_page, jinja_env, char_json, tmp_png,
                            runtime_paths=game_paths, template_name=resolved_tpl,
                            game_id=game_id, adapter=adapter,
                            require_assets=png_path.is_file(),
                        )
                    print(f"[{idx}/{len(json_files)}] [RENDER] {jp.stem} -> {png_path.name} ({pw}x{ph})")
                    stats["updated"] += 1
                except CardDeliveryHeld as exc:
                    print(f"[{idx}/{len(json_files)}] [SKIP] {exc}")
                    stats["failed" if char_names else "skipped"] += 1
                except Exception as e:
                    print(f"[{idx}/{len(json_files)}] [ERROR] {jp.stem}: {e}")
                    stats["failed"] += 1
        finally:
            browser.close()

    return stats
