"""不安装 AstrBot 也能验证宿主联调的文件范围和退出清理。"""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import astrbot_host_smoke as host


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
