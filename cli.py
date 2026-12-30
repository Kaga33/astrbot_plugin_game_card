"""多游戏角色一图流 - 独立命令行入口（无需 AstrBot 环境）。

用法示例：
  python cli.py 今汐                       # 获取或按需生成《鸣潮》「今汐」一图流卡片
  python cli.py 星见雅 --game zzz          # 获取或按需生成《绝区零》「星见雅」一图流卡片
  python cli.py 佩丽卡 --game endfield     # 获取或按需生成《明日方舟：终末地》「佩丽卡」卡片
  python cli.py 娜娜莉 --game nte          # 获取或按需生成《异环》「娜娜莉」一图流卡片
  python cli.py 雷电将军 --game genshin    # 《原神》支持游戏别名 ys 和 gi
  python cli.py 黄泉 --game hsr            # 《崩坏：星穹铁道》支持游戏别名 星铁 和 崩铁
  python cli.py 光主 --refresh             # 使用本地 JSON 重新渲染最新卡片
  python cli.py --game endfield --probe    # 阶段一：纯 HTTP 轻量探测角色目录
  python cli.py --game zzz --sync --limit 2
  python cli.py --game ww --materials 安娜 长离 突破 2-4
  python cli.py --game ww --materials 安娜 长离 突破 2-4 3-5
  python cli.py --list --game zzz          # 列出指定游戏本地已生成的角色与卡片
  python cli.py --export-help-html help.html
  python cli.py --render-help-png          # 生成 1800px 宽暗色工业风 Help 卡片
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from core import (
    DEFAULT_GAME_ID,
    AliasResolver,
    discover_adapters,
    export_help_html,
    get_adapter,
    get_runtime_paths,
    render_help_card_png,
    render_help_html_file_to_png,
)
from core.card_transaction import CardRecoveryError
from core.games.base import CardDeliveryHeld
from core.material_export import local_plan, plan_payload
from core.materials import MaterialError, parse_query


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="astrbot_plugin_game_card 多游戏角色一图流独立 CLI：单角色生成查图、目录探测与全量增量同步",
    )
    parser.add_argument(
        "name",
        nargs="?",
        help="角色名或外号（例如：今汐、长离、星见雅、鲨鱼妹）",
    )
    parser.add_argument(
        "--game",
        default=DEFAULT_GAME_ID,
        help="目标游戏 ID 或别名（默认 wuthering_waves，支持鸣潮/ww、绝区零/zzz、终末地/endfield、异环/nte、原神/ys、星铁/hsr 等）",
    )
    parser.add_argument(
        "--materials",
        nargs="+",
        metavar="条件",
        help="按本地档案合计材料，最多四人。区间可共用或每人一个。例：--game ww --materials 安娜 长离 突破 2-4 3-5",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="与 --materials 一起使用，输出所有材料和各角色分项的 JSON。",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="阶段一：仅跑纯 HTTP 轻量目录探测，查看发现的角色清单（不启动 Playwright）",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="执行指定游戏数据同步（默认增量更新）",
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
    parser.add_argument("--render-cached", help=argparse.SUPPRESS)
    parser.add_argument(
        "--force",
        action="store_true",
        help="强制重新联网抓取并重绘（配合角色名或 --sync 使用）",
    )
    parser.add_argument(
        "--fix-missing",
        action="store_true",
        help="配合 --sync：仅补抓核心攻略数据缺失或模板过期的角色",
    )
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="配合 --sync：跳过联网抓取，仅用本地 JSON 批量重渲染卡片",
    )
    parser.add_argument(
        "--char",
        nargs="+",
        help="配合 --sync：仅处理指定角色名",
    )
    parser.add_argument(
        "--exact-char",
        help="配合 --sync 使用目录中的一个完整角色名，不允许别名、前缀或多义匹配",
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
        "--proxy",
        default=None,
        help="可选 HTTP/HTTPS 代理地址（如 http://127.0.0.1:7890）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="覆盖持久化数据目录路径（默认自动解析至 data/plugin_data/astrbot_plugin_game_card，可通过 GAME_CARD_DATA_DIR 覆盖）",
    )
    parser.add_argument(
        "--export-help-html",
        default=None,
        help="导出单文件自包含 Help 帮助卡片 HTML 至指定路径（供浏览器离线预览）",
    )
    parser.add_argument(
        "--render-help-png",
        action="store_true",
        help="使用 Playwright 渲染 2x 高清 Help 帮助卡片 PNG 至 help_cache 目录",
    )
    parser.add_argument(
        "--render-help-html-file",
        default=None,
        help="将指定 Help HTML 文件通过 Playwright 渲染为 PNG（需配合 --output 使用）",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="指定输出文件路径（配合 --render-help-html-file 使用）",
    )
    return parser


def _materials(args, paths) -> int:
    try:
        adapter = get_adapter(args.game)
        query = parse_query(" ".join(args.materials), [adapter], game_id=adapter.game_id,
                            allow_display=not args.json)
        plan = local_plan(query, adapter, paths)
        if args.json:
            print(json.dumps(plan_payload(plan), ensure_ascii=False))
            return 0
        for page in range(1, plan.pages + 1):
            print(replace(plan, query=replace(plan.query, page=page)).text(interactive=False))
        return 0
    except (MaterialError, CardDeliveryHeld, CardRecoveryError, OSError, ValueError, KeyError, RecursionError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


def _print_catalog(adapter, entries, limit: int) -> None:
    print(f"[{adapter.game_id}] {adapter.display_name}: 探测到 {len(entries)} 名角色")
    previews = [item.name for item in entries if item.is_preview]
    if previews:
        print(f"  预告或待核实（{len(previews)}）：{'、'.join(previews)}")
    for item in entries[:limit]:
        print(f"  - {item.name} (id={item.entry_id}, elem={item.element}, upd={item.update_at})")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = get_runtime_paths(args.data_dir)

    if args.json and not args.materials:
        print("[ERROR] --json 仅与 --materials 一起使用。", file=sys.stderr)
        return 1

    if args.exact_char is not None:
        if (not args.sync or not args.exact_char.strip() or args.name or args.char is not None or args.offline
                or args.render_only or args.fix_missing or args.materials or args.list or args.probe
                or args.refresh or args.render_cached is not None or args.render_help_png
                or args.render_help_html_file or args.export_help_html or args.output):
            print("[ERROR] 单人同步请使用 --sync --exact-char 角色全名，可以加 --force。", file=sys.stderr)
            return 1
        args.char = [args.exact_char]

    if args.materials:
        if (args.name or args.sync or args.probe or args.list or args.render_cached is not None
                or args.export_help_html or args.render_help_png or args.render_help_html_file
                or args.force or args.refresh or args.render_only or args.fix_missing or args.output or args.char is not None):
            print("[ERROR] --materials 为独立离线查询，请勿与抓取、渲染或其他命令一起使用。", file=sys.stderr)
            return 1
        return _materials(args, paths)

    if args.export_help_html:
        out_html = export_help_html(args.export_help_html, runtime_paths=paths)
        print(f"Help HTML 已导出：{out_html.resolve()}")
        if not args.render_help_png and not args.probe and not args.sync and not args.list and not args.name:
            return 0

    if args.render_help_html_file:
        if not args.output:
            print("[ERROR] --render-help-html-file 需要配合 --output 指定输出 PNG 路径", file=sys.stderr)
            return 1
        pw, ph = render_help_html_file_to_png(args.render_help_html_file, args.output)
        print(f"Help PNG 已生成：{Path(args.output).resolve()} ({pw}x{ph})")
        return 0

    if args.render_help_png:
        out_png, from_cache = render_help_card_png(runtime_paths=paths, force=args.force)
        print(f"Help PNG 已生成（{'命中缓存' if from_cache else '新渲染'}）：{out_png.resolve()}")
        return 0

    if args.probe and str(args.game).strip().lower() == "all":
        failures = 0
        for adapter in discover_adapters():
            try:
                entries = adapter.query_catalog(runtime_paths=paths, proxy=args.proxy)
            except Exception as exc:
                failures += 1
                print(f"[ERROR] {adapter.game_id}: {exc}", file=sys.stderr)
                continue
            _print_catalog(adapter, entries, 5)
        return int(bool(failures))

    try:
        adapter = get_adapter(args.game)
    except KeyError as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 1

    game_paths = paths.for_game(adapter.game_id)

    if args.render_cached is not None:
        if not args.offline:
            parser.error("--render-cached 必须与 --offline 同时使用")
        try:
            print(adapter.render_cached_stem(game_paths, args.render_cached))
        except Exception as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        return 0

    if args.probe:
        try:
            entries = adapter.query_catalog(runtime_paths=paths, proxy=args.proxy)
        except Exception as exc:
            print(f"[ERROR] {adapter.game_id}: {exc}", file=sys.stderr)
            return 1
        _print_catalog(adapter, entries, 10)
        return 0

    try:
        if args.list:
            chars = AliasResolver.list_available_chars(game_paths.chars_dir)
            cards = AliasResolver.list_available_cards(game_paths.cards_dir)
            print(f"[{adapter.game_id}] 已同步角色数据 ({len(chars)}): {'、'.join(chars) if chars else '无'}")
            print(f"[{adapter.game_id}] 已生成卡片 PNG ({len(cards)}): {'、'.join(cards) if cards else '无'}")
            return 0

        if args.sync:
            targets = args.char or ([args.name] if args.name else None)
            if targets and adapter.tracks_previews:
                # 子进程启动前先拦截已知的单人限制。前缀与多目标由适配器按本次目录逐人复核。
                resolver = adapter.get_resolver(runtime_paths=paths)
                names = {name if args.exact_char else resolver.resolve_name(name) for name in targets}
                if len(names) == 1:
                    adapter.check_card_delivery(names.pop(), paths)
            stats = adapter.sync_all(
                chars=targets,
                limit=args.limit,
                force=args.force,
                fix_missing=args.fix_missing,
                render_only=args.render_only,
                min_delay=args.min_delay,
                max_delay=args.max_delay,
                data_dir=paths.data_dir,
                proxy=args.proxy,
                **({"exact_char": True} if args.exact_char is not None else {}),
            )
            if args.exact_char is not None and (not isinstance(stats, dict) or stats.get("total") != 1):
                print("[ERROR] 未确认唯一匹配的同步目标。", file=sys.stderr)
                return 1
            return 1 if (isinstance(stats, dict) and int(stats.get("failed") or 0) > 0) else 0
    except (CardDeliveryHeld, CardRecoveryError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if not args.name:
        parser.print_help()
        return 1

    try:
        kwargs = {
            "force_render": args.refresh,
            "force_sync": args.force,
            "allow_online_sync": not args.offline,
            "data_dir": paths.data_dir,
        }
        if args.proxy:
            kwargs["proxy"] = args.proxy
        canonical, card_path = adapter.ensure_character_card(args.name, **kwargs)
    except Exception as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 1

    print(f"游戏：{adapter.display_name} ({adapter.game_id})")
    print(f"角色：{canonical}")
    print(f"卡片路径：{card_path.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
