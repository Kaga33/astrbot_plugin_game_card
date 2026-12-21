"""Phase 6 发布前合规门禁、元数据一致性与仓库静态安全检查。"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from core import discover_adapters, get_project_version
from core.paths import ROOT_DIR


class TestPhase6ReleaseChecks(unittest.TestCase):
    def test_metadata_version_and_requirements_clean(self) -> None:
        meta_path = ROOT_DIR / "metadata.yaml"
        self.assertTrue(meta_path.is_file())
        meta_text = meta_path.read_text(encoding="utf-8")
        self.assertIn("name: astrbot_plugin_game_card", meta_text)
        self.assertIn("https://github.com/Kaga33/astrbot_plugin_game_card", meta_text)
        versions = re.findall(r"^version:[ \t]*(v\d+\.\d+\.\d+)[ \t]*$", meta_text, re.MULTILINE)
        self.assertEqual(len(versions), 1)
        self.assertEqual(get_project_version(), versions[0])

        req_path = ROOT_DIR / "requirements.txt"
        req_text = req_path.read_text(encoding="utf-8").lower()
        self.assertNotIn("astrbot", req_text)
        for pkg in ("playwright", "jinja2", "pillow"):
            self.assertIn(pkg, req_text)

    def test_changelog_latest_matches_metadata(self) -> None:
        text = (ROOT_DIR / "CHANGELOG.md").read_text(encoding="utf-8")
        sections = re.split(r"(?m)^## ", text)[1:]
        self.assertTrue(sections, "缺少版本更新记录")
        versions = []
        for section in sections:
            header, _, body = section.partition("\n")
            self.assertRegex(header, r"^v\d+\.\d+\.\d+ - \d{4}-\d{2}-\d{2}$")
            self.assertTrue(body.strip(), f"缺少 {header} 的更新说明")
            versions.append(header.split()[0])
        self.assertEqual(versions[0], get_project_version())
        numbers = [tuple(map(int, v[1:].split("."))) for v in versions]
        self.assertEqual(numbers, sorted(set(numbers), reverse=True))
        self.assertIn("](CHANGELOG.md)", (ROOT_DIR / "README.md").read_text(encoding="utf-8"))

    def test_missing_metadata_does_not_report_an_old_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metadata.yaml"
            self.assertEqual(get_project_version(path), "unknown")
            for content in (b"version:\nauthor: example\n", b"\xff"):
                path.write_bytes(content)
                self.assertEqual(get_project_version(path), "unknown")
            path.write_text("version: 'v1.2.3' # example\n", encoding="utf-8")
            self.assertEqual(get_project_version(path), "v1.2.3")

    def test_no_hardcoded_local_paths_secrets_or_runtime_pollution(self) -> None:
        abs_path_pat = re.compile(
            r"(?<![a-z0-9])(?:[a-z]:(?:\\{1,2}|/(?!/))|(?<![/_.-])/(?:home|users)/)|astrbot_launcher", re.I,
        )
        for local in (r"C:\Users\Example", r"C:\\Users\\Example", "D:/Projects/game", "/home/name", "/Users/name"):
            self.assertRegex(local, abs_path_pat)
        self.assertNotRegex("https://example.org/v1/home/content", abs_path_pat)
        secret_pat = re.compile(r'(?:api[_-]?key|secret|token|cookie|password)\s*[:=]\s*["\'][^"\']{8,}', re.I)

        if (ROOT_DIR / ".git").exists():
            tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT_DIR).decode().split("\0")
            self.assertFalse(any(x.startswith((".oil-ui/", ".antigravityignore", "data/plugin_data/"))
                                 for x in tracked))
        self_path = Path(__file__).resolve()
        for p in ROOT_DIR.rglob("*"):
            if any(part in {".git", ".oil-ui", "__pycache__", ".pytest_cache"} for part in p.parts):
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
            "docs/preview_nte_nanally.jpg",
            "docs/preview_ww_lily.jpg",
            "docs/preview_zzz_robin.jpg",
            "docs/preview_endfield_kay.jpg",
            "docs/preview_nte_zankou.jpg",
            "docs/preview_nte_nitsa.jpg",
            "docs/preview_nte_nitsa_guide.jpg",
            "docs/preview_help.jpg",
        ):
            self.assertIn(img_rel, readme_text)
            img_path = ROOT_DIR / img_rel
            self.assertTrue(img_path.is_file() and img_path.stat().st_size > 0, f"预览图缺失: {img_rel}")

    def test_no_stdlib_logging_imports(self) -> None:
        for py_file in ROOT_DIR.rglob("*.py"):
            if any(part in {".git", ".oil-ui", "__pycache__", ".pytest_cache"} for part in py_file.parts):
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

    def test_no_absolute_core_imports_inside_core(self) -> None:
        core_dir = ROOT_DIR / "core"
        for py_file in core_dir.rglob("*.py"):
            if "__pycache__" in py_file.parts:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == "core" or alias.name.startswith("core."),
                            f"{py_file} 不应绝对导入 core: {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    mod = node.module or ""
                    self.assertFalse(
                        mod == "core" or mod.startswith("core."),
                        f"{py_file} 不应从绝对路径 core 导入: {mod}",
                    )

    def test_tools_and_library_boundaries(self) -> None:
        for root in ("core", "tools"):
            for path in (ROOT_DIR / root).rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                    if isinstance(node, ast.Import):
                        self.assertFalse(any(n.name.split(".")[0] == "astrbot" for n in node.names), path)
                    elif isinstance(node, ast.ImportFrom):
                        self.assertNotEqual((node.module or "").split(".")[0], "astrbot", path)
                    if root == "core" and isinstance(node, ast.Raise):
                        exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                        self.assertNotEqual(getattr(exc, "id", None), "SystemExit", path)

    def test_package_loaded_discover_adapters_without_top_level_core(self) -> None:
        script = """
