"""库存重投、提交边界及跨进程撤销。数据和修订标记仅写入独立临时目录。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from core import RuntimePaths
from core.choices import ATLAS_TTL
from core.inventory import Delta, InventoryStore
from core.materials import MaterialError
from tests.test_materials import WW, profile, store_card
from tests.test_personal_lineups import PersonalCommandCase


class InventoryRevisions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.store = InventoryStore(self.paths)
        self.other = InventoryStore(self.paths)
        self.scope = ("test-group", "test-user")

    def empty_inventory(self):
        self.store.edit(self.scope, WW, {"贝币": 200})
        result = self.store.edit(self.scope, WW, {"贝币": Delta(-200)})
        self.assertTrue(result.can_undo)
        self.assertFalse(self.store._path(self.scope).exists())
        return self.store.folder / ".undo" / self.store._path(self.scope).stem

    def test_rejected_events_expire_independently_without_extending_on_replay(self):
        now = time.monotonic()
        with patch("core.inventory.time.monotonic", return_value=now):
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda _: self.store.reject(self.scope, "event"), range(16)))
            self.assertEqual(len(self.store._seen), 1)
            self.assertFalse(self.store.folder.exists())
        with patch("core.inventory.time.monotonic", return_value=now + ATLAS_TTL - 1):
            self.store.reject(self.scope, "event")
            with self.assertRaisesRegex(MaterialError, "重复投递"):
                self.store.edit(self.scope, WW, {"贝币": Delta(1)}, message_id="event")
            for scope in (("other", self.scope[1]), (self.scope[0], "other")):
                self.store.edit(scope, WW, {"贝币": Delta(1)}, message_id="event")
        with patch("core.inventory.time.monotonic", return_value=now + ATLAS_TTL):
            changes = self.store.edit(self.scope, WW, {"贝币": Delta(1)}, message_id="event")
            self.assertEqual(changes, {"贝币": (0, 1)})

    def test_guard_rejection_keeps_original_undo_and_cannot_be_replayed(self):
        @contextmanager
        def invalid():
            if self.store.read(self.scope):
                raise MaterialError("来源已变更")
            yield

        self.store.set_amounts(self.scope, WW, {"贝币": 100})
        with self.assertRaisesRegex(MaterialError, "来源已变更"):
            self.store.mark_ready(self.scope, WW, {"贝币": 200}, guard=invalid(), message_id="ready")
        with self.assertRaisesRegex(MaterialError, "重复投递"):
            self.store.mark_ready(self.scope, WW, {"贝币": 200}, message_id="ready")
        self.assertEqual(self.store.undo(self.scope)[1], {"贝币": (100, 0)})

    def test_rejection_while_guard_is_waiting_is_observed_before_commit(self):
        @contextmanager
        def late_rejection():
            self.store.reject(self.scope, "old")
            yield

        with self.assertRaisesRegex(MaterialError, "重复投递"):
            self.store.edit(self.scope, WW, {"贝币": Delta(1)}, message_id="old", guard=late_rejection())
        self.assertFalse(self.store.read(self.scope))

    def test_written_inventory_is_not_reapplied_if_directory_sync_fails(self):
        self.store.set_amounts(self.scope, WW, {"贝币": 20})
        with patch("core.storage.sync_directory", side_effect=OSError), self.assertRaisesRegex(MaterialError, "已写入"):
            self.store.edit(self.scope, WW, {"贝币": Delta(3)}, message_id="plus")
        with self.assertRaisesRegex(MaterialError, "重复投递"):
            self.store.edit(self.scope, WW, {"贝币": Delta(3)}, message_id="plus")
        self.assertEqual(self.store.read(self.scope)[WW], {"贝币": 23})
        with self.assertRaisesRegex(MaterialError, "没有可撤销"):
            self.store.undo(self.scope)
        with patch("core.user_records.sync_directory", side_effect=OSError), self.assertRaisesRegex(MaterialError, "已写入"):
            self.store.clear(self.scope, None, message_id="clear")
        self.store.set_amounts(self.scope, WW, {"贝币": 10})
        with self.assertRaisesRegex(MaterialError, "重复投递"):
            self.store.clear(self.scope, None, message_id="clear")
        self.assertEqual(self.store.read(self.scope)[WW], {"贝币": 10})

    def test_replace_and_readback_both_blocked_leave_prior_undo_and_message_retryable(self):
        self.store.set_amounts(self.scope, WW, {"贝币": 18})
        with patch("core.storage.os.replace", side_effect=PermissionError("文件被占用")), \
                patch.object(self.store, "_read", side_effect=[{WW: {"贝币": 18}}, PermissionError()]), \
                self.assertRaises(PermissionError):
            self.store.edit(self.scope, WW, {"贝币": Delta(8)}, message_id="busy")
        self.assertEqual(self.store.read(self.scope)[WW], {"贝币": 18})
        self.assertEqual(self.store.undo(self.scope)[1], {"贝币": (18, 0)})
        self.assertEqual(self.store.edit(self.scope, WW, {"贝币": Delta(8)}, message_id="busy"), {"贝币": (0, 8)})

    def test_rejected_undo_on_stale_revision_cannot_undo_next_edit(self):
        self.store.set_amounts(self.scope, WW, {"贝币": 20})
        self.other.set_amounts(self.scope, WW, {"贝币": 30})
        with self.assertRaisesRegex(MaterialError, "已变动"):
            self.store.undo(self.scope, message_id="old")
        self.store.set_amounts(self.scope, WW, {"贝币": 40})
        with self.assertRaisesRegex(MaterialError, "重复投递"):
            self.store.undo(self.scope, message_id="old")
        self.assertEqual(self.store.undo(self.scope)[1], {"贝币": (40, 30)})

    def test_empty_revision_cannot_survive_clear_redelete_or_undo_from_another_instance(self):
        for action in ("empty-clear", "clear", "redelete", "undo"):
            with self.subTest(action=action):
                marker = self.empty_inventory()
                before = marker.read_bytes()
                self.assertEqual(len(before), 16)
                if action == "empty-clear":
                    self.assertEqual(self.other.clear(self.scope, WW), 0)
                else:
                    self.other.set_amounts(self.scope, WW, {"贝币": 15})
                    self.assertFalse(marker.exists())
                    if action == "clear":
                        self.assertEqual(self.other.clear(self.scope, None), 1)
                    elif action == "undo":
                        self.other.undo(self.scope)
                    else:
                        self.other.set_amounts(self.scope, WW, {"贝币": 0})
                        self.assertNotEqual(marker.read_bytes(), before)
                with self.assertRaisesRegex(MaterialError, "已变动"):
                    self.store.undo(self.scope)
                self.assertEqual(self.store.read(self.scope), {})
                if action == "redelete":
                    self.assertEqual(self.other.undo(self.scope)[1], {"贝币": (0, 15)})
                self.assertFalse(marker.exists())

    def test_other_process_clear_invalidates_an_empty_revision(self):
        self.empty_inventory()
        program = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from core import RuntimePaths
from core.inventory import InventoryStore
store = InventoryStore(RuntimePaths.from_data_dir(sys.argv[1]))
scope = tuple(sys.argv[2:4])
store.set_amounts(scope, sys.argv[4], {"贝币": 15})
store.clear(scope, None)
"""
        subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", program,
                        str(self.paths.data_dir), *self.scope, WW],
                       cwd=Path(__file__).resolve().parents[1], timeout=30, check=True)
        with self.assertRaisesRegex(MaterialError, "已变动"):
            self.store.undo(self.scope)
        self.assertFalse(self.store.read(self.scope))

    def test_precommit_failure_preserves_empty_revision_and_allows_retry(self):
        marker = self.empty_inventory()
        before = marker.read_bytes()
        with patch("core.user_records.durable_write_text", side_effect=OSError), self.assertRaises(OSError):
            self.other.edit(self.scope, WW, {"贝币": Delta(1)}, message_id="retry")
        self.assertEqual(marker.read_bytes(), before)
        self.assertEqual(self.store.undo(self.scope)[1], {"贝币": (0, 200)})
        self.assertFalse(marker.exists())
        self.other.edit(self.scope, WW, {"贝币": Delta(1)}, message_id="retry")
        self.assertEqual(self.other.read(self.scope)[WW], {"贝币": 201})

    def test_other_game_clear_refreshes_revision_only_after_success(self):
        self.store.set_amounts(self.scope, WW, {"贝币": 10})
        with patch("core.user_records.durable_write_text", side_effect=OSError), self.assertRaises(OSError):
            self.other.clear(self.scope, "nte", message_id="clear")
        self.assertEqual(self.store.undo(self.scope)[1], {"贝币": (10, 0)})
        self.store.set_amounts(self.scope, WW, {"贝币": 20})
        self.assertEqual(self.other.clear(self.scope, "nte", message_id="clear"), 0)
        self.assertEqual(self.store.read(self.scope)[WW], {"贝币": 20})
        with self.assertRaisesRegex(MaterialError, "已变动"):
            self.store.undo(self.scope)

    def test_failed_revision_capture_disables_undo_but_not_deduplication(self):
        self.store.set_amounts(self.scope, WW, {"贝币": 9})
        with patch.object(self.store._empty, "issue", side_effect=OSError):
            result = self.store.edit(self.scope, WW, {"贝币": Delta(-9)}, message_id="zero")
        self.assertFalse(result.can_undo)
        with self.assertRaisesRegex(MaterialError, "没有可撤销"):
            self.store.undo(self.scope)
        self.store.set_amounts(self.scope, WW, {"贝币": 20})
        with self.assertRaisesRegex(MaterialError, "重复投递"):
            self.store.edit(self.scope, WW, {"贝币": Delta(-9)}, message_id="zero")
        self.assertEqual(self.store.read(self.scope)[WW], {"贝币": 20})

    def test_sweep_discards_only_expired_markers_and_does_not_follow_a_redirected_directory(self):
        marker = self.empty_inventory()
        outside = marker.parent / "other.txt"
        outside.write_text("leave alone", encoding="utf-8")
        old = time.time() - ATLAS_TTL - 5
        for file in (marker, outside):
            os.utime(file, (old, old))
        with patch("core.inventory_revisions.resolved_runtime_path", return_value=self.paths.data_dir):
            self.other._empty.sweep(time.monotonic())
            self.assertTrue(marker.exists())
            with self.assertRaises(OSError):
                self.other.clear(self.scope, None)
        self.assertTrue(marker.exists())
        InventoryStore(self.paths).clear(("another", "scope"), None)
        self.assertFalse(marker.exists())
        self.assertTrue(outside.exists())
        with self.assertRaisesRegex(MaterialError, "已变动"):
            self.store.undo(self.scope)


