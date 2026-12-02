"""仓库平滑更名为 astrbot_plugin_game_card 的数据目录无损迁移与环境变量兼容离线单测。"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import (
    ENV_DATA_DIR,
    ENV_PYTHON,
    LEGACY_ENV_DATA_DIR,
    LEGACY_ENV_PYTHON,
    LEGACY_PLUGIN_NAME,
    PLUGIN_NAME,
    RuntimePaths,
    build_help_context,
    compute_help_cache_key,
    get_runtime_paths,
    migrate_legacy_plugin_data_dir,
    resolve_plugin_data_dir,
    resolve_python_env,
)
from core.paths import ROOT_DIR
from tests.test_phase4_scheduler import _install_astrbot_stubs, _restore_modules


class TestRenameMigrationAndCompat(unittest.TestCase):
    def test_legacy_plugin_dir_lossless_migration_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data_root = Path(tmp) / "data" / "plugin_data"
            legacy_dir = plugin_data_root / LEGACY_PLUGIN_NAME
            new_dir = plugin_data_root / PLUGIN_NAME

            # 构造完整旧目录结构
            (legacy_dir / "games" / "wuthering_waves" / "chars").mkdir(parents=True)
            (legacy_dir / "games" / "zzz" / "cards").mkdir(parents=True)
            (legacy_dir / "overrides" / "zzz").mkdir(parents=True)
            (legacy_dir / "help_cache").mkdir(parents=True)

            (legacy_dir / "games" / "wuthering_waves" / "chars" / "长离.json").write_text(
                '{"name": "长离"}', encoding="utf-8"
            )
            (legacy_dir / "games" / "zzz" / "cards" / "星见雅.png").write_bytes(b"ZZZ-CARD")
            (legacy_dir / "overrides" / "zzz" / "星见雅.json").write_text(
                '{"note": "hotfix"}', encoding="utf-8"
            )
            (legacy_dir / "help_cache" / "help_old.png").write_bytes(b"OLD-HELP")
            (legacy_dir / "subscriptions.json").write_text(
                json.dumps({"version": 1, "sessions": {"group:1": {"games": ["zzz"]}}}),
                encoding="utf-8",
            )
            (legacy_dir / "push_state.json").write_text(
                json.dumps({"games": {"zzz": {"baseline_seeded": True}}}),
                encoding="utf-8",
            )

            paths = get_runtime_paths(new_dir)
            self.assertEqual(paths.data_dir, new_dir.resolve())
            self.assertTrue((new_dir / ".migrated_from_ww_card").is_file())

            self.assertEqual(
                (paths.for_game("wuthering_waves").chars_dir / "长离.json").read_text(encoding="utf-8"),
                '{"name": "长离"}',
            )
            self.assertEqual(
                (paths.for_game("zzz").cards_dir / "星见雅.png").read_bytes(),
                b"ZZZ-CARD",
            )
            self.assertEqual(
                (paths.overrides_dir / "zzz" / "星见雅.json").read_text(encoding="utf-8"),
                '{"note": "hotfix"}',
            )
            self.assertEqual((paths.help_cache_dir / "help_old.png").read_bytes(), b"OLD-HELP")
            self.assertIn("group:1", paths.subscriptions_path.read_text(encoding="utf-8"))
            self.assertIn("baseline_seeded", paths.push_state_path.read_text(encoding="utf-8"))

            # 再次触发必须幂等返回 False
            self.assertFalse(migrate_legacy_plugin_data_dir(new_dir))

    def test_legacy_plugin_dir_chained_v1_ww_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data_root = Path(tmp) / "data" / "plugin_data"
            legacy_dir = plugin_data_root / LEGACY_PLUGIN_NAME
            new_dir = plugin_data_root / PLUGIN_NAME

            # 旧目录本身还是 v1 扁平鸣潮结构
            (legacy_dir / "chars").mkdir(parents=True)
            (legacy_dir / "cards").mkdir(parents=True)
            (legacy_dir / "kb_docs").mkdir(parents=True)
            (legacy_dir / "assets" / "shared").mkdir(parents=True)

            (legacy_dir / "chars" / "今汐.json").write_text('{"name": "今汐"}', encoding="utf-8")
            (legacy_dir / "cards" / "今汐.png").write_bytes(b"JINXI-PNG")
            (legacy_dir / "kb_docs" / "今汐.md").write_text("# 今汐", encoding="utf-8")
            (legacy_dir / "assets" / "shared" / "w1.png").write_bytes(b"ICON")

            paths = get_runtime_paths(new_dir)
            paths.ensure_dirs()
            ww = paths.for_game("wuthering_waves")
            self.assertEqual((ww.chars_dir / "今汐.json").read_text(encoding="utf-8"), '{"name": "今汐"}')
            self.assertEqual((ww.cards_dir / "今汐.png").read_bytes(), b"JINXI-PNG")
            self.assertEqual((ww.kb_docs_dir / "今汐.md").read_text(encoding="utf-8"), "# 今汐")
            self.assertEqual((ww.shared_assets_dir / "w1.png").read_bytes(), b"ICON")

    def test_legacy_plugin_dir_migration_never_overwrites_existing_new_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data_root = Path(tmp) / "data" / "plugin_data"
            legacy_dir = plugin_data_root / LEGACY_PLUGIN_NAME
            new_dir = plugin_data_root / PLUGIN_NAME

            (legacy_dir / "games" / "zzz" / "chars").mkdir(parents=True)
            (legacy_dir / "overrides" / "endfield").mkdir(parents=True)
            (legacy_dir / "subscriptions.json").write_text('{"source": "legacy"}', encoding="utf-8")
            (legacy_dir / "push_state.json").write_text('{"pushed": ["old_1"]}', encoding="utf-8")
            (legacy_dir / "games" / "zzz" / "chars" / "星见雅.json").write_text(
                '{"version": "old"}', encoding="utf-8"
            )
            (legacy_dir / "overrides" / "endfield" / "佩丽卡.json").write_text(
                '{"note": "from_legacy"}', encoding="utf-8"
            )

            # 新目录已存在较新的同名文件
            (new_dir / "games" / "zzz" / "chars").mkdir(parents=True)
            (new_dir / "subscriptions.json").write_text('{"source": "new"}', encoding="utf-8")
            (new_dir / "games" / "zzz" / "chars" / "星见雅.json").write_text(
                '{"version": "new"}', encoding="utf-8"
            )

            class _CaptureLogger:
                def __init__(self) -> None:
                    self.messages: list[str] = []

                def info(self, msg: str) -> None:
                    self.messages.append(str(msg))

            fake_logger = _CaptureLogger()
            migrated = migrate_legacy_plugin_data_dir(new_dir, logger=fake_logger)

            self.assertTrue(migrated)
            self.assertTrue(
                any("无损迁移" in msg and "跳过新目录已有冲突文件 2 个" in msg for msg in fake_logger.messages)
            )

            # 新目录已有文件绝不被覆盖
            self.assertEqual((new_dir / "subscriptions.json").read_text(encoding="utf-8"), '{"source": "new"}')
            self.assertEqual(
                (new_dir / "games" / "zzz" / "chars" / "星见雅.json").read_text(encoding="utf-8"),
                '{"version": "new"}',
            )
            # 新目录缺失文件正常迁入
            self.assertEqual((new_dir / "push_state.json").read_text(encoding="utf-8"), '{"pushed": ["old_1"]}')
            self.assertEqual(
                (new_dir / "overrides" / "endfield" / "佩丽卡.json").read_text(encoding="utf-8"),
                '{"note": "from_legacy"}',
            )
            # 冲突的旧文件不被强删
            self.assertTrue((legacy_dir / "subscriptions.json").is_file())

            marker_data = json.loads((new_dir / ".migrated_from_ww_card").read_text(encoding="utf-8"))
            self.assertEqual(marker_data["moved_files"], 2)
            self.assertEqual(marker_data["skipped_files"], 2)

    def test_env_var_priority_and_legacy_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            new_data = root / "new_data"
            old_data = root / "old_data"
            py_cfg = root / "py_cfg.exe"
            py_new = root / "py_new.exe"
            py_old = root / "py_old.exe"
            for p in (py_cfg, py_new, py_old):
                p.write_text("stub", encoding="utf-8")

            # 1. DATA_DIR 环境变量：GAME_CARD_DATA_DIR 优先，WW_CARD_DATA_DIR 兜底
            with mock.patch.dict(
                os.environ,
                {ENV_DATA_DIR: str(new_data), LEGACY_ENV_DATA_DIR: str(old_data)},
                clear=False,
            ):
                self.assertEqual(resolve_plugin_data_dir(), new_data.resolve())

            with mock.patch.dict(
                os.environ,
                {ENV_DATA_DIR: "", LEGACY_ENV_DATA_DIR: str(old_data)},
                clear=False,
            ):
                self.assertEqual(resolve_plugin_data_dir(), old_data.resolve())

            # 默认独立模式下目录名应为 astrbot_plugin_game_card
            with mock.patch.dict(
                os.environ,
                {ENV_DATA_DIR: "", LEGACY_ENV_DATA_DIR: ""},
                clear=False,
            ):
                default_dir = resolve_plugin_data_dir()
                self.assertEqual(default_dir.name, PLUGIN_NAME)
                self.assertEqual(default_dir.parent.name, "plugin_data")

            # 2. PYTHON 环境变量：GAME_CARD_PYTHON 优先，WW_CARD_PYTHON 兜底
            self.assertEqual(
                resolve_python_env({ENV_PYTHON: str(py_new), LEGACY_ENV_PYTHON: str(py_old)}),
                str(py_new),
            )
            self.assertEqual(
                resolve_python_env({ENV_PYTHON: "  ", LEGACY_ENV_PYTHON: str(py_old)}),
                str(py_old),
            )

            # 3. 验证 main._discover_python_candidates 解析顺序
            saved_mods = _install_astrbot_stubs(new_data)
            try:
                spec = importlib.util.spec_from_file_location("game_card_main_env", ROOT_DIR / "main.py")
                assert spec and spec.loader
                main_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(main_mod)

                with mock.patch.dict(
                    os.environ,
                    {ENV_PYTHON: str(py_new), LEGACY_ENV_PYTHON: str(py_old)},
                    clear=False,
                ):
                    cands_with_cfg = main_mod._discover_python_candidates(str(py_cfg))
                    self.assertEqual(cands_with_cfg[:3], [str(py_cfg), str(py_new), str(py_old)])

                with mock.patch.dict(
                    os.environ,
                    {ENV_PYTHON: "", LEGACY_ENV_PYTHON: str(py_old)},
                    clear=False,
                ):
                    cands_fallback = main_mod._discover_python_candidates("")
                    self.assertEqual(cands_fallback[0], str(py_old))
            finally:
                sys.modules.pop("game_card_main_env", None)
                _restore_modules(saved_mods)

    def test_help_cache_key_changes_with_plugin_name_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            ctx_new = build_help_context(runtime_paths=paths)
            self.assertEqual(ctx_new["plugin_name"], PLUGIN_NAME)

            ctx_old_name = dict(ctx_new, plugin_name=LEGACY_PLUGIN_NAME)
            ctx_old_ver = dict(ctx_new, version="v2.0.0")
            self.assertNotEqual(compute_help_cache_key(ctx_new), compute_help_cache_key(ctx_old_name))
            self.assertNotEqual(compute_help_cache_key(ctx_new), compute_help_cache_key(ctx_old_ver))


if __name__ == "__main__":
    unittest.main()
