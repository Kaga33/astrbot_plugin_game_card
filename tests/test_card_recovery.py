"""提交中断后的入口行为和不可信恢复现场。均在临时实例中验证。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from api_server import dispatch_api_request
from cli import main as cli_main
from core import AliasResolver, CatalogEntry, RuntimePaths, UpdateScheduler, get_adapter
from core import card_transaction as tx
from core.renderer import get_template_hash
from core.storage import durable_write_text
from core.sync_result import SyncSnapshot
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _StopTrackingEvent, _load_main_module


class RecoveryEntryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = RuntimePaths.from_data_dir(directory.name)
        self.gp = self.root.for_game("zzz")
        self.gp.ensure_dirs()
        self.game = get_adapter("zzz")
        self.name = "合成角色"
        self.png = self.gp.cards_dir / f"{self.name}.png"
        self.md = self.gp.kb_docs_dir / f"{self.name}.md"
        self.jp = self.gp.chars_dir / f"{self.name}.json"
        self.log = self.gp.cards_dir / ".card-transaction" / "state.json"
        self.profile = {
            "character": {"name": self.name, "element": "冰"},
            "meta": {"game_id": "zzz", "template_hash": get_template_hash(self.game.get_template_path()),
                     "fetched_at": "2026-01-01", "catalog_update_at": "one"},
        }
        self.jp.write_text(json.dumps(self.profile), encoding="utf-8")
        self.md.write_bytes(b"old-md")
        self.png.write_bytes(b"old-png")

    def plugin(self):
        module, saved = _load_main_module(self.root.data_dir, "main_recovery_test")
        self.addCleanup(_restore_modules, saved)
        return module.GameCardPlugin(_FakeContext(), config={
            "enabled_games": ["zzz", "nte"], "enable_auto_sync": False,
            "enable_on_demand_sync": False, "enable_push": True,
        })

    def interrupt(self):
        # 跳过本进程的异常回退以保留现场。真实 os._exit 覆盖在 test_card_transactions。
        tmp = self.png.with_name(f".{uuid4().hex}.tmp.png")
        tmp.write_bytes(b"new-png")
        with tx.card_guard(self.gp), patch.object(tx, "_recover_locked"), self.assertRaises(InterruptedError):
            with tx.pending_card(self.gp, self.png, tmp, {self.md: "new-md", self.jp: "{}"}):
                os.replace(tmp, self.png)
                durable_write_text(self.md, "new-md")
                raise InterruptedError()
        self.assertTrue(self.log.exists())
        self.assertEqual(self.png.read_bytes(), b"new-png")

    def api(self, path="/card?game=zzz&name=合成角色"):
        return dispatch_api_request(path, runtime_paths=self.root, allow_online_sync=False)

    def test_startup_aliases_and_api_all_recover_before_reading(self):
        self.interrupt()
        self.plugin()
        self.assertEqual(self.png.read_bytes(), b"old-png")
        self.interrupt()
        self.assertEqual(AliasResolver.list_available_chars(self.gp.chars_dir), [self.name])
        self.assertEqual(self.md.read_bytes(), b"old-md")
        self.interrupt()
        status, _, body, _ = self.api()
        self.assertEqual((status, body), (200, b"old-png"))
        self.assertFalse(self.log.exists())

    def test_still_running_plugin_recovers_on_query_and_before_push(self):
        plugin = self.plugin()

        async def query():
            event = _StopTrackingEvent(umo="group:sim", message_str="/card 绝区零 合成角色")
            return [response async for response in plugin.on_card_direct_query(event)]

        self.interrupt()
        self.assertEqual(asyncio.run(query()), [("image", str(self.png))])
        self.assertEqual(self.png.read_bytes(), b"old-png")
        scheduler = UpdateScheduler(runtime_paths=self.root, push_state=plugin.push_state)
        plugin.sub_store.subscribe("group:sim", ["zzz"])
        plugin.push_state.record_sync_outcome("zzz", CatalogEntry("1", self.name, update_at="one"), ready=True)
        with patch.object(self.game, "block_incomplete_push", return_value=False):
            item = scheduler._build_ready_item_from_disk(self.game, "1", self.name, require_ready=False)
        self.assertIsNotNone(item)
        self.interrupt()
        with patch("asyncio.sleep", return_value=None):
            self.assertEqual(asyncio.run(plugin._push_ready_items([item])), 1)
        self.assertEqual(self.png.read_bytes(), b"old-png")
        self.assertEqual(self.md.read_bytes(), b"old-md")
        self.assertEqual(len(plugin.context.sent), 1)

    def test_missing_backup_external_edit_and_corruption_never_partially_restore(self):
        self.interrupt()
        backup = self.log.parent / "md.before"
        backup.unlink()
        with self.assertRaises(tx.CardRecoveryError):
            tx.recover_game(self.gp)
        self.assertEqual(self.png.read_bytes(), b"new-png")
        backup.write_bytes(b"truncated")
        self.assertEqual(self.api()[0], 503)
        self.assertEqual(self.png.read_bytes(), b"new-png")
        backup.write_bytes(b"old-md")
        self.md.write_bytes(b"manual")
        with self.assertRaises(tx.CardRecoveryError):
            self.game.cached_card_state(self.gp, self.png)
        self.assertEqual((self.png.read_bytes(), self.md.read_bytes()), (b"new-png", b"manual"))
        self.assertTrue(self.log.exists())
        self.md.write_bytes(b"new-md")
        self.assertEqual(self.api()[2], b"old-png")

    def test_corrupt_journal_returns_controlled_error_and_does_not_block_other_games(self):
        self.interrupt()
        self.log.write_bytes(b'{"state":')
        for path in ("/health", "/games", "/characters?game=zzz", "/card?game=zzz&name=合成角色"):
            status, _, body, headers = self.api(path)
            self.assertEqual(status, 503)
            self.assertIn("恢复", json.loads(body)["error"])
            self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.api("/characters?game=nte")[0], 200)
        for command in ("--list", "--sync"):
            with patch("sys.stderr", new_callable=io.StringIO) as errors, \
                    patch.object(self.game, "probe_catalog", side_effect=AssertionError("不可发起请求")):
                self.assertEqual(cli_main(["--game", "zzz", "--data-dir", str(self.root.data_dir), command]), 1)
                self.assertIn("事务日志损坏", errors.getvalue())
        self.assertEqual(self.log.read_bytes(), b'{"state":')
        backup, = self.log.parent.glob("state.json.corrupt-*")
        self.assertEqual(backup.read_bytes(), self.log.read_bytes())
        self.assertEqual(self.png.read_bytes(), b"new-png")

    def test_writing_either_marker_can_fail_without_leaving_a_mixed_set(self):
        original = self.jp.read_bytes()
        save = tx._save
        for stop_at in ("prepared", "committed"):
            def fail(path, state):
                if state["status"] == stop_at:
                    raise OSError("模拟磁盘空间不足")
                save(path, state)

            tmp = self.png.with_name(f".{uuid4().hex}.tmp.png")
            tmp.write_bytes(b"new-png")
            with self.subTest(stop_at=stop_at), tx.card_guard(self.gp), \
                    patch.object(tx, "_save", side_effect=fail), self.assertRaisesRegex(OSError, "空间不足"):
                with tx.pending_card(self.gp, self.png, tmp, {self.md: "new-md", self.jp: "{}"}):
                    os.replace(tmp, self.png)
                    durable_write_text(self.md, "new-md")
                    durable_write_text(self.jp, "{}")
            tmp.unlink(missing_ok=True)
            self.assertEqual((self.png.read_bytes(), self.md.read_bytes(), self.jp.read_bytes()),
                             (b"old-png", b"old-md", original))
            self.assertFalse(self.log.exists())
            self.assertFalse(list(self.log.parent.glob("*.before")))

    def test_journal_cannot_select_another_game_or_an_arbitrary_path(self):
        self.interrupt()
        outside = self.root.data_dir / "outside.png"
        outside.write_bytes(b"preserve")
        record = json.loads(self.log.read_bytes())
        for field, value in (("stem", "../outside"), ("stem", r"..\outside"), ("temporary", str(outside)),
                             ("game_id", "nte"), ("status", "unexpected"), ("after", {"foo": "0" * 64})):
            with self.subTest(field=field), self.assertRaises(tx.CardRecoveryError):
                tx._save(self.log, {**record["state"], field: value})
                SyncSnapshot.read(self.gp, self.name)
        record["state"]["status"] = "committed"  # 有效 JSON 但校验值不符
        self.log.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(self.api()[0], 503)
        self.assertEqual(outside.read_bytes(), b"preserve")
        self.assertEqual(self.png.read_bytes(), b"new-png")

    def test_reader_waits_for_writer_then_checks_the_same_version(self):
        started = threading.Event()

        def read():
            started.set()
            return self.game.load_card_image(self.gp, self.png)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with tx.card_guard(self.gp):
                # 已在写锁内，模拟写进程中途失败，下一位读者必须先恢复。
                self.interrupt()
                reader = pool.submit(read)
                self.assertTrue(started.wait(timeout=3))
                self.assertFalse(reader.done())
                self.assertEqual(self.png.read_bytes(), b"new-png")
            self.assertEqual(reader.result(timeout=5), b"old-png")
        with self.assertRaises(tx.CardRecoveryError):
            self.game.load_card_image(self.gp, self.png, source_version=("stale", "2026-01-01"))
        self.assertEqual(self.game.load_card_image(
            self.gp, self.png, source_version=("one", "2026-01-01")), b"old-png")
