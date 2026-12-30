"""Phase 6 发布前合规门禁、元数据一致性与仓库静态安全检查。"""

from __future__ import annotations

import ast
import json
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from core import discover_adapters, get_project_version
from core.paths import ROOT_DIR


_RUNTIME_AT_ROOT = ("chars", "cards", "kb_docs", "output", "help_cache", "games", "rosters", "inventories",
                    "material_plans")


def _local_only(path: Path) -> bool:
    parts = tuple(part.casefold() for part in path.parts)
    if parts and parts[0] in _RUNTIME_AT_ROOT:
        return True
    if any(p in {".git", ".oil-ui", ".antigravityignore", "__pycache__", ".pytest_cache",
                 ".venv", "venv"} for p in parts):
        return True
    return parts[:2] in {
        ("data", "plugin_data"), ("data", "chars"), ("data", "temp"), ("data", "cmd_config.json"),
        ("data", "sample_char.json"), ("data", "t2i_templates"), ("assets", "chars"), ("assets", "shared"),
    }


def _source_files(root: Path):
    """扫描源码和新增文件。先排除本地目录再递归，兼容解压后没有 Git 的副本。"""
    def visit(folder):
        for path in folder.iterdir():
            if _local_only(path.relative_to(root)):
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise AssertionError(f"发布检查不跟随链接或重解析点 {path}")
            if stat.S_ISDIR(info.st_mode):
                yield from visit(path)
            elif stat.S_ISREG(info.st_mode):
                yield path

    yield from visit(root)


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
            tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT_DIR, timeout=15).decode().split("\0")
            self.assertEqual([x for x in tracked if x and _local_only(Path(x))], [])
        self_path = Path(__file__).resolve()
        for p in _source_files(ROOT_DIR):
            if p.resolve() == self_path:
                continue
            if p.suffix.lower() in {".py", ".json", ".yaml", ".yml", ".md", ".html", ".txt"}:
                content = p.read_text(encoding="utf-8", errors="ignore")
                self.assertIsNone(abs_path_pat.search(content), f"发现硬编码本机路径: {p}")
                self.assertIsNone(secret_pat.search(content), f"发现疑似硬编码凭据: {p}")

        # 插件源码目录下不得残留运行时持久化目录
        for forbidden_dir in _RUNTIME_AT_ROOT:
            self.assertFalse(
                (ROOT_DIR / forbidden_dir).exists(),
                f"插件源码根目录不应包含运行时目录: {forbidden_dir}",
            )

    def test_scan_excludes_runtime_files_but_keeps_new_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kept = {"core/new.py", "data/guides/test/资料.json", "tests/new_test.py"}
            excluded = {"rosters/member.json", "inventories/member.json", "data/plugin_data/plugin/chars/角色.json",
                        "material_plans/member.json", "data/chars/旧档案.json", "chars/旧档案.json",
                        "assets/shared/test.py", ".venv/Lib/dependency.py", "data/cmd_config.json"}
            for name in kept | excluded:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            self.assertEqual({p.relative_to(root).as_posix() for p in _source_files(root)}, kept)
            self.assertTrue(all(_local_only(Path(name)) for name in excluded))

    def test_readme_assets_and_links_exist(self) -> None:
        readme_text = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("astrbot_plugin_game_card", readme_text)
        self.assertIn("https://github.com/Kaga33/astrbot_plugin_game_card", readme_text)
        for img_rel in (
            "logo.png",
            "docs/preview_lineup.jpg",
            "docs/preview_materials.jpg",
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
            "docs/preview_genshin_nahida.jpg",
            "docs/preview_genshin_raiden.jpg",
            "docs/preview_hsr_acheron.jpg",
            "docs/preview_help.jpg",
        ):
            self.assertIn(img_rel, readme_text)
            img_path = ROOT_DIR / img_rel
            self.assertTrue(img_path.is_file() and img_path.stat().st_size > 0, f"预览图缺失: {img_rel}")

    def test_no_stdlib_logging_imports(self) -> None:
        for py_file in _source_files(ROOT_DIR):
            if py_file.suffix.lower() != ".py":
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
assert [a.game_id for a in adapters] == ["wuthering_waves", "zzz", "endfield", "nte", "genshin", "hsr"], adapters
for adapter in adapters:
    assert adapter.__class__.__module__.startswith(
        "fake_data.plugins.astrbot_plugin_game_card.core.games."
    ), adapter.__class__.__module__
"""
        res = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", script, str(ROOT_DIR)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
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