import importlib
import os
import sys
import types
from pathlib import Path

root_dir = Path(sys.argv[1]).resolve()
cwd_dir = Path.cwd().resolve()
blocked = {
    os.path.normcase(str(root_dir)),
    os.path.normcase(str(cwd_dir)),
}
sys.path = [
    p for p in sys.path
    if p != "" and os.path.normcase(str(Path(p).resolve())) not in blocked
]

try:
    importlib.import_module("core")
except ModuleNotFoundError:
    pass
else:
    raise AssertionError("top-level core should not be importable")

for pkg_name, pkg_path in (
    ("fake_data", []),
    ("fake_data.plugins", []),
    ("fake_data.plugins.astrbot_plugin_game_card", [str(root_dir)]),
):
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = pkg_path
    sys.modules[pkg_name] = pkg

mod = importlib.import_module("fake_data.plugins.astrbot_plugin_game_card.core.registry")
adapters = mod.discover_adapters(refresh=True)
assert [a.game_id for a in adapters] == ["wuthering_waves", "zzz", "endfield", "nte"], adapters
for adapter in adapters:
    assert adapter.__class__.__module__.startswith(
        "fake_data.plugins.astrbot_plugin_game_card.core.games."
    ), adapter.__class__.__module__
"""
        res = subprocess.run(
            [sys.executable, "-c", script, str(ROOT_DIR)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"子进程失败:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")

    def test_ww_aliases_consistent_and_all_adapters_contract(self) -> None:
        root_aliases = json.loads((ROOT_DIR / "data" / "aliases.json").read_text(encoding="utf-8"))
        ww_aliases = json.loads(
            (ROOT_DIR / "core" / "games" / "wuthering_waves" / "aliases.json").read_text(encoding="utf-8")
        )
        self.assertEqual(root_aliases, ww_aliases)

        for adapter in discover_adapters(refresh=True):
            self.assertTrue(callable(getattr(adapter, "evaluate_quality", None)))
            res = adapter.evaluate_quality({"meta": {"degraded": True}})
            self.assertIn("degraded_sync", res)
            resolver = adapter.get_resolver()
            self.assertTrue(callable(getattr(resolver, "match_candidates", None)))


if __name__ == "__main__":
    unittest.main()
