"""暗色工业风 Help 帮助卡片构建、SVG 图标降级、缓存哈希与纯文本兜底（零 AstrBot 依赖）。"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .aliases import AliasResolver
from .games.base import BaseGameAdapter
from .storage import staging_file
from .paths import (
    checked_game_id,
    BUNDLED_ASSETS_DIR,
    GAME_ICONS_DIR,
    PLUGIN_NAME,
    ROOT_DIR,
    TEMPLATES_DIR,
    RuntimePaths,
    get_runtime_paths,
)
from .registry import discover_adapters
from .renderer import create_jinja_env

_YAML_VERSION_RE = re.compile(r"(?m)^version:[ \t]*['\"]?([^'\"\r\n#]+)['\"]?")

_SAMPLE_CHARACTER_BY_GAME: dict[str, str] = {
    "wuthering_waves": "鸣潮 长离 一图流",
    "zzz": "绝区零 星见雅 一图流",
    "endfield": "终末地 佩丽卡 一图流",
    "nte": "异环 娜娜莉 一图流",
    "genshin": "原神 雷电将军 一图流",
    "hsr": "星铁 黄泉 一图流",
}

_FALLBACK_LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"
    width="100" height="100" fill="#10090a" stroke="#f6d783" stroke-width="1.4" stroke-linejoin="round">
  <title>递卡猫</title>
  <path d="M7 41Q4 21 11 5Q14-3 37 19Q43 8 53 7L47 15Q53 12 58 14L54 17L62 19
           Q86-3 89 5Q96 21 93 41L95 47L97 46Q96 50 93 52L96 52Q94 61 79 64
           H21Q6 61 4 52L7 52Q4 50 3 46L5 47Z"/>
  <g stroke="none">
    <g id="left">
      <path fill="#ff6954" d="M13 34Q12 22 16 12Q20 13 28 21Q19 25 13 34Z"/>
      <path fill="#ffe825" d="M19 35Q36 37 45 48C41 63 14 60 19 35Z"/>
      <path d="M30 37Q35 40 33 56Q29 51 30 37Z"/>
    </g>
    <use href="#left" transform="translate(100) scale(-1 1)"/>
    <path fill="#fff4df" d="M47 52H53L50 56Z"/>
  </g>
  <g transform="rotate(-5 50 78)">
    <rect x="15" y="60" width="70" height="36" rx="5" fill="#fff4df"/>
    <path stroke="none" d="M50 64Q52 76 65 78Q52 80 50 92Q48 80 35 78Q48 76 50 64"/>
    <path id="paw" d="M8 71C2 52 26 49 27 64Q27 69 22 68Q20 73 16 71Q11 76 8 71Z"/>
    <use href="#paw" transform="translate(100) scale(-1 1)"/>
  </g>
</svg>"""


def get_project_version(metadata_path: Path = ROOT_DIR / "metadata.yaml") -> str:
    """Help 和 HTTP API 统一读取插件元数据。缺失时不冒用历史版本。"""
    if metadata_path.is_file():
        try:
            text = metadata_path.read_text(encoding="utf-8")
            m = _YAML_VERSION_RE.search(text)
            if m and m.group(1).strip():
                return m.group(1).strip()
        except (OSError, UnicodeError):
            pass
    return "unknown"


