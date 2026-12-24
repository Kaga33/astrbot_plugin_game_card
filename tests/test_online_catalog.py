"""独立 API 与 CLI 只用模拟目录和临时角色，验证查询门控与同角色去重。"""

import asyncio
import io
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr
from unittest.mock import patch

import api_server
import cli
from core import CatalogEntry, RuntimePaths, get_adapter
from core.renderer import get_template_hash
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _load_main_module


class ChatCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_first_query_does_not_drop_other_waiters_or_restart_probe(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paths = RuntimePaths.from_data_dir(tmp.name)
        module, saved = _load_main_module(paths.data_dir, "main_catalog_probe")
        self.addCleanup(_restore_modules, saved)
        plugin = module.GameCardPlugin(_FakeContext(), config={"enable_auto_sync": False})
        self.addAsyncCleanup(plugin.terminate)
        loop = asyncio.get_running_loop()
        started, resume = asyncio.Event(), threading.Event()

        def fetch(**kwargs):
            loop.call_soon_threadsafe(started.set)
            if not resume.wait(timeout=5):
                raise TimeoutError()
            return [CatalogEntry("1", "星见雅", raw={"prydwen_slug": "ice-agent"})]

        with patch.object(plugin._get_adapter("zzz"), "probe_catalog", side_effect=fetch) as probe:
            try:
                first = asyncio.create_task(plugin._lookup_catalog_entry_match("zzz", "雅"))
                await asyncio.wait_for(started.wait(), timeout=3)
                second = asyncio.create_task(plugin._lookup_catalog_entry_match("zzz", "ice-agent"))
                await asyncio.sleep(0)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                third = asyncio.create_task(plugin._lookup_catalog_entry_match("zzz", "星见雅"))
                await asyncio.sleep(0)
            finally:
                resume.set()
            self.assertEqual(await asyncio.gather(second, third), [("星见雅", [])] * 2)
            self.assertFalse(plugin._catalog_probe_inflight)
            self.assertEqual(await plugin._lookup_catalog_entry_match("zzz", "雅"), ("星见雅", []))
            probe.assert_called_once()


class OnlineCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = RuntimePaths.from_data_dir(tmp.name)
        self.game = get_adapter("zzz")
        self.entry = CatalogEntry("1", "星见雅", raw={"prydwen_slug": "ice-agent"})
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.probe = stack.enter_context(patch.object(self.game, "probe_catalog", return_value=[self.entry]))
        self.sync = stack.enter_context(patch.object(self.game, "sync_all", side_effect=self.write))
        self.cooldowns = stack.enter_context(patch.object(api_server, "_LAST_ONLINE_SYNC_AT", {}))
        stack.enter_context(patch.object(api_server, "_CATALOG_CACHE", api_server.CatalogCache()))
        self.clock = stack.enter_context(patch("time.monotonic", return_value=10.0))

    def write(self, *, chars, data_dir, **kwargs):
        gp = RuntimePaths.from_data_dir(data_dir).for_game(self.game.game_id)
        gp.ensure_dirs()
        name, = chars
        card = {"character": {"name": name, "element": "冰"}, "meta": {
            "template_hash": get_template_hash(self.game.get_template_path()), "fetched_at": str(self.sync.call_count),
            "profile_checked_at": int(time.time()),
        }}
        (gp.chars_dir / f"{name}.json").write_text(json.dumps(card), encoding="utf-8")
        (gp.cards_dir / f"{name}.png").write_bytes(f"image-{self.sync.call_count}".encode())
        return {"total": 1, "updated": 1}

    def request(self, query, **kwargs):
        opts = dict(allow_online_sync=True, runtime_paths=self.root, sync_cooldown_seconds=30)
        return api_server.dispatch_api_request("/card?game=zzz&name=" + query, **{**opts, **kwargs})

    def test_aliases_prefix_slug_and_force_share_one_cooldown_after_failure(self):
        self.sync.side_effect = OSError("upstream")
        self.assertEqual(self.request("星见")[0], 500)
        for name in ("雅", "课长", "星见雅", "miyabi", "ice-agent"):
            status, _, _, headers = self.request(name + "&sync=1")
            self.assertEqual(status, 429)
            self.assertEqual(headers.get("Retry-After"), "30")
        self.assertEqual(len(self.cooldowns), 1)
        self.sync.assert_called_once()
        self.assertEqual(self.sync.call_args.kwargs["chars"], ["星见雅"])
        self.clock.return_value += 31
        self.sync.side_effect = self.write
        self.assertEqual(self.request("ice-agent")[2], b"image-2")
        self.assertEqual(self.request("雅")[2], b"image-2")
        self.assertEqual(self.request("星见雅&sync=1")[0], 429)
        self.assertEqual(self.sync.call_count, 2)
        self.probe.assert_called_once()

    def test_noise_offline_ambiguous_and_refresh_do_not_claim_quota(self):
        for text in ("攻略", "什么", "星见雅&refresh=1"):
            self.assertEqual(self.request(text)[0], 404)
        self.assertEqual(self.request("星见雅", allow_online_sync=False)[0], 404)
        self.assertEqual(self.request("星见雅&sync=1", allow_online_sync=False)[0], 403)
        self.probe.assert_not_called()
        self.probe.return_value = [self.entry, CatalogEntry("2", "星见甲")]
        self.assertEqual(self.request("星见")[0], 400)
        self.assertEqual(self.request("不存在")[0], 404)
        self.assertFalse(self.cooldowns)
        self.sync.assert_not_called()

    def test_catalog_only_alias_reuses_cached_card_without_reserving_another_sync(self):
        for query in ("ice-agent", "ice-agent", "雅"):
            self.assertEqual(self.request(query)[2], b"image-1")
        self.clock.return_value += 31
        self.assertEqual(self.request("ice-agent")[2], b"image-1")
        self.assertEqual(self.request("雅&sync=1")[2], b"image-2")
        gp = self.root.for_game("zzz")
        jp = gp.chars_dir / "星见雅.json"
        data = json.loads(jp.read_text(encoding="utf-8"))
        data["meta"]["template_hash"] = "old"
        jp.write_text(json.dumps(data), encoding="utf-8")
        with patch("core.games.base.render_single_json") as draw:
            self.assertEqual(self.request("ice-agent")[0], 200)
            draw.assert_called_once()
            self.assertEqual(draw.call_args.args[0], jp)
        self.assertEqual(self.sync.call_count, 2)
        self.probe.assert_called_once()

    def test_local_prefix_does_not_claim_quota_when_force_is_ambiguous_in_catalog(self):
        gp = self.root.for_game("zzz")
        gp.ensure_dirs()
        (gp.cards_dir / "星见雅.png").write_bytes(b"old")
        self.probe.return_value = [self.entry, CatalogEntry("2", "星见甲")]
        self.assertEqual(self.request("星见&sync=1")[0], 400)
        self.assertEqual(self.request("星见雅&sync=1")[0], 200)
        self.sync.assert_called_once()

    def test_catalog_identity_conflict_invalidates_previous_hits(self):
        self.assertEqual(self.request("未收录")[0], 404)
        self.clock.return_value += 61
        self.probe.return_value = [self.entry, CatalogEntry("1", "混淆")]
        self.assertEqual(self.request("未收录")[0], 400)
        self.assertEqual(self.request("雅")[0], 400)
        self.assertFalse(self.cooldowns)
        self.sync.assert_not_called()
        self.assertEqual(self.probe.call_count, 3)

    def test_adapter_rejecting_a_duplicate_id_also_invalidates_previous_hits(self):
        self.assertEqual(self.request("未收录")[0], 404)
        self.clock.return_value += 61
        self.probe.side_effect = RuntimeError("目录包含冲突的名称或 ID")
        self.assertEqual(self.request("未收录")[0], 500)
        self.assertEqual(self.request("雅")[0], 500)
        self.assertFalse(self.cooldowns)
        self.sync.assert_not_called()

    def test_miss_refreshes_before_positive_ttl_and_is_scoped_to_instance(self):
        self.assertEqual(self.request("未收录甲")[0], 404)
        self.clock.return_value += 59
        self.assertEqual(self.request("未收录乙")[0], 404)
        self.probe.assert_called_once()
        self.clock.return_value += 2
        self.probe.return_value = [self.entry, CatalogEntry("2", "未收录乙")]
        self.assertEqual(self.request("未收录乙")[0], 200)
        self.assertEqual(self.probe.call_count, 2)
        self.clock.return_value += 599
        self.assertEqual(self.request("雅")[0], 200)
        self.assertEqual(self.probe.call_count, 2)
        second = RuntimePaths.from_data_dir(self.root.data_dir / "other")
        self.assertEqual(self.request("雅", runtime_paths=second)[0], 200)
        self.assertEqual(self.request("未收录丙", proxy="http://localhost:8081")[0], 404)
        self.assertEqual(self.probe.call_count, 4)
        self.clock.return_value += 31
        self.assertEqual(self.request("雅&sync=1")[0], 200)
        self.assertEqual(self.probe.call_count, 5)

    def test_inflight_probes_are_shared_even_when_sync_cooldown_is_disabled(self):
        ready = threading.Barrier(6)
        entered, resume = threading.Event(), threading.Event()

        def slow_probe(**kwargs):
            entered.set()
            self.assertTrue(resume.wait(timeout=5))
            return [self.entry]

        def query(n):
            ready.wait(timeout=5)
            return self.request("未收录" + str(n), sync_cooldown_seconds=0)[0]

        self.probe.side_effect = slow_probe
        with ThreadPoolExecutor(max_workers=6) as pool:
            requests = [pool.submit(query, i) for i in range(6)]
            try:
                self.assertTrue(entered.wait(timeout=5))
            finally:
                resume.set()
            self.assertEqual([r.result(timeout=5) for r in requests], [404] * 6)
        self.probe.assert_called_once()
        self.sync.assert_not_called()

    def test_unusable_catalog_is_never_cached_or_reused_for_sync(self):
        self.probe.side_effect = [OSError("offline"), [], [self.entry, CatalogEntry("1", "混淆")], [self.entry]]
        for status in (500, 404, 400, 200):
            self.assertEqual(self.request("雅")[0], status)
        self.assertEqual(self.probe.call_count, 4)
        self.sync.assert_called_once()

    def test_cli_slug_and_single_probe_error(self):
        data = str(self.root.data_dir)
        self.assertEqual(cli.main(["--game", "zzz", "--data-dir", data, "ice-agent"]), 0)
        self.sync.assert_called_once()
        self.probe.side_effect = RuntimeError("临时离线")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli.main(["--game", "zzz", "--data-dir", data, "--probe"]), 1)
        self.assertEqual(err.getvalue().strip(), "[ERROR] zzz: 临时离线")
