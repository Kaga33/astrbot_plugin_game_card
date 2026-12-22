"""用隔离的订阅与巡检文件复现多会话推送、失败重试和插件重载。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import CatalogEntry, UpdateScheduler
from tests.test_phase4_scheduler import _FakeAdapter, _FakeContext, _FakeEvent, _noop_sleep, _restore_modules
from tests.test_phase7_reliability import _load_main_module


class _DeliveryContext(_FakeContext):
    def __init__(self):
        super().__init__()
        self.attempts = []
        self.rejected = set()

    async def send_message(self, umo, chain):
        self.attempts.append(umo)
        if umo in self.rejected:
            return False
        await super().send_message(umo, chain)


class TestPushDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.module, saved = _load_main_module(Path(tmp.name) / "data", "game_card_delivery")
        self.addCleanup(_restore_modules, saved)
        self.ctx = _DeliveryContext()
        self.entry = CatalogEntry("prydwen:laevatain", "莱万汀")
        self.adapter = _FakeAdapter("endfield", "终末地", catalog=[CatalogEntry("10", "佩丽卡")])
        self.load_plugin()
        state = self.plugin.push_state
        state.seed_baseline("endfield", self.adapter.catalog)
        self.adapter.catalog.append(self.entry)
        state.diff_catalog("endfield", self.adapter.catalog)
        gp = self.plugin.paths.for_game("endfield")
        gp.ensure_dirs()
        (gp.chars_dir / "莱万汀.json").write_text('{"character":{"name":"莱万汀"}}', encoding="utf-8")
        (gp.cards_dir / "莱万汀.png").write_bytes(b"TEST-PNG")
        self.assertEqual(state.record_sync_outcome("endfield", self.entry, ready=True), "ready")

    def load_plugin(self):
        # 只复用模拟平台的发信记录。两个存储均由插件从磁盘重建。
        self.plugin = self.module.GameCardPlugin(self.ctx, config={"enable_auto_sync": False})

    def subscribe(self, *sessions):
        for umo in sessions:
            self.plugin.sub_store.subscribe(umo, ["endfield"])

    async def status(self, umo):
        event = _FakeEvent(umo=umo, message_str="/card subs")
        replies = [text async for _, text in self.plugin.card_subs(event)]
        return replies[0]

    async def patrol(self):
        scheduler = UpdateScheduler(
            runtime_paths=self.plugin.paths, push_state=self.plugin.push_state, adapters=[self.adapter],
        )
        with mock.patch.object(self.module.asyncio, "sleep", _noop_sleep):
            result = await self.plugin.run_patrol_once(scheduler=scheduler)
        self.assertFalse(result["report"].game_reports[0].error)
        return result["pushed"]

    def assert_no_success(self):
        self.assertFalse(self.ctx.sent)
        state = self.plugin.push_state
        self.assertEqual(state.get_game_summary("endfield")["counts"]["pushed"], 0)
        self.assertFalse(state.get_pending_ready_items("endfield"))

    async def test_only_failed_session_retries_after_reload_and_id_change(self):
        self.subscribe("group:a", "group:b")
        self.ctx.fail_umos.add("group:b")
        self.assertEqual(await self.patrol(), 1)
        self.assertEqual([umo for umo, _ in self.ctx.sent], ["group:a"])
        self.load_plugin()
        self.subscribe("group:late")
        self.adapter.catalog[-1] = CatalogEntry("11", self.entry.name)
        self.ctx.fail_umos.clear()
        self.assertEqual(await self.patrol(), 1)
        self.assertEqual(await self.patrol(), 0)
        self.assertCountEqual(self.ctx.attempts, ["group:a", "group:b", "group:b"])
        self.assertEqual([umo for umo, _ in self.ctx.sent], ["group:a", "group:b"])
        for _, chain in self.ctx.sent:
            self.assertIn(self.entry.name, chain.texts[0])
            self.assertEqual(Path(chain.images[0]).name, "莱万汀.png")

    async def test_false_return_retries_like_exception(self):
        self.subscribe("group:a", "private:b")
        self.ctx.rejected.add("private:b")
        self.assertEqual(await self.patrol(), 1)
        self.ctx.rejected.clear()
        self.assertEqual(await self.patrol(), 1)
        self.assertEqual([umo for umo, _ in self.ctx.sent], ["group:a", "private:b"])
        self.assertFalse(self.plugin.push_state.get_pending_ready_items("endfield"))

    async def test_exhausted_attempts_survive_reload_without_false_success(self):
        self.subscribe("group:a")
        self.ctx.fail_umos.add("group:a")
        for _ in range(3):
            self.assertEqual(await self.patrol(), 0)
            self.load_plugin()
        self.ctx.fail_umos.clear()
        self.assertEqual(await self.patrol(), 0)
        self.assertEqual(self.ctx.attempts, ["group:a"] * 3)
        self.assert_no_success()

    async def test_no_subscription_skips_without_replaying_to_late_subscriber(self):
        self.assertEqual(await self.patrol(), 0)
        self.load_plugin()
        self.subscribe("group:late")
        self.assertEqual(await self.patrol(), 0)
        self.assertFalse(self.ctx.attempts)
        self.assert_no_success()

    async def test_disabled_push_skips_without_replaying_when_enabled(self):
        self.subscribe("group:a")
        self.plugin.enable_push = False
        self.assertEqual(await self.patrol(), 0)
        self.load_plugin()
        self.assertTrue(self.plugin.enable_push)
        self.assertIn("已跳过 1", await self.status("group:a"))
        self.assertEqual(await self.patrol(), 0)
        self.assertFalse(self.ctx.attempts)
        self.assert_no_success()

    async def test_subs_reports_this_session_only_through_partial_failure(self):
        self.subscribe("group:a", "group:b")
        self.ctx.fail_umos.add("group:b")
        self.assertEqual(await self.patrol(), 1)
        self.assertIn("已发送 1｜待发送 0", await self.status("group:a"))
        self.assertIn("已发送 0｜待发送 1", await self.status("group:b"))
        self.assertNotIn("本次订阅", await self.status("group:outside"))
        self.assertEqual(await self.patrol(), 0)
        self.assertEqual(await self.patrol(), 0)
        self.load_plugin()
        self.assertIn("失败停止 0", await self.status("group:a"))
        self.assertIn("失败停止 1", await self.status("group:b"))
        self.assertCountEqual(self.ctx.attempts, ["group:a"] + ["group:b"] * 3)
        self.assertFalse(self.plugin.push_state.get_pending_ready_items("endfield"))

    async def test_unsubscribe_during_broadcast_cancels_unsent_recipient(self):
        self.subscribe("group:a", "group:b")
        send = self.ctx.send_message

        async def unsubscribe_other(umo, chain):
            await send(umo, chain)
            other = "group:b" if umo == "group:a" else "group:a"
            self.plugin.sub_store.unsubscribe(other, ["endfield"])

        with mock.patch.object(self.ctx, "send_message", unsubscribe_other):
            self.assertEqual(await self.patrol(), 1)
        self.assertEqual(len(self.ctx.attempts), 1)
        self.assertFalse(self.plugin.push_state.get_pending_ready_items("endfield"))

    async def test_unsubscribed_target_does_not_transfer_retry_to_new_subscriber(self):
        self.subscribe("group:a")
        self.ctx.fail_umos.add("group:a")
        self.assertEqual(await self.patrol(), 0)
        self.plugin.sub_store.unsubscribe("group:a", ["endfield"])
        # 同一个群先退订再重新订阅，也不应接收前一次订阅留下的重试。
        self.subscribe("group:b", "group:a")
        self.ctx.fail_umos.clear()
        self.assertEqual(await self.patrol(), 0)
        self.assertEqual(self.ctx.attempts, ["group:a"])
        self.assert_no_success()

    async def test_legacy_subscriptions_keep_retries_across_unrelated_changes(self):
        sessions = {"group:a": {"games": ["endfield"]}, "group:b": {"games": ["endfield", "zzz"]}}
        self.plugin.paths.subscriptions_path.write_text(
            json.dumps({"version": 1, "sessions": sessions}), encoding="utf-8",
        )
        self.load_plugin()
        self.ctx.fail_umos.add("group:b")
        self.assertEqual(await self.patrol(), 1)
        self.plugin.sub_store.subscribe("group:a", ["zzz"])
        self.plugin.sub_store.unsubscribe("group:b", ["zzz"])
        self.load_plugin()
        self.ctx.fail_umos.clear()
        self.assertEqual(await self.patrol(), 1)
        self.assertEqual([umo for umo, _ in self.ctx.sent], ["group:a", "group:b"])

    async def test_interrupted_broadcast_persists_first_success(self):
        self.subscribe("group:a", "group:b")
        send = self.ctx.send_message

        async def interrupt_second_send(umo, chain):
            if self.ctx.sent:
                raise asyncio.CancelledError()
            return await send(umo, chain)

        with mock.patch.object(self.ctx, "send_message", interrupt_second_send):
            with self.assertRaises(asyncio.CancelledError):
                await self.patrol()
        self.assertEqual(len(self.ctx.sent), 1)
        self.load_plugin()
        self.assertEqual(await self.patrol(), 1)
        self.assertCountEqual([umo for umo, _ in self.ctx.sent], ["group:a", "group:b"])

    async def test_repeated_item_and_parallel_dispatch_only_send_once(self):
        self.subscribe("group:a")
        scheduler = UpdateScheduler(
            runtime_paths=self.plugin.paths, push_state=self.plugin.push_state, adapters=[self.adapter],
        )
        item, = scheduler.run_game_cycle(self.adapter).ready_items
        with mock.patch.object(self.module.asyncio, "sleep", _noop_sleep):
            counts = await asyncio.gather(
                self.plugin._push_ready_items([item, item]), self.plugin._push_ready_items([item]),
            )
        self.assertEqual(sum(counts), 1)
        self.assertEqual(self.ctx.attempts, ["group:a"])

    async def test_legacy_ready_honors_previous_failed_rounds(self):
        self.subscribe("group:a")
        store = self.plugin.push_state
        records = store.reload()["games"]["endfield"]["entries"]
        records[self.entry.entry_id]["push_fail_count"] = 2
        store.save()
        self.load_plugin()
        self.ctx.fail_umos.add("group:a")
        self.assertEqual(await self.patrol(), 0)
        self.assertEqual(await self.patrol(), 0)
        self.assertEqual(self.ctx.attempts, ["group:a"])
        self.assertIn("失败停止 1", await self.status("group:a"))
