"""不安装 AstrBot 也能验证指令边界、宿主联调的文件范围和退出清理。"""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import astrbot_host_smoke as host
from tests.test_phase4_scheduler import _FakeContext, _FakeEvent, _restore_modules
from tests.test_phase7_reliability import _load_main_module


class TestHostCommands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.module, saved = _load_main_module(Path(tmp.name), "game_card_host_commands")
        self.addCleanup(_restore_modules, saved)

    def test_direct_query_does_not_capture_spaced_subcommands(self):
        direct = self.module.CARD_DIRECT_QUERY_PATTERN
        for prefix in ("card", "/card", "[主人(123)] /card"):
            for sep in (" ", "   ", "\t ", " \u3000"):
                for sub in ("help text", "games", "sub 鸣潮", "subs", "unsub all", "sync nte fix"):
                    message = prefix + sep + sub
                    with self.subTest(message=message):
                        self.assertIsNone(direct.search(message))
                for query in ("联调角色", "鸣潮 联调角色", "subzero"):
                    message = prefix + sep + query
                    with self.subTest(message=message):
                        self.assertEqual(direct.search(message).group(1), query)

    async def test_query_with_suffix_is_handled_once_by_command(self):
        plugin = self.module.GameCardPlugin(_FakeContext(), config={
            "enable_auto_sync": False, "enable_on_demand_sync": False,
        })
        paths = plugin.paths.for_game(host.GAME)
        paths.ensure_dirs()
        image = paths.cards_dir / f"{host.SAMPLE}.png"
        image.write_bytes(b"cached")
        for message, handler in (
            (f"/card 鸣潮 {host.SAMPLE}一图流", plugin.on_card_direct_query),
            (f"card 鸣潮 {host.SAMPLE} 的一图流", plugin.on_card_direct_query),
            (f"[主人(123)] /card 鸣潮 {host.SAMPLE}一图流", plugin.on_card_direct_query),
            (f"/一图流 鸣潮 {host.SAMPLE}一图流", plugin.cmd_yituliu_alias),
        ):
            with self.subTest(message=message):
                event = _FakeEvent(umo="group:test", message_str=message)
                self.assertEqual([item async for item in plugin.on_game_card_query(event)], [])
                self.assertEqual([item async for item in handler(event)], [("image", str(image))])


class TestHostIsolation(unittest.TestCase):
    def test_only_bundled_files_are_staged(self):
        required = {
            "main.py", "metadata.yaml", "requirements.txt", "_conf_schema.json", "logo.png",
            "core/games/test/adapter.py", "core/games/test/aliases.json", "templates/base.html",
            "assets/logo.png", "assets/game_icons/test.png", "assets/weapon_types/佩枪.png",
            "data/aliases.json", "data/guides/test/资料.json",
        }
        private = {
            "data/plugin_data/test/subscriptions.json", "data/chars/角色.json", "data/cmd_config.json",
            "data/temp/资料.json", "data/overrides/角色.json", "assets/chars/角色.png",
            "assets/shared/icon.png", "assets/local.png", "core/__pycache__/cached.pyc",
            "core/.env", "templates/debug.txt", "data/guides/test/草稿.txt",
        }
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "source", Path(tmp) / "plugin"
            for name in required | private:
                file = src / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(name.encode())
            host._stage_plugin(src, dst)
            self.assertEqual({p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file()}, required)
            for name in required:
                self.assertEqual((dst / name).read_bytes(), name.encode())

    def test_rejects_linked_data_or_assets_before_reading_contents(self):
        # 模拟 Windows 目录联接和普通符号链接，无需系统创建链接权限。
        for info in (SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT),
                     SimpleNamespace(st_mode=stat.S_IFLNK)):
            with patch.object(Path, "lstat", return_value=info), self.assertRaises(ValueError):
                host._stage_plugin(Path("source"), Path("plugin"))

    def test_subprocess_failure_cleans_up_temporary_host(self):
        with patch.dict(os.environ, {"WW_CARD_DATA_DIR": "legacy", "ASTRBOT_TEST_FLAG": "outside"}), \
                patch.object(host.subprocess, "run", side_effect=subprocess.TimeoutExpired("test", 60)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                host._isolate()
        args = run.call_args.kwargs
        root = args["cwd"]
        self.assertNotIn("WW_CARD_DATA_DIR", args["env"])
        self.assertNotIn("ASTRBOT_TEST_FLAG", args["env"])
        self.assertEqual(Path(args["env"]["ASTRBOT_ROOT"]), root)
        self.assertEqual(Path(args["env"]["GAME_CARD_DATA_DIR"]), root / "data/plugin_data" / host.NAME)
        self.assertFalse(root.exists())
