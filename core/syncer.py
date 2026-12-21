"""兼容入口门面：保留原有 core.syncer API 并转发至 WutheringWavesAdapter（零 AstrBot 依赖）。"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .games.wuthering_waves.adapter import WutheringWavesAdapter
from .games.wuthering_waves.parser import (
    CANONICAL_SKILLS,
    ELEMENT_KEY_MAP,
    HOME_URL,
    MATERIAL_RARITY_KEYWORDS,
    SCHEMA_VERSION,
    SKILL_ATTR_MAP,
    is_char_missing_data,
    parse_character_bundle,
)

_DEFAULT_ADAPTER = WutheringWavesAdapter()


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
    proxy: str | None = None,
) -> dict[str, Any]:
    """执行《鸣潮》全量/增量同步，或离线重渲染卡片；返回汇总统计字典。"""
    return _DEFAULT_ADAPTER.sync_all(
        chars=chars,
        limit=limit,
        force=force,
        fix_missing=fix_missing,
        render_only=render_only,
        min_delay=min_delay,
        max_delay=max_delay,
        data_dir=data_dir,
        proxy=proxy,
    )


def ensure_character_card(
    raw_name: str,
    *,
    force_render: bool = False,
    force_sync: bool = False,
    allow_online_sync: bool = True,
    data_dir: Path | str | None = None,
    proxy: str | None = None,
) -> tuple[str, Path]:
    """根据《鸣潮》角色名/外号返回对应一图流 PNG 路径；缺失时按需离线渲染或在线抓取生成。"""
    return _DEFAULT_ADAPTER.ensure_character_card(
        raw_name,
        force_render=force_render,
        force_sync=force_sync,
        allow_online_sync=allow_online_sync,
        data_dir=data_dir,
        proxy=proxy,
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
    parser.add_argument("--data-dir", default=None, help="覆盖持久化数据目录路径（默认自动解析至 data/plugin_data/astrbot_plugin_game_card）")
    parser.add_argument("--proxy", help="可选 HTTP 代理")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    stats = sync_wiki(
        chars=args.char,
        limit=args.limit,
        force=args.force,
        fix_missing=args.fix_missing,
        render_only=args.render_only,
        min_delay=args.min_delay,
        max_delay=args.max_delay,
        data_dir=args.data_dir,
        proxy=args.proxy,
    )
    if isinstance(stats, dict) and int(stats.get("failed") or 0) > 0:
        return 1
    return 0


__all__ = [
    "CANONICAL_SKILLS",
    "ELEMENT_KEY_MAP",
    "HOME_URL",
    "MATERIAL_RARITY_KEYWORDS",
    "SCHEMA_VERSION",
    "SKILL_ATTR_MAP",
    "WutheringWavesAdapter",
    "build_arg_parser",
    "ensure_character_card",
    "is_char_missing_data",
    "main",
    "parse_character_bundle",
    "sync_wiki",
]

if __name__ == "__main__":
    main()
