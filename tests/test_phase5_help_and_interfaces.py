"""Phase 5 Help 帮助卡片、多游戏查图、/一图流别名与 CLI/API 扩展离线单元测试。"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from api_server import dispatch_api_request
from cli import main as cli_main
from core.renderer import get_template_hash
from core import (
    CatalogEntry,
    RuntimePaths,
    build_help_context,
    build_help_html,
    build_help_text,
    compute_help_cache_key,
    export_help_html,
    get_project_version,
    load_game_icon_data_uri,
    load_logo_data_uri,
)
from core.paths import LOGO_PATH, ROOT_DIR, ROOT_LOGO_PATH
from tests.test_phase4_scheduler import (
    _FakeEvent,
    _ImmediateLock,
    _collect_async_gen,
    _install_astrbot_stubs,
    _restore_modules,
)
from tests.test_phase7_reliability import _load_main_module


class _FakeContext:
    def __init__(self) -> None:
        self.sent = []

    async def send_message(self, umo, chain):
        self.sent.append((umo, chain))


class TestPhase5HelpAndInterfaces(unittest.TestCase):
    def test_market_and_help_logos_are_distinct(self) -> None:
        from PIL import Image

        with Image.open(ROOT_LOGO_PATH) as market:
            self.assertEqual((market.format, market.size, market.mode), ("PNG", (512, 512), "RGB"))
            market.load()
        with Image.open(LOGO_PATH) as help_logo:
            self.assertEqual((help_logo.format, help_logo.size, help_logo.mode), ("PNG", (256, 256), "RGBA"))
            self.assertEqual(help_logo.getextrema()[3], (0, 255))
            for x in (0, help_logo.width - 1):
                for y in (0, help_logo.height - 1):
                    self.assertEqual(help_logo.getpixel((x, y))[3], 0)
        self.assertEqual(base64.b64decode(load_logo_data_uri().split(",", 1)[1]), LOGO_PATH.read_bytes())

    def test_help_logo_falls_back_to_cat_without_market_tile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets"
            assets.mkdir()
            paths = RuntimePaths.from_data_dir(tmp)
            ctx = build_help_context(runtime_paths=paths, adapters=[])
            with mock.patch("core.help_card.BUNDLED_ASSETS_DIR", assets):
                fallback = build_help_context(runtime_paths=paths, adapters=[])
            self.assertNotEqual(compute_help_cache_key(ctx), compute_help_cache_key(fallback))
            prefix, payload = fallback["logo_uri"].split(",", 1)
            self.assertEqual(prefix, "data:image/svg+xml;base64")
            svg = ElementTree.fromstring(base64.b64decode(payload))
            self.assertEqual(svg.findtext("{http://www.w3.org/2000/svg}title"), "递卡猫")

            (assets / "logo.png").touch()
            self.assertEqual(load_logo_data_uri(assets), fallback["logo_uri"])
            custom = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="10"/></svg>'
            (assets / "logo.svg").write_bytes(custom)
            self.assertEqual(base64.b64decode(load_logo_data_uri(assets).split(",", 1)[1]), custom)

    def test_help_assets_html_cache_hash_and_text_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            paths.for_game("zzz").ensure_dirs()
            paths.for_game("endfield").ensure_dirs()

            # 写入样例本地卡片以验证统计
            (paths.for_game("zzz").cards_dir / "星见雅.png").write_bytes(b"PNG")
            (paths.for_game("endfield").cards_dir / "佩丽卡.png").write_bytes(b"PNG")

            ver = get_project_version()
            self.assertTrue(ver.startswith("v"))

            logo_uri = load_logo_data_uri()
            self.assertTrue(logo_uri.startswith("data:image/png;base64,"))

            # 缺图自动生成首字 SVG 徽章；存在自定义 PNG 时优先内联 PNG
            svg_icon = load_game_icon_data_uri(
                "custom_game",
                "测试游戏",
                theme_rgb="56, 189, 248",
                game_icons_dir=Path(tmp) / "icons_missing",
            )
            self.assertTrue(svg_icon.startswith("data:image/svg+xml;base64,"))

            icons_dir = Path(tmp) / "icons_custom"
            icons_dir.mkdir()
            (icons_dir / "zzz.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            png_icon = load_game_icon_data_uri("zzz", "绝区零", icon_filename="zzz.png", game_icons_dir=icons_dir)
            self.assertTrue(png_icon.startswith("data:image/png;base64,"))

            # 验证内置游戏官方图标文件均存在且返回 PNG Data URI
            for gid, gname in (
                ("wuthering_waves", "鸣潮"),
                ("zzz", "绝区零"),
                ("endfield", "明日方舟：终末地"),
                ("nte", "异环"),
                ("genshin", "原神"),
                ("hsr", "崩坏：星穹铁道"),
            ):
                icon_file = ROOT_DIR / "assets" / "game_icons" / f"{gid}.png"
                self.assertTrue(icon_file.is_file() and icon_file.stat().st_size > 0, f"缺少游戏图标: {icon_file}")
                builtin_uri = load_game_icon_data_uri(gid, gname, icon_filename=f"{gid}.png")
                self.assertTrue(builtin_uri.startswith("data:image/png;base64,"))

            ctx1 = build_help_context(runtime_paths=paths, session_subscriptions=["zzz"])
            ctx2 = build_help_context(runtime_paths=paths, session_subscriptions=["zzz", "endfield"])
            self.assertEqual(ctx1["version"], ver)
            self.assertNotEqual(compute_help_cache_key(ctx1), compute_help_cache_key(ctx2))

            # 图标内容变更时应使缓存键失效
            ctx1_changed_icon = build_help_context(runtime_paths=paths, session_subscriptions=["zzz"])
            ctx1_changed_icon["games"][0]["icon_uri"] = "data:image/png;base64,AAAA"
            self.assertNotEqual(compute_help_cache_key(ctx1), compute_help_cache_key(ctx1_changed_icon))

            html_str, cache_key = build_help_html(
                runtime_paths=paths,
                session_subscriptions=["zzz"],
            )
            self.assertEqual(len(cache_key), 16)
            self.assertIn(ver, html_str)
            self.assertIn("鸣潮", html_str)
            self.assertIn("绝区零", html_str)
            self.assertIn("明日方舟：终末地", html_str)
            self.assertIn("异环", html_str)
            self.assertIn("原神", html_str)
            self.assertIn("崩坏：星穹铁道", html_str)
            self.assertIn("已订阅推送", html_str)
            self.assertIn("data:image/png;base64,", html_str)
            self.assertIn("/CARD &amp; /一图流", html_str)
            self.assertIn("Kaga33/astrbot_plugin_game_card", html_str)
            self.assertNotIn("astrbot_plugin_ww_card", html_str)

            txt = build_help_text(runtime_paths=paths, session_subscriptions=["zzz"])
            self.assertIn("绝区零 (zzz) [已订阅推送]", txt)
            self.assertIn("卡片 1 张", txt)
            self.assertIn("/card help [text]", txt)
            for help_output in (txt, html_str):
                self.assertIn("无需全量同步", help_output)
                self.assertIn("尝试联网补齐该角色", help_output)
                self.assertIn("fix 修复资料缺项", help_output)
                for command in ("/card 队伍材料 1", "突破 2-4 3-5", "/card 明细 贝币",
                                "/card 保存计划 主队", "/card 计划 主队 缺口", "/card 试算 主队",
                                "/card 合算 主队 副队 缺口", "/card 备齐 1 3", "/card 备齐 本页",
                                "/card 进度 主队 副队 图片", "/card 库存 1+=5 2-=3", "/card 撤销库存"):
                    self.assertIn(command, help_output)
            self.assertNotEqual(compute_help_cache_key(ctx1), compute_help_cache_key({**ctx1, "upgrade_hint": "更新"}))

            out_html = export_help_html(Path(tmp) / "out" / "help.html", runtime_paths=paths)
            self.assertTrue(out_html.is_file())
            self.assertIn("多游戏角色高清一图流", out_html.read_text(encoding="utf-8"))

    def test_cli_export_help_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            html_out = Path(tmp) / "help_preview.html"
            rc = cli_main(["--data-dir", tmp, "--export-help-html", str(html_out)])
            self.assertEqual(rc, 0)
            self.assertTrue(html_out.is_file())
            self.assertIn("SUPPORTED GAMES", html_out.read_text(encoding="utf-8"))

    def test_api_server_multi_game_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            paths.for_game("zzz").ensure_dirs()
            paths.for_game("endfield").ensure_dirs()

            (paths.for_game("wuthering_waves").chars_dir / "长离.json").write_text("{}", encoding="utf-8")
            (paths.for_game("wuthering_waves").cards_dir / "长离.png").write_bytes(b"WW-PNG")
            (paths.for_game("zzz").chars_dir / "星见雅.json").write_text("{}", encoding="utf-8")
            (paths.for_game("zzz").cards_dir / "星见雅.png").write_bytes(b"ZZZ-PNG")
            (paths.for_game("endfield").chars_dir / "佩丽卡.json").write_text("{}", encoding="utf-8")
            (paths.for_game("endfield").cards_dir / "佩丽卡.png").write_bytes(b"EF-PNG")

            # GET /games
            st, _, body, _ = dispatch_api_request("/games", runtime_paths=paths)
            self.assertEqual(st, HTTPStatus.OK)
            games_data = json.loads(body.decode("utf-8"))["games"]
            self.assertEqual([g["game_id"] for g in games_data], ["wuthering_waves", "zzz", "endfield", "nte", "genshin", "hsr"])
            self.assertEqual(games_data[1]["cards_count"], 1)

            # GET /health
            st, _, body, _ = dispatch_api_request("/health", runtime_paths=paths)
            self.assertEqual(st, HTTPStatus.OK)
            health = json.loads(body.decode("utf-8"))
            self.assertEqual(health["service"], "astrbot_plugin_game_card")
            self.assertEqual(health["version"], get_project_version())
            self.assertEqual(health["cards_count"], 1)
            self.assertEqual(health["games"]["endfield"]["cards_count"], 1)

            # GET /characters?game=zzz
            st, _, body, _ = dispatch_api_request("/characters?game=zzz", runtime_paths=paths)
            self.assertEqual(st, HTTPStatus.OK)
            chars_payload = json.loads(body.decode("utf-8"))
            self.assertEqual(chars_payload["game_id"], "zzz")
            self.assertEqual(chars_payload["cards"], ["星见雅"])

            # GET /card?game=zzz&name=雅 (支持外号与 game 参数)
            st, ctype, body, hdrs = dispatch_api_request("/card?game=zzz&name=雅", runtime_paths=paths)
            self.assertEqual(st, HTTPStatus.OK)
            self.assertEqual(ctype, "image/png")
            self.assertEqual(body, b"ZZZ-PNG")
            self.assertEqual(hdrs["X-Game-Id"], "zzz")

            # GET /card?name=长离 (省略 game 时默认 wuthering_waves 兼容旧调用)
            st, _, body, hdrs = dispatch_api_request("/card?name=长离", runtime_paths=paths)
            self.assertEqual(st, HTTPStatus.OK)
            self.assertEqual(body, b"WW-PNG")
            self.assertEqual(hdrs["X-Game-Id"], "wuthering_waves")

            # 非法 game / 缺 name / 不存在角色
            st_bad_game, _, _, _ = dispatch_api_request("/card?game=unknown&name=x", runtime_paths=paths)
            self.assertEqual(st_bad_game, HTTPStatus.BAD_REQUEST)
            st_no_name, _, _, _ = dispatch_api_request("/card?game=zzz", runtime_paths=paths)
            self.assertEqual(st_no_name, HTTPStatus.BAD_REQUEST)
            st_not_found, _, _, _ = dispatch_api_request("/card?game=endfield&name=不存在", runtime_paths=paths)
            self.assertEqual(st_not_found, HTTPStatus.NOT_FOUND)

    def test_main_multi_game_queries_yituliu_alias_and_help_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            paths = RuntimePaths.from_data_dir(data_dir)
            paths.ensure_dirs()
            paths.for_game("zzz").ensure_dirs()
            paths.for_game("endfield").ensure_dirs()

            (paths.for_game("wuthering_waves").cards_dir / "长离.png").write_bytes(b"WW-PNG")
            (paths.for_game("zzz").cards_dir / "星见雅.png").write_bytes(b"ZZZ-PNG")
            (paths.for_game("endfield").cards_dir / "莱万汀.png").write_bytes(b"EF-PNG")
            # 模拟多游戏重名卡片验证冲突提示
            (paths.for_game("wuthering_waves").cards_dir / "测试重名.png").write_bytes(b"A")
            (paths.for_game("zzz").cards_dir / "测试重名.png").write_bytes(b"B")

            saved_mods = _install_astrbot_stubs(data_dir)
            try:
                spec = importlib.util.spec_from_file_location("game_card_main_p5", ROOT_DIR / "main.py")
                assert spec and spec.loader
                main_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(main_mod)

                plugin = main_mod.GameCardPlugin(
                    _FakeContext(),
                    config={"enable_auto_sync": False},
                )

                # 1. 多游戏自然语言正则查图
                for query_msg, expected_name in (
                    ("鸣潮长离一图流", "长离.png"),
                    ("绝区零雅一图流", "星见雅.png"),
                    ("zzz 星见雅 的一图流", "星见雅.png"),
                    ("终末地42姐一图流", "莱万汀.png"),
                ):
                    ev = _FakeEvent(umo="group:1", message_str=query_msg)
                    res = _collect_async_gen(plugin.on_game_card_query(ev))
                    self.assertEqual(res[0][0], "image")
                    self.assertTrue(res[0][1].endswith(expected_name))

                # 噪音词防误触
                ev_noise = _FakeEvent(umo="group:1", message_str="绝区零怎么一图流")
                self.assertEqual(_collect_async_gen(plugin.on_game_card_query(ev_noise)), [])

                # 2. /card <游戏> <角色> 与省略游戏全局唯一匹配 / 重名提示
                ev_direct = _FakeEvent(umo="group:1", message_str="/card zzz 雅")
                res_direct = _collect_async_gen(plugin.on_card_direct_query(ev_direct))
                self.assertEqual(res_direct[0][0], "image")
                self.assertTrue(res_direct[0][1].endswith("星见雅.png"))

                ev_unique = _FakeEvent(umo="group:1", message_str="/card 42姐")
                res_unique = _collect_async_gen(plugin.on_card_direct_query(ev_unique))
                self.assertEqual(res_unique[0][0], "image")
                self.assertTrue(res_unique[0][1].endswith("莱万汀.png"))

                ev_conflict = _FakeEvent(umo="group:1", message_str="/card 测试重名")
                res_conflict = _collect_async_gen(plugin.on_card_direct_query(ev_conflict))
                self.assertEqual(res_conflict[0][0], "plain")
                self.assertIn("多个游戏中均有匹配", res_conflict[0][1])

                # 3. /一图流 中文别名入口
                ev_ytl_sub = _FakeEvent(umo="group:1", message_str="/一图流 sub zzz", sender_role="admin")
                res_ytl_sub = _collect_async_gen(plugin.cmd_yituliu_alias(ev_ytl_sub))
                self.assertIn("绝区零", res_ytl_sub[0][1])

                ev_ytl_query = _FakeEvent(umo="group:1", message_str="/一图流 终末地 42姐")
                res_ytl_query = _collect_async_gen(plugin.cmd_yituliu_alias(ev_ytl_query))
                self.assertEqual(res_ytl_query[0][0], "image")

                ev_ytl_txt = _FakeEvent(umo="group:1", message_str="/一图流 help text")
                res_ytl_txt = _collect_async_gen(plugin.cmd_yituliu_alias(ev_ytl_txt))
                self.assertEqual(res_ytl_txt[0][0], "plain")
                self.assertIn("多游戏角色高清一图流", res_ytl_txt[0][1])

                # 3.1 兼容前置插件注入身份标签前缀（如 astrbot_plugin_face_convert）
                ev_prefixed_sub = _FakeEvent(
                    umo="group:prefixed",
                    message_str="[主人(1061779868)] 一图流 sub 鸣潮",
                    sender_role="admin",
                )
                res_prefixed_sub = _collect_async_gen(plugin.cmd_yituliu_alias(ev_prefixed_sub))
                self.assertIn("鸣潮", res_prefixed_sub[0][1])
                self.assertNotIn("未找到角色", res_prefixed_sub[0][1])
                self.assertEqual(plugin.sub_store.get_session_games("group:prefixed"), ["wuthering_waves"])

                ev_prefixed_unsub = _FakeEvent(
                    umo="group:prefixed",
                    message_str="[主人(1061779868)] /一图流 unsub 鸣潮",
                    sender_role="admin",
                )
                res_prefixed_unsub = _collect_async_gen(plugin.cmd_yituliu_alias(ev_prefixed_unsub))
                self.assertIn("已退订", res_prefixed_unsub[0][1])
                self.assertEqual(plugin.sub_store.get_session_games("group:prefixed"), [])

                ev_prefixed_query = _FakeEvent(
                    umo="group:prefixed",
                    message_str="[主人(1061779868)] 一图流 终末地 42姐",
                )
                res_prefixed_query = _collect_async_gen(plugin.cmd_yituliu_alias(ev_prefixed_query))
                self.assertEqual(res_prefixed_query[0][0], "image")
                self.assertTrue(res_prefixed_query[0][1].endswith("莱万汀.png"))

                ev_prefixed_help = _FakeEvent(
                    umo="group:prefixed",
                    message_str="[主人(1061779868)] 一图流 help text",
                )
                res_prefixed_help = _collect_async_gen(plugin.cmd_yituliu_alias(ev_prefixed_help))
                self.assertEqual(res_prefixed_help[0][0], "plain")
                self.assertIn("多游戏角色高清一图流", res_prefixed_help[0][1])

                for direct_msg in (
                    "[主人(1061779868)] card zzz 雅",
                    "[主人(1061779868)] /card zzz 雅",
                ):
                    ev_prefixed_direct = _FakeEvent(umo="group:prefixed", message_str=direct_msg)
                    res_prefixed_direct = _collect_async_gen(plugin.on_card_direct_query(ev_prefixed_direct))
                    self.assertEqual(res_prefixed_direct[0][0], "image")
                    self.assertTrue(res_prefixed_direct[0][1].endswith("星见雅.png"))

                self.assertIsNone(main_mod.CARD_DIRECT_QUERY_PATTERN.match("[主人(1061779868)] /card sub 鸣潮"))

                ev_prefixed_natural = _FakeEvent(
                    umo="group:prefixed",
                    message_str="[鸣潮玩家(1061779868)] 终末地 42姐 一图流",
                )
                res_prefixed_natural = _collect_async_gen(plugin.on_game_card_query(ev_prefixed_natural))
                self.assertEqual(res_prefixed_natural[0][0], "image")
                self.assertTrue(res_prefixed_natural[0][1].endswith("莱万汀.png"))

                # 4. /card help 四层降级链：text -> cache/Playwright -> 独立子进程 -> html_render -> plain text
                self.assertTrue(main_mod._HELP_RENDER_OPTIONS.get("full_page"))
                self.assertGreaterEqual(int(main_mod._HELP_RENDER_OPTIONS.get("viewport_height", 0)), 1200)
                ev_help_text = _FakeEvent(umo="group:1", message_str="/card help text")
                res_ht = _collect_async_gen(plugin.card_help(ev_help_text, "text"))
                self.assertEqual(res_ht[0][0], "plain")
                self.assertIn("绝区零 (zzz) [已订阅推送]", res_ht[0][1])

                # 第 1 层命中预置缓存 PNG
                _, expected_key = build_help_html(
                    runtime_paths=plugin.paths,
                    adapters=plugin.adapters,
                    enabled_games=plugin.enabled_games,
                    session_subscriptions=["zzz"],
                    enable_auto_sync=plugin.enable_auto_sync,
                    sync_interval_minutes=plugin.sync_interval_minutes,
                    enable_push=plugin.enable_push,
                )
                cached_png = plugin.paths.help_cache_dir / f"help_{expected_key}.png"
                from PIL import Image
                Image.new("RGB", (2, 2)).save(cached_png)

                async def _inline_to_thread(fn, *args, **kwargs):
                    return fn(*args, **kwargs)

                with mock.patch.object(main_mod.asyncio, "to_thread", _inline_to_thread):
                    ev_help = _FakeEvent(umo="group:1", message_str="/card help")
                    res_h1 = _collect_async_gen(plugin.card_help(ev_help, ""))
                    self.assertEqual(res_h1[0], ("image", str(cached_png)))

                    # 第 2 层：Playwright 失败时降级 html_render
                    async def _fake_html_render(html_str, data, options=None):
                        return "/tmp/fallback_help.png"

                    plugin.html_render = _fake_html_render
                    with mock.patch.object(main_mod, "render_help_card_png", side_effect=RuntimeError("no chromium")):
                        res_h2 = _collect_async_gen(plugin.card_help(ev_help, ""))
                        self.assertEqual(res_h2[0], ("image", "/tmp/fallback_help.png"))

                        # 第 3 层：html_render 也失败时降级纯文本
                        async def _broken_html_render(*_a, **_kw):
                            raise RuntimeError("render failed")

                        plugin.html_render = _broken_html_render
                        res_h3 = _collect_async_gen(plugin.card_help(ev_help, ""))
                        self.assertEqual(res_h3[0][0], "plain")
                        self.assertIn("常用指令", res_h3[0][1])
            finally:
                sys.modules.pop("game_card_main_p5", None)
                _restore_modules(saved_mods)

    def test_on_demand_sync_and_local_json_render_in_main_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            paths = RuntimePaths.from_data_dir(data_dir)
            paths.ensure_dirs()
            paths.for_game("zzz").ensure_dirs()

            saved_mods = _install_astrbot_stubs(data_dir)
            try:
                spec = importlib.util.spec_from_file_location("game_card_main_p5_ondemand", ROOT_DIR / "main.py")
                assert spec and spec.loader
                main_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(main_mod)

                plugin = main_mod.GameCardPlugin(
                    _FakeContext(),
                    config={"enable_auto_sync": False, "enable_on_demand_sync": True},
                )
                plugin._sync_lock = _ImmediateLock()

                zzz_adapter = plugin._get_adapter("zzz")
                assert zzz_adapter is not None
                probe_calls = 0

                def fake_probe(*, proxy=None, timeout=15.0):
                    nonlocal probe_calls
                    probe_calls += 1
                    return [
                        CatalogEntry(entry_id="2290", name="挽昼", update_at="u1"),
                        CatalogEntry(entry_id="2293", name="知更鸟", update_at="u2"),
                    ]

                sync_calls: list[tuple[str, str]] = []

                async def fake_sync_subproc(game_id: str, char_name: str):
                    sync_calls.append((game_id, char_name))
                    gp = plugin.paths.for_game(game_id)
                    gp.ensure_dirs()
                    (gp.chars_dir / f"{char_name}.json").write_text(json.dumps({
                        "character": {"name": char_name},
                        "meta": {"template_hash": get_template_hash(plugin._get_adapter(game_id).get_template_path()),
                                 "fetched_at": "2026-12-20 08:00:00"},
                    }), encoding="utf-8")
                    (gp.cards_dir / f"{char_name}.png").write_bytes(b"ON-DEMAND-PNG")
                    return True, ""

                async def _inline_to_thread(fn, *args, **kwargs):
                    return fn(*args, **kwargs)

                with (
                    mock.patch.object(zzz_adapter, "probe_catalog", side_effect=fake_probe),
                    mock.patch.object(plugin, "_sync_single_char_subprocess", side_effect=fake_sync_subproc),
                    mock.patch.object(main_mod.asyncio, "to_thread", _inline_to_thread),
                ):
                    # 1. 自然语言查询未缓存角色：先提示按需同步，再返回生成卡片
                    ev1 = _FakeEvent(
                        umo="group:1",
                        message_str="[主人(1061779868)] 绝区零挽昼一图流",
                    )
                    res1 = _collect_async_gen(plugin.on_game_card_query(ev1))
                    self.assertEqual(len(res1), 2)
                    self.assertEqual(res1[0][0], "plain")
                    self.assertIn("按需联网同步", res1[0][1])
                    self.assertEqual(res1[1][0], "image")
                    self.assertTrue(res1[1][1].endswith("挽昼.png"))
                    self.assertEqual(sync_calls, [("zzz", "挽昼")])

                    # 2. /card zzz 知更鸟 命中缓存目录（无需重复 probe）
                    ev2 = _FakeEvent(umo="group:1", message_str="/card zzz 知更鸟")
                    res2 = _collect_async_gen(plugin.on_card_direct_query(ev2))
                    self.assertEqual(res2[0][0], "plain")
                    self.assertEqual(res2[1][0], "image")
                    self.assertTrue(res2[1][1].endswith("知更鸟.png"))
                    self.assertEqual(probe_calls, 1)

                    # 3. 不存在的角色不触发子进程同步
                    sync_calls.clear()
                    ev3 = _FakeEvent(umo="group:1", message_str="绝区零不存在的角色一图流")
                    res3 = _collect_async_gen(plugin.on_game_card_query(ev3))
                    self.assertEqual(len(res3), 1)
                    self.assertEqual(res3[0][0], "plain")
                    self.assertIn("未找到《绝区零》角色", res3[0][1])
                    self.assertEqual(sync_calls, [])

                    # 4. 噪音词不触发目录探测或同步
                    ev_noise = _FakeEvent(umo="group:1", message_str="绝区零怎么一图流")
                    self.assertEqual(_collect_async_gen(plugin.on_game_card_query(ev_noise)), [])
                    self.assertEqual(sync_calls, [])

                    # 5. 本地已有 JSON 但缺 PNG：走离线 render_single_json，不调子进程同步
                    gp_zzz = plugin.paths.for_game("zzz")
                    (gp_zzz.chars_dir / "星见雅.json").write_text(
                        '{"character":{"name":"星见雅","element":"冰"}}', encoding="utf-8",
                    )

                    def fake_render_single(json_path, target_png, **_kwargs):
                        Path(target_png).write_bytes(b"RENDERED-FROM-JSON")
                        return (900, 1200)

                    with mock.patch.object(main_mod, "render_single_json", side_effect=fake_render_single):
                        ev_json = _FakeEvent(umo="group:1", message_str="绝区零雅一图流")
                        res_json = _collect_async_gen(plugin.on_game_card_query(ev_json))
                        self.assertEqual(len(res_json), 1)
                        self.assertEqual(res_json[0][0], "image")
                        self.assertTrue(res_json[0][1].endswith("星见雅.png"))
                        self.assertEqual(sync_calls, [])

                    # 6. 关闭 enable_on_demand_sync 时不触发探测或同步
                    plugin.enable_on_demand_sync = False
                    ev_off = _FakeEvent(umo="group:1", message_str="绝区零卡芙卡一图流")
                    res_off = _collect_async_gen(plugin.on_game_card_query(ev_off))
                    self.assertEqual(len(res_off), 1)
                    self.assertEqual(res_off[0][0], "plain")
                    self.assertEqual(sync_calls, [])

                # 7. 动态自然语言正则（含模拟未来新增游戏）+ 蕾米前缀匹配/歧义提示
                plugin.enable_on_demand_sync = True
                self.assertIsNotNone(main_mod.MULTI_QUERY_PATTERN.search("明日方舟终末地 佩丽卡 一图流"))

                class _FakeFutureAdapter:
                    game_id = "new_future_rpg"
                    display_name = "星穹幻想"
                    aliases = ("星穹", "xqhx")

                dyn_pat = main_mod._build_multi_query_pattern([*plugin.adapters, _FakeFutureAdapter()])
                self.assertIsNotNone(dyn_pat.search("星穹幻想 角色甲 一图流"))

                gp_zzz = plugin.paths.for_game("zzz")
                (gp_zzz.cards_dir / "蕾米埃尔·丹.png").write_bytes(b"REMI-PNG")
                (gp_zzz.chars_dir / "蕾米埃尔·丹.json").write_text(
                    json.dumps({"character": {"name": "蕾米埃尔·丹", "en_name": "REMIELLE"}}, ensure_ascii=False),
                    encoding="utf-8",
                )
                for q_msg in ("绝区零 蕾米 一图流", "/card 蕾米", "/card zzz remielle"):
                    ev_r = _FakeEvent(umo="group:1", message_str=q_msg)
                    fn = plugin.on_game_card_query if q_msg.endswith("一图流") else plugin.on_card_direct_query
                    res_r = _collect_async_gen(fn(ev_r))
                    self.assertEqual(res_r[0][0], "image")
                    self.assertTrue(res_r[0][1].endswith("蕾米埃尔·丹.png"))

                # 未设别名的本地歧义前缀只提示候选，不拉起同步
                (gp_zzz.cards_dir / "阿尔法·贝塔.png").write_bytes(b"ALPHA-PNG")
                (gp_zzz.cards_dir / "阿尔托·莉亚.png").write_bytes(b"ALTO-PNG")
                sync_calls.clear()
                ev_amb = _FakeEvent(umo="group:1", message_str="绝区零 阿尔 一图流")
                res_amb = _collect_async_gen(plugin.on_game_card_query(ev_amb))
                self.assertEqual(res_amb[0][0], "plain")
                self.assertIn("找到多个相似角色", res_amb[0][1])
                self.assertEqual(sync_calls, [])

                # _extract_sync_error_summary 优先提取 [ERROR] 行，不被末尾 [SKIP] 截断
                fake_stdout = "\n".join(
                    [
                        "[1/67] [SYNC] 蕾米埃尔·丹...",
                        "  -> [ERROR] 蕾米埃尔·丹: HoYoWiki 关键双语词典缺失",
                        "[62/67] [SKIP] 比利·奇德 (up-to-date)",
                        "[67/67] [SKIP] 安东·伊万诺夫 (up-to-date)",
                        "[DONE] total=67, updated=0, skipped=66, failed=1",
                    ]
                )
                err_sum = plugin._extract_sync_error_summary(fake_stdout, "")
                self.assertIn("[ERROR] 蕾米埃尔·丹", err_sum)
                self.assertNotIn("SKIP", err_sum)

                fake_4_errs = "\n".join(
                    [
                        "  -> [ERROR] 角色A: err1",
                        "  -> [ERROR] 角色B: err2",
                        "  -> [ERROR] 角色C: err3",
                        "  -> [ERROR] 角色D: err4",
                        "[DONE] total=4, updated=0, skipped=0, failed=4",
                    ]
                )
                err_sum_4 = plugin._extract_sync_error_summary(fake_4_errs, "")
                self.assertIn("共 4 项失败", err_sum_4)
                self.assertIn("角色A", err_sum_4)
                self.assertIn("角色C", err_sum_4)
                self.assertIn("角色D", err_sum_4)
                same_error = "\n".join(f" -> [ERROR] 角色{i}: 相同原因" for i in range(12))
                summary = plugin._extract_sync_error_summary(same_error, "")
                self.assertIn("角色11", summary)
                self.assertIn("共 12 项失败", summary)
                self.assertEqual(summary.count("相同原因"), 1)
            finally:
                sys.modules.pop("game_card_main_p5_ondemand", None)
                _restore_modules(saved_mods)


class TestOnDemandCatalogHit(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        module, saved = _load_main_module(Path(tmp.name) / "data", "game_card_catalog_hit")
        self.module = module
        self.addCleanup(_restore_modules, saved)
        self.plugin = module.GameCardPlugin(_FakeContext(), config={"enable_auto_sync": False})
        self.plugin.enabled_games = ["zzz"]
        self.gp = self.plugin.paths.for_game("zzz")
        self.gp.ensure_dirs()
        self.adapter = self.plugin._get_adapter("zzz")
        self.entry = CatalogEntry("test", "双生", raw={"en_name": "TwinStar"})
        self.png = self.gp.cards_dir / "双生.png"
        self.jp = self.gp.chars_dir / "双生.json"
        probe = mock.patch.object(self.adapter, "probe_catalog", return_value=[self.entry])
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        sync = mock.patch.object(self.plugin, "_sync_single_char_subprocess", return_value=(True, ""))
        self.sync = sync.start()
        self.addCleanup(sync.stop)

    async def query(self, text="/card zzz TwinStar"):
        event = _FakeEvent(umo="group:test", message_str=text)
        return [item async for item in self.plugin.on_card_direct_query(event)]

    async def test_games_subscriptions_and_manual_sync_scope(self):
        event = _FakeEvent(umo="group:test", message_str="/card sync zzz fix", is_admin=True)
        self.png.write_bytes(b"cached")
        self.plugin.sub_store.subscribe(event.unified_msg_origin, ["zzz"])
        games = [r async for r in self.plugin.card_games(event)]
        self.assertIn("绝区零 (zzz) [已启用]｜本地卡片：1 张", games[0][1])
        status = [r async for r in self.plugin.card_subs(event)]
        self.assertIn("绝区零", status[0][1].splitlines()[0])
        self.assertIn("自动巡检：关闭", status[0][1])
        with mock.patch.object(self.plugin, "_run_multi_sync_background") as run:
            reply = [r async for r in self.plugin.card_sync(event)]
            self.assertIn("残缺修复同步", reply[0][1])
            await self.plugin._sync_task
            run.assert_awaited_once_with(umo=event.unified_msg_origin, game_ids=["zzz"], force=False, fix_missing=True)

    async def test_external_help_renderer_caches_python_and_cleans_up(self):
        from PIL import Image
        configured = self.plugin.paths.data_dir / "external-python"
        configured.touch()
        self.plugin.sync_python_path = str(configured)
        target = self.plugin.paths.help_cache_dir / "result.png"
        html_paths = []
        async def launch(*args, **kwargs):
            html = Path(args[args.index("--render-help-html-file") + 1])
            self.assertEqual(html.read_text(encoding="utf-8"), "<p>帮助</p>")
            html_paths.append(html)
            self.assertEqual(Path(args[args.index("--output") + 1]), target)
            self.assertEqual(kwargs["env"][self.module.ENV_DATA_DIR], str(self.plugin.paths.data_dir))
            process = mock.MagicMock(returncode=0 if len(html_paths) == 1 else 1)
            process.communicate = mock.AsyncMock(return_value=(b"", b""))
            if process.returncode == 0:
                Image.new("RGB", (8, 8)).save(target)
            return process

        with mock.patch.object(self.module, "_python_has_runtime", return_value=True) as check, \
             mock.patch.object(self.module.asyncio, "create_subprocess_exec", side_effect=launch):
            self.assertEqual(await self.plugin._render_help_via_subprocess("<p>帮助</p>", target), target)
            self.assertIsNone(await self.plugin._render_help_via_subprocess("<p>帮助</p>", target))
            check.assert_called_once_with(str(configured))
        self.assertEqual(len(set(html_paths)), 2)
        self.assertFalse(any(path.exists() for path in html_paths))
        self.assertFalse(self.plugin._active_async_procs)

    async def test_closing_progress_message_allows_retry(self):
        event = _FakeEvent(umo="group:test")
        request = self.plugin._reply_card_with_on_demand(event, "zzz", "双生", not_found_text="")
        self.assertIn("按需联网同步", (await request.__anext__())[1])
        self.assertIn(("zzz", "双生"), self.plugin._in_flight_chars)
        await request.aclose()
        self.assertFalse(self.plugin._in_flight_chars)
        self.sync.assert_not_awaited()
        result = await self.query()
        self.sync.assert_awaited_once_with("zzz", "双生")
        self.assertIn("失败", result[-1][1])  # 仅退出码成功，无产物

    async def test_exact_cache_written_during_probe_is_reused_for_catalog_alias(self):
        def probe(**kwargs):
            self.jp.write_text(json.dumps({
                "character": {"name": "双生"},
                "meta": {"template_hash": get_template_hash(self.adapter.get_template_path())},
            }), encoding="utf-8")
            self.png.write_bytes(b"complete")
            return [self.entry]

        self.probe.side_effect = probe
        for query in ("/card zzz TwinStar", "/card TwinStar"):
            self.assertEqual(await self.query(query), [("image", str(self.png))])
        self.probe.assert_called_once()
        self.sync.assert_not_awaited()

    async def test_catalog_alias_uses_old_profile_repair_and_safe_fallback(self):
        self.jp.write_text(json.dumps({
            "character": {"name": "双生", "element": "冰", "mindscapes": []}, "meta": {"template_hash": "old"},
        }), encoding="utf-8")
        self.png.write_bytes(b"legacy")
        self.sync.return_value = (False, "offline")
        self.assertEqual(await self.query(), [("image", str(self.png))])
        self.sync.assert_awaited_once_with("zzz", "双生")
        self.assertIn(("zzz", "双生"), self.plugin._profile_backoff)

    async def test_catalog_alias_never_reuses_nearby_or_mismatched_cache(self):
        (self.gp.cards_dir / "双生姐.png").write_bytes(b"nearby")
        self.jp.write_text(json.dumps({"character": {"name": "双生姐"}}), encoding="utf-8")
        self.png.write_bytes(b"wrong")
        result = await self.query()
        self.sync.assert_awaited_once_with("zzz", "双生")
        self.assertFalse(any(kind == "image" for kind, _ in result))
        self.assertIn("失败", result[-1][1])
        self.jp.unlink()
        self.png.unlink()
        self.sync.reset_mock()
        result = await self.query("/card TwinStar")
        self.sync.assert_awaited_once_with("zzz", "双生")
        self.assertFalse(any(kind == "image" for kind, _ in result))


if __name__ == "__main__":
    unittest.main()