class InventoryReplays(PersonalCommandCase):
    async def test_rejected_number_cannot_target_a_page_opened_after_delivery(self):
        store_card(self.plugin.paths, profile())
        for sender, action in (("one", "库存 1+=10"), ("two", "备齐 1")):
            with self.subTest(action=action):
                self.assertIn("过期", await self.cmd(action, sender=sender, message_id="early"))
                self.assertIn("贝币", await self.cmd("材料 ww 长离 突破 0-3", sender=sender))
                self.assertIn("重复投递", await self.cmd(action, sender=sender, message_id="early"))
                self.assertIn("暂无", await self.cmd("库存", sender=sender))

    async def test_entry_retries_io_failure_before_commit_once(self):
        store_card(self.plugin.paths, profile())
        await self.cmd("材料 ww 长离 突破 0-3")
        with patch("core.user_records.durable_write_text", side_effect=OSError):
            self.assertIn("读写失败", await self.cmd("库存 1+=8", message_id="retry"))
        self.assertIn("0→8", await self.cmd("库存 1+=8", message_id="retry"))
        self.assertIn("重复投递", await self.cmd("库存 1+=8", message_id="retry"))
        self.assertIn("贝币　8", await self.cmd("库存"))

    async def test_rejected_undo_and_deduction_cannot_change_a_later_balance(self):
        store_card(self.plugin.paths, profile())
        for sender, action, reason in (("one", "撤销库存", "没有可撤销"), ("two", "库存 1-=100", "不足以扣除")):
            await self.cmd("材料 ww 长离 突破 0-3", sender=sender)
            self.assertIn(reason, await self.cmd(action, sender=sender, message_id="old"))
            await self.cmd("库存 1+=200", sender=sender, message_id="new")
            self.assertIn("重复投递", await self.cmd(action, sender=sender, message_id="old"))
            self.assertIn("贝币　200", await self.cmd("库存", sender=sender))

    async def test_unreadable_postcommit_revision_has_no_undo_hint_and_never_doubles(self):
        store_card(self.plugin.paths, profile())
        for sender, action in (("one", "库存 1+=200"), ("two", "备齐 1")):
            await self.cmd("材料 ww 长离 突破 0-3", sender=sender)
            with patch("core.inventory._file_revision", side_effect=OSError):
                first = await self.cmd(action, sender=sender, message_id="done")
            self.assertIn("未能保留撤销记录", first)
            self.assertNotIn("/card 撤销库存", first)
            self.assertNotIn("读写失败", first)
            self.assertIn("重复投递", await self.cmd(action, sender=sender, message_id="done"))
            self.assertIn("没有可撤销", await self.cmd("撤销库存", sender=sender))
            self.assertIn("贝币　200" if sender == "one" else "贝币　7", await self.cmd("库存", sender=sender))