def _encode_data_uri(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _guess_mime(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".svg":
        return "image/svg+xml"
    if suf == ".webp":
        return "image/webp"
    if suf in {".jpg", ".jpeg"}:
        return "image/jpeg"
    return "image/png"


def load_logo_data_uri(assets_dir: Path | None = None) -> str:
    """帮助卡只用透明版递卡猫，缺图时使用内置矢量图，避免回退到市场的橙色方底。"""
    base_dir = Path(assets_dir) if assets_dir is not None else BUNDLED_ASSETS_DIR
    for path in (base_dir / "logo.png", base_dir / "logo.svg"):
        try:
            if not path.is_file():
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        if raw:
            return _encode_data_uri(raw, _guess_mime(path))
    return _encode_data_uri(_FALLBACK_LOGO_SVG.encode("utf-8"), "image/svg+xml")


def _build_initial_badge_svg(game_id: str, display_name: str, theme_rgb: str) -> str:
    label = (display_name or game_id or "?").strip()
    initial = label[0].upper() if label else "?"
    safe_char = html.escape(initial, quote=True)
    rgb = theme_rgb.strip() or "243, 210, 107"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#1c2233"/><stop offset="100%" stop-color="#0f131d"/>'
        "</linearGradient></defs>"
        f'<rect x="2" y="2" width="60" height="60" rx="12" fill="url(#g)" '
        f'stroke="rgba({rgb}, 0.72)" stroke-width="2"/>'
        f'<circle cx="32" cy="32" r="22" fill="rgba({rgb}, 0.12)"/>'
        f'<text x="32" y="32" text-anchor="middle" dominant-baseline="central" '
        'font-family="Noto Sans SC, Microsoft YaHei UI, sans-serif" '
        f'font-size="27" font-weight="800" fill="rgb({rgb})">{safe_char}</text>'
        "</svg>"
    )


def load_game_icon_data_uri(
    game_id: str,
    display_name: str,
    *,
    icon_filename: str = "",
    theme_rgb: str = "243, 210, 107",
    game_icons_dir: Path | None = None,
) -> str:
    """加载游戏图标为 Base64 Data URI；缺失文件时生成匹配主题色的工业风首字 SVG 徽章。"""
    checked_game_id(game_id)
    icons_dir = Path(game_icons_dir) if game_icons_dir is not None else GAME_ICONS_DIR
    clean_name = Path(icon_filename.strip()).name if icon_filename.strip() else f"{game_id}.png"
    for cand in (icons_dir / clean_name, icons_dir / f"{game_id}.png", icons_dir / f"{game_id}.svg"):
        if cand.is_file() and cand.resolve().parent == icons_dir.resolve() and cand.stat().st_size > 0:
            try:
                return _encode_data_uri(cand.read_bytes(), _guess_mime(cand))
            except OSError:
                continue
    svg = _build_initial_badge_svg(game_id, display_name, theme_rgb)
    return _encode_data_uri(svg.encode("utf-8"), "image/svg+xml")


def _build_command_groups() -> list[dict[str, Any]]:
    return [
        {
            "title": "查图指令",
            "perm_class": "",
            "perm_label": "全员可用",
            "items": [
                {
                    "usage": "<游戏> <角色> 一图流",
                    "desc": "直接发送「鸣潮长离一图流」「原神雷电将军一图流」或「星铁黄泉一图流」。",
                },
                {
                    "usage": "/card <游戏> <角色>",
                    "desc": "精确按游戏查图（等价 /一图流）；省略游戏前缀时按全局唯一匹配直出。",
                },
                {
                    "usage": "/card <角色> 简",
                    "desc": "本地速查，末尾可换为文字、状态、配装、配队或手法。筛选示例：/card 配队 妮夏 缺早雾",
                },
                {
                    "usage": "/card help [text]",
                    "desc": "渲染暗色工业风 Help 图文卡片；追加 text 参数输出纯文本帮助。",
                },
            ],
        },
        {
            "title": "图鉴与状态",
            "perm_class": "mod",
            "perm_label": "全员可用",
            "items": [
                {
                    "usage": "/card 图鉴 鸣潮 热熔",
                    "desc": "可叠加属性、星级、武器、命途、职业、已登记或未登记。加「在线」查公开目录，加「文字」看名单。",
                },
                {
                    "usage": "/card 选 1 · /card 下一页",
                    "desc": "图鉴 2 分钟内可选角或翻页，重名列表 30 秒内可选。",
                },
                {
                    "usage": "/card games · /card subs",
                    "desc": "查看游戏、别名、缓存卡片数，以及当前会话的订阅与巡检进度。",
                },
                {
                    "usage": "/一图流 <子指令>",
                    "desc": "与 /card 使用相同的指令和权限，例如「/一图流 图鉴 异环」。",
                },
            ],
        },
        {
            "title": "养成材料",
            "perm_class": "",
            "perm_label": "本地查询",
            "items": [
                {
                    "usage": "/card 材料 鸣潮 安娜 长离 突破 2-4 3-5",
                    "desc": "安娜从二阶到四阶，长离从三阶到五阶。只写一个区间时全员共用，最多合并四人。",
                },
                {
                    "usage": "/card 材料 异环 妮夏 变轨技能 6-9",
                    "desc": "也可查「原神 雷电将军 元素爆发 6-9」或「星铁 黄泉 行迹」。只写角色时合计档案中的全部材料。",
                },
                {
                    "usage": "/card 材料 终末地 小刻 战技 专精 1-3",
                    "desc": "终末地的精英化、技能和专精分开算。绝区零可查晋升、核心技与主动技能估算。",
                },
                {
                    "usage": "/card 选 1 材料",
                    "desc": "从图鉴选人。末尾加「图片」看清单图。逐级明细不足时可查已有整组用量。",
                },
                {
                    "usage": "/card 明细 1 · /card 明细 贝币",
                    "desc": "按当前页编号或材料全名，查看每个角色各项用途需要多少。合计后对照一次库存。",
                },
                {
                    "usage": "/card 缺口 图片 · /card 清单",
                    "desc": "只列还缺或待核的材料，或切回完整清单。翻页后按新页编号登记。",
                },
                {
                    "usage": "/card 进度 · /card 进度 主队 副队 图片",
                    "desc": "按明确区间推算整队每轮各升一步能到哪、下一轮还缺什么。可指定 1 至 4 个计划，登记后发 /card 刷新。",
                },
            ],
        },
        {
            "title": "库存与养成计划",
            "perm_class": "mod",
            "perm_label": "按会话隔离",
            "items": [
                {
                    "usage": "/card 库存 1=10 2=5",
                    "desc": "查材料后 2 分钟内按本页编号填写持有量。填 0 移除。查询不会消耗库存。",
                },
                {
                    "usage": "/card 库存 1+=5 2-=3 · /card 撤销库存",
                    "desc": "可同时增减，不够扣则整批不改。2 分钟内可撤销最近一次登记或备齐，清空不可撤销。",
                },
                {
                    "usage": "/card 备齐 1 3 · /card 备齐 本页",
                    "desc": "确认已持有后，按需求量登记选中材料，保留更高库存。含估算或待核项时整批不改。",
                },
                {
                    "usage": "/card 库存 鸣潮 · /card 清空库存 鸣潮",
                    "desc": "查看或清空本会话的个人库存。清空所有游戏的库存需明确写「全部」。",
                },
                {
                    "usage": "/card 保存计划 主队 · /card 我的计划",
                    "desc": "查材料后保存目标，重启后仍可用。同名更新需加「覆盖」。每人每个会话最多十个计划。",
                },
                {
                    "usage": "/card 计划 主队 缺口",
                    "desc": "按最新库存重算。改进度用 /card 试算 主队 突破 3-5。移除用 /card 删除计划 主队。",
                },
                {
                    "usage": "/card 合算 主队 副队 缺口",
                    "desc": "同款游戏可选 2 至 4 个计划，共用角色的同一阶段只算一次。合计后再对照库存。",
                },
            ],
        },
        {
            "title": "我的角色与配队",
            "perm_class": "mod",
            "perm_label": "按会话隔离",
            "items": [
                {
                    "usage": "/card 添加 异环 妮夏 早雾",
                    "desc": "也可在图鉴页发送 /card 登记 1 3。仅记录本人主动登记的角色。",
                },
                {
                    "usage": "/card 我的角色 · /card 删除 异环 早雾",
                    "desc": "按游戏清空用 /card 清空角色 异环。群内指令和回复对群成员可见。",
                },
                {
                    "usage": "/card 我的配队 异环 妮夏 图片",
                    "desc": "按本地攻略查缺员。可省略角色名，去掉「图片」看文字，加「第2页」翻页。",
                },
                {
                    "usage": "/card 双队 异环",
                    "desc": "找两套成员齐全、互不重复的队伍。只查角色，不评估装备与练度。",
                },
                {
                    "usage": "/card 队伍材料 1 突破 2-4",
                    "desc": "查看配队后 2 分钟内按本页队号查全队。加「已登记」只算自己登记的队员。",
                },
            ],
        },
        {
            "title": "订阅与同步",
            "perm_class": "admin",
            "perm_label": "按权限",
            "items": [
                {
                    "usage": "/card sub [游戏列表 / all]",
                    "desc": "群管/Bot管/私聊可订阅攻略推送，支持多款游戏连写，例如 鸣潮绝区零。",
                },
                {
                    "usage": "/card unsub [游戏 / all]",
                    "desc": "群管/Bot管/私聊可退订指定游戏或清空当前会话订阅。",
                },
                {
                    "usage": "/card sync [游戏] [fix|force]",
                    "desc": "仅 Bot 管理员。默认增量同步，fix 修复资料缺项，force 强制重抓。",
                },
                {
                    "usage": "/card sync 鸣潮 单人 长离",
                    "desc": "仅 Bot 管理员。用角色全名精确更新本地档案和卡片，能否补齐明细取决于来源。",
                },
                {
                    "usage": "/更新鸣潮一图流 [force]",
                    "desc": "仅 Bot 管理员。兼容旧指令，等价于 /card sync wuthering_waves [force]。",
                },
            ],
        },
    ]


def build_help_context(
    *,
    runtime_paths: RuntimePaths | None = None,
    adapters: Sequence[BaseGameAdapter] | None = None,
    enabled_games: Sequence[str] | None = None,
    session_subscriptions: Sequence[str] = (),
    enable_auto_sync: bool = True,
    sync_interval_minutes: int = 240,
    enable_push: bool = True,
    metadata_path: Path = ROOT_DIR / "metadata.yaml",
    assets_dir: Path | None = None,
    game_icons_dir: Path | None = None,
) -> dict[str, Any]:
    """构建 Help 帮助卡片与纯文本兜底共享的完整渲染上下文。"""
    paths = runtime_paths or get_runtime_paths()
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    enabled_set = set(enabled_games) if enabled_games is not None else {a.game_id for a in adapter_list}
    subs_set = {str(s) for s in session_subscriptions if s}

    logo_uri = load_logo_data_uri(assets_dir)
    version = get_project_version(metadata_path)

    games_ctx: list[dict[str, Any]] = []
    for adapter in adapter_list:
        gid = adapter.game_id
        gp = paths.for_game(gid)
        cards_count = len(AliasResolver.list_available_cards(gp.cards_dir))
        theme_rgb = getattr(adapter, "default_theme_rgb", "243, 210, 107")
        icon_uri = load_game_icon_data_uri(
            gid,
            adapter.display_name,
            icon_filename=getattr(adapter, "icon_filename", ""),
            theme_rgb=theme_rgb,
            game_icons_dir=game_icons_dir,
        )
        aliases = [str(a) for a in getattr(adapter, "aliases", ()) if a]
        if gid not in aliases:
            aliases.append(gid)
        sample = _SAMPLE_CHARACTER_BY_GAME.get(gid, f"{adapter.display_name} 角色名 一图流")
        games_ctx.append(
            {
                "game_id": gid,
                "display_name": adapter.display_name,
                "aliases": aliases,
                "cards_count": cards_count,
                "enabled": gid in enabled_set,
                "subscribed": gid in subs_set,
                "theme_rgb": theme_rgb,
                "icon_uri": icon_uri,
                "sample_query": sample,
            }
        )

    return {
        "plugin_name": PLUGIN_NAME,
        "version": version,
        "upgrade_hint": "升级后照常查卡，无需全量同步。仅样式变化时离线重绘。开启按需同步后，旧资料缺项时会尝试联网补齐该角色。",
        "logo_uri": logo_uri,
        "enable_auto_sync": bool(enable_auto_sync),
        "sync_interval_minutes": int(sync_interval_minutes),
        "enable_push": bool(enable_push),
        "session_subs_count": len(subs_set),
        "games": games_ctx,
        "command_groups": _build_command_groups(),
    }


def _get_help_template_hash(templates_dir: Path = TEMPLATES_DIR) -> str:
    hasher = hashlib.sha256()
    for name in ("base.html", "help.html"):
        p = Path(templates_dir) / name
        if p.is_file():
            hasher.update(p.read_bytes().replace(b"\r\n", b"\n"))
    return hasher.hexdigest()[:16]


def compute_help_cache_key(
    context: dict[str, Any],
    *,
    templates_dir: Path = TEMPLATES_DIR,
) -> str:
    """基于版本号、游戏缓存数、图标摘要、订阅状态、配置与模板哈希计算 Help 卡片缓存键。"""
    payload = {"context": context, "tpl_hash": _get_help_template_hash(templates_dir)}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def build_help_html(
    *,
    runtime_paths: RuntimePaths | None = None,
    adapters: Sequence[BaseGameAdapter] | None = None,
    enabled_games: Sequence[str] | None = None,
    session_subscriptions: Sequence[str] = (),
    enable_auto_sync: bool = True,
    sync_interval_minutes: int = 240,
    enable_push: bool = True,
    templates_dir: Path = TEMPLATES_DIR,
) -> tuple[str, str]:
    """渲染自包含 Help 卡片 HTML 与对应状态缓存键。"""
    ctx = build_help_context(
        runtime_paths=runtime_paths,
        adapters=adapters,
        enabled_games=enabled_games,
        session_subscriptions=session_subscriptions,
        enable_auto_sync=enable_auto_sync,
        sync_interval_minutes=sync_interval_minutes,
        enable_push=enable_push,
    )
    cache_key = compute_help_cache_key(ctx, templates_dir=templates_dir)
    env = create_jinja_env(templates_dir)
    html_str = env.get_template("help.html").render(**ctx)
    return html_str, cache_key


def build_help_text(
    *,
    runtime_paths: RuntimePaths | None = None,
    adapters: Sequence[BaseGameAdapter] | None = None,
    enabled_games: Sequence[str] | None = None,
    session_subscriptions: Sequence[str] = (),
    enable_auto_sync: bool = True,
    sync_interval_minutes: int = 240,
    enable_push: bool = True,
) -> str:
    """构建纯文本版 Help 帮助消息（用于 /card help text 及渲染失败兜底）。"""
    ctx = build_help_context(
        runtime_paths=runtime_paths,
        adapters=adapters,
        enabled_games=enabled_games,
        session_subscriptions=session_subscriptions,
        enable_auto_sync=enable_auto_sync,
        sync_interval_minutes=sync_interval_minutes,
        enable_push=enable_push,
    )
    lines = [
        f"【多游戏角色高清一图流 ({ctx['plugin_name']} {ctx['version']})】",
        f"自动巡检：{'开启（每 ' + str(ctx['sync_interval_minutes']) + ' 分钟）' if ctx['enable_auto_sync'] else '关闭'}｜"
        f"就绪推送：{'开启' if ctx['enable_push'] else '关闭'}",
        ctx["upgrade_hint"],
        "",
        "支持游戏：",
    ]
    for g in ctx["games"]:
        if not g["enabled"]:
            st = "未启用"
        elif g["subscribed"]:
            st = "已订阅推送"
        else:
            st = "未订阅"
        lines.append(
            f"- {g['display_name']} ({g['game_id']}) [{st}]｜卡片 {g['cards_count']} 张｜别名：{' / '.join(g['aliases'][:4])}"
        )

    lines.extend(["", "常用指令（/card 与 /一图流 互通）："])
    for grp in ctx["command_groups"]:
        lines.append(f"[{grp['title']} · {grp['perm_label']}]")
        for cmd in grp["items"]:
            lines.append(f"  {cmd['usage']} — {cmd['desc']}")

    return "\n".join(lines)


def _prune_help_cache(cache_dir: Path, keep_latest: int = 20) -> None:
    if not cache_dir.is_dir():
        return
    try:
        files = sorted(
            (p for p in cache_dir.glob("help_*.png") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[keep_latest:]:
            stale.unlink(missing_ok=True)
    except OSError:
        # 其他渲染进程可能已清理旧缓存。
        pass


def _png_size(path: Path) -> tuple[int, int]:
    from PIL import Image

    with Image.open(path) as im:
        if im.format != "PNG":
            raise ValueError("帮助缓存不是 PNG")
        size = im.size
        im.verify()
    return size


def render_help_html_file_to_png(
    html_path: Path | str,
    output_png: Path | str,
) -> tuple[int, int]:
    """使用 Playwright Chromium 将已生成的 Help HTML 文件渲染为 2x 高清 PNG 并动态扩展视口防截断。"""
    src_html = Path(html_path).resolve()
    if not src_html.is_file():
        raise FileNotFoundError(f"Help HTML 文件不存在: {src_html}")
    # 插件导出的帮助卡是自包含 HTML，外部渲染进程也无需访问本地页面。
    source = src_html.read_text(encoding="utf-8")
    if re.search(r"""(?:src\s*=\s*["']|url\(\s*["']?)(?!data:)""", source, re.I):
        return render_panel(src_html, Path(output_png))
    return render_panel(source, Path(output_png))


def render_panel(source: Path | str, target_png: Path | None = None) -> tuple[int, int] | bytes:
    """文件型帮助页保留相对路径，内联页面离线渲染。省略目标路径时直接返回 PNG 字节。"""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(
                viewport={"width": 900, "height": 1200},
                device_scale_factor=2,
                offline=True,
            )
            if isinstance(source, Path):
                page.goto(source.as_uri(), wait_until="networkidle")
            else:
                page.set_content(source, wait_until="load")
            page.evaluate("() => document.fonts.ready")
            page.evaluate(
                """() => Promise.all(
                    Array.from(document.images).map(img => {
                        if (img.complete) {
                            return typeof img.decode === 'function' ? img.decode().catch(() => {}) : Promise.resolve();
                        }
                        return new Promise(resolve => {
                            img.addEventListener('load', () => resolve(), { once: true });
                            img.addEventListener('error', () => resolve(), { once: true });
                        });
                    })
                )"""
            )
            measured_height = page.evaluate(
                """() => {
                    const root = document.getElementById('card-root');
                    const rectH = root ? root.getBoundingClientRect().height : 0;
                    const scrollH = root ? root.scrollHeight : 0;
                    const docH = document.documentElement ? document.documentElement.scrollHeight : 0;
                    return Math.ceil(Math.max(rectH, scrollH, docH, 1200));
                }"""
            )
            page.set_viewport_size({"width": 900, "height": max(1200, int(measured_height) + 40)})
            page.wait_for_timeout(120)
            if target_png is None:
                # 含角色库或库存的信息只在内存中生成和传递，不写入公共图片缓存。
                return page.locator("#card-root").screenshot(type="png")
            target_png.parent.mkdir(parents=True, exist_ok=True)
            with staging_file(target_png) as tmp_png:
                page.locator("#card-root").screenshot(path=str(tmp_png))
                size = _png_size(tmp_png)
        finally:
            browser.close()

    return size


def render_help_card_png(
    *,
    runtime_paths: RuntimePaths | None = None,
    adapters: Sequence[BaseGameAdapter] | None = None,
    enabled_games: Sequence[str] | None = None,
    session_subscriptions: Sequence[str] = (),
    enable_auto_sync: bool = True,
    sync_interval_minutes: int = 240,
    enable_push: bool = True,
    force: bool = False,
    output_png: Path | str | None = None,
) -> tuple[Path, bool]:
    """使用 Playwright Chromium 渲染 2x 高清 Help 帮助卡片 PNG，返回 (文件路径, 是否命中缓存)。"""
    paths = runtime_paths or get_runtime_paths()
    paths.help_cache_dir.mkdir(parents=True, exist_ok=True)

    html_str, cache_key = build_help_html(
        runtime_paths=paths,
        adapters=adapters,
        enabled_games=enabled_games,
        session_subscriptions=session_subscriptions,
        enable_auto_sync=enable_auto_sync,
        sync_interval_minutes=sync_interval_minutes,
        enable_push=enable_push,
    )

    target_png = Path(output_png) if output_png is not None else (paths.help_cache_dir / f"help_{cache_key}.png")
    if not force and target_png.is_file() and target_png.stat().st_size > 0:
        try:
            _png_size(target_png)
        except (ValueError, OSError, SyntaxError):
            pass
        else:
            return target_png, True

    render_panel(html_str, target_png)
    _prune_help_cache(paths.help_cache_dir)
    return target_png, False


def export_help_html(
    output_path: Path | str,
    *,
    runtime_paths: RuntimePaths | None = None,
    adapters: Sequence[BaseGameAdapter] | None = None,
    enabled_games: Sequence[str] | None = None,
    session_subscriptions: Sequence[str] = (),
    enable_auto_sync: bool = True,
    sync_interval_minutes: int = 240,
    enable_push: bool = True,
) -> Path:
    """导出单文件自包含 Help HTML 供浏览器离线检查。"""
    html_str, _ = build_help_html(
        runtime_paths=runtime_paths,
        adapters=adapters,
        enabled_games=enabled_games,
        session_subscriptions=session_subscriptions,
        enable_auto_sync=enable_auto_sync,
        sync_interval_minutes=sync_interval_minutes,
        enable_push=enable_push,
    )
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_str, encoding="utf-8")
    return out
