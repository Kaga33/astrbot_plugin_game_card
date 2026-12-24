"""用真实子进程中断卡片提交与回滚，验证另一进程首次读取即可恢复整组文件。"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    # 子进程以 -I 启动，当前目录和运行目录都指向本例的临时目录。
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.paths import RuntimePaths
from core.renderer import _offline_render, render_and_commit_character


NAME = "合成角色"
CRASH = 87


def _data(version):
    return {
        "character": {"name": NAME, "element": "冰"},
        "meta": {"game_id": "zzz", "template_hash": version, "catalog_update_at": version,
                 "fetched_at": "2026-01-01" if version == "old" else "2026-01-02"},
    }


def _paths(gp):
    return gp.cards_dir / f"{NAME}.png", gp.kb_docs_dir / f"{NAME}.md", gp.chars_dir / f"{NAME}.json"


def _raw(gp):
    return tuple(p.read_bytes() if p.exists() else None for p in _paths(gp))


def _values(group):
    png, md, data = group
    return png, md, json.loads(data) if data is not None else None


def _render(_page, _env, _card, dest, **kwargs):
    dest.write_bytes(b"new-png")
    return 900, 1200


def _worker(mode, point):
    from core.sync_result import SyncSnapshot

    def offline_only(event, args):
        if event in ("socket.connect", "socket.getaddrinfo", "urllib.Request"):
            raise AssertionError(f"事务测试禁止联网 {event}")

    sys.addaudithook(offline_only)
    gp = RuntimePaths.from_data_dir(os.environ["GAME_CARD_DATA_DIR"]).for_game("zzz")
    if mode == "read":
        snapshot, data = SyncSnapshot.read(gp, NAME)
        print(json.dumps([snapshot.png_revision, snapshot.json_revision, snapshot.catalog, snapshot.fetched, data]))
        return

    png, md, jp = _paths(gp)
    replace = os.replace

    def interrupt(src, dst, *args, **kwargs):
        target = Path(dst)
        if target == png and point == "before-png":
            os._exit(CRASH)
        result = replace(src, dst, *args, **kwargs)
        if target == md and mode == "hold":
            print("md-replaced", flush=True)
            if not threading.Event().wait(timeout=20):
                raise TimeoutError("父进程未结束写入进程")
        if target == jp and point == "committed":
            # 避免误中本轮写入开始前清理旧日志的同名函数。
            stack.enter_context(patch("core.card_transaction._cleanup", new=after_commit))
        if target in (png, md, jp) and (point == target.suffix or mode == "rollback"):
            os._exit(CRASH)
        return result

    def after_commit(*args, **kwargs):
        os._exit(CRASH)

    with ExitStack() as stack:
        stack.enter_context(patch("os.replace", new=interrupt))
        stack.enter_context(patch("core.renderer.render_card_png", new=_render))
        if mode == "rollback":
            from core.card_transaction import recover_game

            recover_game(gp)
        elif mode == "offline":
            with _offline_render(jp, png, gp.game_id, "new") as (_, tmp):
                tmp.write_bytes(b"new-png")
        else:
            render_and_commit_character(None, None, _data("new"), "new-md", jp, md, png,
                                        runtime_paths=gp, game_id=gp.game_id)
    raise AssertionError(f"未到达中断点 {mode} {point}")


class CardTransactionTests(unittest.TestCase):
    def fixture(self, root, existing=True):
        gp = RuntimePaths.from_data_dir(root).for_game("zzz")
        gp.ensure_dirs()
        if existing:
            png, md, jp = _paths(gp)
            png.write_bytes(b"old-png")
            md.write_bytes(b"old-md")
            jp.write_bytes(json.dumps(_data("old"), ensure_ascii=False).encode())
        return gp

    def worker(self, gp, mode, point=""):
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "--worker", mode, point],
            cwd=gp.root_data_dir, env={**os.environ, "GAME_CARD_DATA_DIR": str(gp.root_data_dir)},
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0 if mode == "read" else CRASH, result.stdout + result.stderr)
        return result.stdout

    def assert_recovered(self, gp, expected):
        # 独立进程必须先从公开读入口拿到一致快照，不能靠后面的主动恢复修正结果。
        from core.card_transaction import recover_game
        from core.renderer import _file_revision

        journal = gp.cards_dir / ".card-transaction" / "state.json"
        self.assertTrue(journal.is_file())
        data = _values(expected)[2] or {}
        meta = data.get("meta", {})
        snapshot = json.loads(self.worker(gp, "read"))
        self.assertEqual(_raw(gp), expected)
        revisions = [_file_revision(path) for path in _paths(gp)]
        image, _, profile = revisions
        self.assertEqual(snapshot[:2], [list(r) if r else None for r in (image, profile)])
        self.assertEqual(snapshot[2:], [meta.get("catalog_update_at", ""), meta.get("fetched_at", ""), data])
        self.assertFalse(journal.exists())
        self.assertFalse(list(journal.parent.glob("*.before")))
        self.assertFalse(list(gp.cards_dir.glob("*.tmp.png")))

        recover_game(gp)
        self.assertEqual(_raw(gp), expected)
        self.assertEqual([_file_revision(path) for path in _paths(gp)], revisions)

    def test_online_commit_recovers_existing_or_first_install_at_each_boundary(self):
        new = (b"new-png", b"new-md", _data("new"))
        for existing in (False, True):
            for point, count in (("before-png", 0), (".png", 1), (".md", 2), (".json", 3), ("committed", 3)):
                with self.subTest(existing=existing, point=point), tempfile.TemporaryDirectory() as root:
                    gp = self.fixture(root, existing)
                    old = _raw(gp)
                    self.worker(gp, "online", point)
                    interrupted = _raw(gp)
                    self.assertEqual(_values(interrupted), new[:count] + _values(old)[count:])
                    self.assert_recovered(gp, interrupted if point == "committed" else old)

    def test_rollback_can_resume_after_first_file_is_restored(self):
        with tempfile.TemporaryDirectory() as root:
            gp = self.fixture(root)
            old = _raw(gp)
            self.worker(gp, "online", ".json")
            self.worker(gp, "rollback")
            self.assertEqual(sum(a == b for a, b in zip(_raw(gp), old)), 1)
            self.assert_recovered(gp, old)

    def test_offline_render_recovers_png_and_template_hash_together(self):
        for point in (".png", ".json", "committed"):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as root:
                gp = self.fixture(root)
                old = _raw(gp)
                self.worker(gp, "offline", point)
                interrupted = _raw(gp)
                data = _data("old")
                if point != ".png":
                    data["meta"]["template_hash"] = "new"
                self.assertEqual(_values(interrupted), (b"new-png", old[1], data))
                self.assert_recovered(gp, interrupted if point == "committed" else old)

    def test_killing_active_writer_unblocks_waiting_reader_and_restores_old_card(self):
        from core.sync_result import SyncSnapshot

        with tempfile.TemporaryDirectory() as root, ThreadPoolExecutor(max_workers=2) as pool:
            gp = self.fixture(root)
            old = _raw(gp)
            started = threading.Event()

            def read():
                started.set()
                return SyncSnapshot.read(gp, NAME)

            with subprocess.Popen(
                [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "--worker", "hold", ""],
                cwd=root, env={**os.environ, "GAME_CARD_DATA_DIR": root},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            ) as writer:
                try:
                    signal = pool.submit(writer.stdout.readline).result(timeout=10)
                    self.assertEqual(signal.strip(), "md-replaced")
                    self.assertEqual(_raw(gp), (b"new-png", b"new-md", old[2]))
                    reading = pool.submit(read)
                    self.assertTrue(started.wait(timeout=3))
                    with self.assertRaises(FutureTimeout):
                        reading.result(timeout=0.15)
                finally:
                    if writer.poll() is None:
                        writer.kill()
                    writer.wait(timeout=5)
                snapshot, data = reading.result(timeout=5)
            self.assertEqual((snapshot.catalog, data), ("old", _data("old")))
            self.assertEqual(_raw(gp), old)
            self.assertFalse((gp.cards_dir / ".card-transaction" / "state.json").exists())

    def test_commit_rejects_swapped_or_duplicate_document_paths(self):
        with tempfile.TemporaryDirectory() as root, patch("core.renderer.render_card_png", new=_render):
            gp = self.fixture(root)
            png, md, jp = _paths(gp)
            old = _raw(gp)
            for profile, document in ((md, jp), (jp, jp)):
                with self.subTest(profile=profile.suffix, document=document.suffix):
                    with self.assertRaises(ValueError):
                        render_and_commit_character(None, None, _data("new"), "new-md", profile, document, png,
                                                    runtime_paths=gp, game_id=gp.game_id)
                    self.assertEqual(_raw(gp), old)

    def test_runtime_png_requires_its_own_profile_even_without_hash_update(self):
        with tempfile.TemporaryDirectory() as root:
            gp = self.fixture(root)
            png, _, jp = _paths(gp)
            old = _raw(gp)
            external = gp.root_data_dir / jp.name
            external.write_bytes(jp.read_bytes())
            other = gp.cards_dir / "另一角色.png"
            other.write_bytes(b"other-png")
            cases = [(jp, other), (external, png), (jp, gp.cards_dir / ".." / "cards" / other.name)]
            if (gp.data_dir / "CARDS").is_dir():
                cases.append((jp, gp.data_dir / "CARDS" / other.name))
            for source, target in cases:
                with self.subTest(target=target.relative_to(gp.data_dir)):
                    with self.assertRaises(ValueError):
                        with _offline_render(source, target, gp.game_id, "old") as (_, tmp):
                            tmp.write_bytes(b"new-png")
                    self.assertEqual(_raw(gp), old)
                    self.assertEqual(other.read_bytes(), b"other-png")

    def test_export_cannot_mark_the_runtime_png_as_refreshed(self):
        with tempfile.TemporaryDirectory() as root:
            gp = self.fixture(root)
            _, _, jp = _paths(gp)
            old = _raw(gp)
            export = gp.root_data_dir / "导出.png"
            with _offline_render(jp, export, gp.game_id, "new") as (_, tmp):
                tmp.write_bytes(b"export")
            self.assertEqual(export.read_bytes(), b"export")
            self.assertEqual(_raw(gp), old)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        _worker(*sys.argv[2:])
    else:
        unittest.main()
