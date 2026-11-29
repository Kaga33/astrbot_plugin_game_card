"""鸣潮角色一图流 - 独立命令行入口（无需 AstrBot 环境）。

用法示例：
  python cli.py 今汐                 # 获取或按需生成「今汐」一图流卡片并输出路径
  python cli.py 光主 --refresh       # 使用本地 JSON 重新渲染最新卡片
  python cli.py --sync               # 增量同步全部角色数据与卡片
  python cli.py --sync --limit 3     # 仅同步前 3 个角色
  python cli.py --list               # 列出本地已生成的角色与卡片
"""

from __future__ import annotations

import argparse
import sys

from core import AliasResolver, ensure_character_card, get_runtime_paths, sync_wiki


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="鸣潮角色一图流独立 CLI：单角色生成查图或全量增量同步",
    )
    parser.add_argument(
        "name",
        nargs="?",
        help="角色名或外号（例如：今汐、长离、光主、暗主、守岸人）",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="执行库街区 WIKI 数据同步（默认增量更新）",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="列出本地已同步的 JSON 角色与已渲染的 PNG 卡片",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="强制基于本地 JSON 重新渲染该角色卡片（与位置参数配合使用）",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="纯离线模式：仅使用本地 JSON/卡片，缺失时不自动联网抓取",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="强制重新联网抓取并重绘（配合角色名或 --sync 使用）",
    )
    parser.add_argument(
        "--fix-missing",
        action="store_true",
        help="配合 --sync：仅补抓武器/声骸/配队数据缺失的角色",
    )
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="配合 --sync：跳过联网抓取，仅用本地 JSON 批量重渲染卡片",
    )
    parser.add_argument(
        "--char",
        nargs="*",
        help="配合 --sync：仅处理指定角色名",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="配合 --sync：仅处理前 N 个角色（0 表示全部）",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=1.5,
        help="同步角色间最小随机休眠秒数（默认 1.5）",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=3.0,
        help="同步角色间最大随机休眠秒数（默认 3.0）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="覆盖持久化数据目录路径（默认自动解析至 data/plugin_data/astrbot_plugin_ww_card）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = get_runtime_paths(args.data_dir)

    if args.list:
        chars = AliasResolver.list_available_chars(paths.chars_dir)
        cards = AliasResolver.list_available_cards(paths.cards_dir)
        print(f"已同步角色数据 ({len(chars)}): {'、'.join(chars) if chars else '无'}")
        print(f"已生成卡片 PNG ({len(cards)}): {'、'.join(cards) if cards else '无'}")
        return 0

    if args.sync:
        sync_wiki(
            chars=args.char or ([args.name] if args.name else None),
            limit=args.limit,
            force=args.force,
            fix_missing=args.fix_missing,
            render_only=args.render_only,
            min_delay=args.min_delay,
            max_delay=args.max_delay,
            data_dir=paths.data_dir,
        )
        return 0

    if not args.name:
        parser.print_help()
        return 1

    try:
        canonical, card_path = ensure_character_card(
            args.name,
            force_render=args.refresh,
            force_sync=args.force,
            allow_online_sync=not args.offline,
            data_dir=paths.data_dir,
        )
    except Exception as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 1

    print(f"角色：{canonical}")
    print(f"卡片路径：{card_path.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
