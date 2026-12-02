"""Phase 6 发布前合规门禁、元数据一致性与仓库静态安全检查。"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from core import get_project_version
from core.paths import ROOT_DIR


class TestPhase6ReleaseChecks(unittest.TestCase):
    def test_metadata_version_and_requirements_clean(self) -> None:
        meta_path = ROOT_DIR / "metadata.yaml"
        self.assertTrue(meta_path.is_file())
        meta_text = meta_path.read_text(encoding="utf-8")
        self.assertIn("name: astrbot_plugin_game_card", meta_text)
        self.assertIn("https://github.com/Kaga33/astrbot_plugin_game_card", meta_text)
        self.assertIn("version: v2.1.1", meta_text)
        self.assertEqual(get_project_version(), "v2.1.1")

        req_path = ROOT_DIR / "requirements.txt"
        req_text = req_path.read_text(encoding="utf-8").lower()
        self.assertNotIn("astrbot", req_text)
        for pkg in ("playwright", "jinja2", "pillow"):
            self.assertIn(pkg, req_text)

    def test_no_hardcoded_local_paths_secrets_or_runtime_pollution(self) -> None:
        abs_path_pat = re.compile(r"[A-Za-z]:\\\\Users\\\\|[A-Za-z]:/Users/|astrbot_launcher", re.I)
        secret_pat = re.compile(r'(?:api[_-]?key|secret|token|cookie|password)\s*[:=]\s*["\'][^"\']{8,}', re.I)

        self_path = Path(__file__).resolve()
        for p in ROOT_DIR.rglob("*"):
            if any(part in {".git", "__pycache__", ".pytest_cache"} for part in p.parts):
                continue
            if p.resolve() == self_path:
                continue
            if p.is_file() and p.suffix.lower() in {".py", ".json", ".yaml", ".yml", ".md", ".html", ".txt"}:
                content = p.read_text(encoding="utf-8", errors="ignore")
                self.assertIsNone(abs_path_pat.search(content), f"发现硬编码本机路径: {p}")
                self.assertIsNone(secret_pat.search(content), f"发现疑似硬编码凭据: {p}")

        # 插件源码目录下不得残留运行时持久化目录
        for forbidden_dir in ("chars", "cards", "kb_docs", "output", "help_cache", "games"):
            self.assertFalse(
                (ROOT_DIR / forbidden_dir).exists(),
                f"插件源码根目录不应包含运行时目录: {forbidden_dir}",
            )

    def test_readme_assets_and_links_exist(self) -> None:
        readme_text = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("astrbot_plugin_game_card", readme_text)
        self.assertIn("https://github.com/Kaga33/astrbot_plugin_game_card", readme_text)
        for img_rel in (
            "logo.png",
            "docs/preview_changli.jpg",
            "docs/preview_phoebe.jpg",
            "docs/preview_zzz_miyabi.jpg",
            "docs/preview_endfield_laevatain.jpg",
            "docs/preview_help.jpg",
        ):
            self.assertIn(img_rel, readme_text)
            img_path = ROOT_DIR / img_rel
            self.assertTrue(img_path.is_file() and img_path.stat().st_size > 0, f"预览图缺失: {img_rel}")

    def test_no_stdlib_logging_imports(self) -> None:
        for py_file in ROOT_DIR.rglob("*.py"):
            if any(part in {".git", "__pycache__", ".pytest_cache"} for part in py_file.parts):
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == "logging" or alias.name.startswith("logging."),
                            f"{py_file} 不应导入内置 logging: {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(
                        mod == "logging" or mod.startswith("logging."),
                        f"{py_file} 不应从内置 logging 导入: {mod}",
                    )


if __name__ == "__main__":
    unittest.main()
