"""异环国服改期的隔离、跨进程重启与复核。只使用合成公告和临时目录。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from api_server import dispatch_api_request
from core import CatalogEntry, PushStateStore, ReadyPushItem, RuntimePaths, UpdateScheduler
from core.dict_cache import load_cached_dict, save_cached_dict
from core.games.base import CardDeliveryHeld
from core.games.nte import adapter, domestic
from tests.test_nte_domestic import ARTICLE, INDEX, NEWS, NOTICE, NOW
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _StopTrackingEvent, _load_main_module

LATER = NOW + timedelta(days=2)
POSTPONED = ARTICLE.replace("12月17日版本更新后", "12月19日11:00")
OLD = domestic.released_characters(ARTICLE, NOTICE, NOW)[0]
NEW = domestic.released_characters(POSTPONED, NOTICE, LATER)[0]


def _page(article, *, url=NOTICE):
    pages = {NEWS + "index.html": INDEX.replace(NOTICE.removeprefix(NEWS), url.removeprefix(NEWS)), url: article}
    return Mock(side_effect=lambda address, **kwargs: pages[address])


def _probe_in_child(directory: str, scenario: str) -> None:
    def no_network(event, args):
        if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "urllib.Request"):
            raise AssertionError("子进程不应联网")

    sys.addaudithook(no_network)
    root = RuntimePaths.from_data_dir(directory)
    game = adapter.NteAdapter()
    catalog = [{"name": "残虹", "entry_id": "42"}]
    if scenario != "correction":
        catalog.append({"name": "妮夏", "entry_id": "315", "rarity_grade": "S"})
    article = {"correction": POSTPONED, "stale": ARTICLE, "verified": POSTPONED}.get(scenario)
    http = _page(article) if article else Mock(side_effect=TimeoutError())
    with (
        patch.object(domestic, "datetime", wraps=datetime) as clock,
        patch.object(adapter, "get_runtime_paths", side_effect=AssertionError("不得写入默认实例")),
        patch.object(adapter, "fetch_bwiki_catalog", return_value=catalog),
        patch.object(adapter, "fetch_prydwen_nte_catalog", return_value=[{"slug": "nitsa", "is_upcoming": False}]),
        patch.object(adapter, "http_get_text", http),
    ):
        clock.now.return_value = NOW + timedelta(days=1) if scenario == "correction" else LATER
        entries = game.probe_catalog_for_runtime(runtime_paths=root)
    print(json.dumps([(entry.name, entry.entry_id, entry.released_at) for entry in entries]))


class TestNteReleaseDelays(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = RuntimePaths.from_data_dir(tmp.name)
        self.paths = self.root.for_game("nte")
        self.cache = self.paths.data_dir / "cache" / "cn_releases.json"
        self.delays = self.cache.with_name("cn_release_delays.json")
        self.offline = Mock(side_effect=OSError("断网"))

    def fetch(self, http, now=LATER, *, persist=False):
        return domestic.fetch_cn_releases(http, proxy=None, timeout=1, cache=self.cache, now=now, persist=persist)

    def child(self, scenario):
        script = ("import sys; from tests.test_nte_release_delays import _probe_in_child; "
                  "_probe_in_child(*sys.argv[1:])")
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", script, str(self.root.data_dir), scenario],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_phase_one_records_delay_and_fresh_processes_require_the_corrected_board(self):
        save_cached_dict(self.cache, {"releases": [OLD]})
        initial = self.cache.read_bytes()
        held = [["残虹", "42", ""]]
        self.assertEqual(self.child("correction"), held)
        row, = load_cached_dict(self.delays)["delays"]
        self.assertEqual((row["name"], row["grade"], row["notice"], row["until"]),
                         ("妮夏", "S", NOTICE, NEW["start"]))
        self.assertEqual(self.child("offline"), held)
        self.assertEqual(self.child("stale"), held)
        active = held + [["妮夏", "315", NEW["start"]]]
        self.assertEqual(self.child("verified"), active)
        self.assertEqual(self.child("offline"), active)
        self.assertEqual(self.cache.read_bytes(), initial)
        self.assertFalse(self.paths.chars_dir.exists())
        self.assertFalse(self.paths.cards_dir.exists())

    def test_elapsed_legacy_delay_needs_identity_match_and_cannot_reappear_after_repair(self):
        save_cached_dict(self.cache, {"releases": [OLD], "history_delays": {
            OLD["name"]: {"notice": NOTICE, "until": NEW["start"]},
        }})
        initial = self.cache.read_bytes()
        game = adapter.NteAdapter()
        self.assertFalse(game.allows_card_delivery("妮夏", self.root))
        self.assertTrue(game.allows_card_delivery("残虹", self.root))
        self.assertFalse(self.delays.exists())
        self.assertFalse(self.fetch(self.offline))
        self.assertFalse(domestic.fetch_cn_releases(
            _page(POSTPONED.replace("S级", "A级")), proxy=None, timeout=1, cache=self.cache,
            now=NOW, listed={"妮夏"},
        ))
        self.assertEqual([row["grade"] for row in load_cached_dict(self.delays)["delays"]], ["S"])
        self.assertFalse(self.fetch(_page(POSTPONED.replace("S级", "A级"))))
        self.assertFalse(self.fetch(_page(ARTICLE)))
        other = NEWS + "20261218/1.html"
        self.assertEqual(self.fetch(_page(POSTPONED, url=other)), [{**NEW, "notice": other}])
        self.assertFalse(self.fetch(self.offline))
        self.assertEqual(self.fetch(_page(POSTPONED)), [NEW])
        self.assertEqual(self.fetch(self.offline), [NEW])
        self.assertEqual(self.cache.read_bytes(), initial)
        self.assertEqual(self.fetch(_page(POSTPONED), persist=True), [NEW])
        self.assertEqual(load_cached_dict(self.cache), {"releases": [NEW]})
        self.assertEqual(load_cached_dict(self.delays), {"version": 1, "delays": [], "verified": []})
        self.assertEqual(self.fetch(_page(ARTICLE), persist=True), [NEW])
        self.assertEqual(self.fetch(self.offline), [NEW])

    def test_delivery_checks_identity_and_instance_without_network_or_changes(self):
        other = RuntimePaths.from_data_dir(self.root.data_dir / "another")
        game = adapter.NteAdapter()
        save_cached_dict(self.cache, {"releases": [OLD]})
        self.assertFalse(self.fetch(_page(POSTPONED), NOW + timedelta(hours=1)))
        initial = [path.read_bytes() for path in (self.cache, self.delays)]
        with (
            patch.object(domestic, "datetime", wraps=datetime) as clock,
            patch.object(adapter, "http_get_text", side_effect=AssertionError("本地门控不得联网")),
        ):
            clock.now.return_value = LATER + timedelta(days=8)
            self.assertFalse(game.allows_card_delivery("妮夏", self.root))
            self.assertFalse(game.allows_card_delivery("妮·夏", self.root))
            self.assertTrue(game.allows_card_delivery("残虹", self.root))
            self.assertTrue(game.allows_card_delivery("妮夏", other))
            self.assertEqual([path.read_bytes() for path in (self.cache, self.delays)], initial)
            for grade, expected in (("A", False), ("S", True)):
                row = {**NEW, "grade": grade, "notice": NEWS + "20261218/1.html"}
                save_cached_dict(self.cache, {"releases": [row]})
                self.assertEqual(game.allows_card_delivery("妮夏", self.root), expected)
            save_cached_dict(self.cache, {"releases": [OLD]})
            self.assertEqual(self.fetch(_page(POSTPONED)), [NEW])
            self.assertTrue(game.allows_card_delivery("妮夏", self.root))
            clock.now.return_value = NOW
            self.assertFalse(game.allows_card_delivery("妮夏", self.root))

    def test_old_png_and_already_ready_item_wait_without_losing_retry_eligibility(self):
        self.paths.ensure_dirs()
        png = self.paths.cards_dir / "妮夏.png"
        png.write_bytes(b"locally verified image")
        role = CatalogEntry("315", "妮夏")
        state = PushStateStore(self.root.push_state_path)
        state.record_sync_outcome("nte", role, ready=True, now=NOW)
        game = adapter.NteAdapter()
        scheduler = UpdateScheduler(runtime_paths=self.root, adapters=[game], push_state=state)

        def query():
            return game.ensure_character_card("妮夏", data_dir=self.root.data_dir, allow_online_sync=False)

        def pending():
            return scheduler._collect_pending_ready(game, require_ready=False, entries=[role])

        with (
            patch.object(domestic, "datetime", wraps=datetime) as clock,
            patch.object(scheduler, "_build_ready_item_from_disk", return_value=role) as read_card,
        ):
            clock.now.return_value = LATER
            self.assertFalse(self.fetch(_page(POSTPONED), NOW))
            with self.assertRaises(CardDeliveryHeld):
                query()
            with self.assertRaises(CardDeliveryHeld):
                game.load_card_image(self.paths, png)
            self.assertEqual(pending(), [])
            read_card.assert_not_called()
            self.assertEqual(len(state.get_pending_ready_items("nte")), 1)
            self.fetch(_page(POSTPONED))
            self.assertEqual(query(), ("妮夏", png))
            self.assertEqual(game.load_card_image(self.paths, png), b"locally verified image")
            self.assertEqual(pending(), [role])

    def test_later_correction_wins_and_a_failed_write_cannot_clear_the_delay(self):
        revised = POSTPONED.replace("12月19日11:00", "12月20日11:00")
        self.assertFalse(self.fetch(_page(POSTPONED), NOW))
        self.assertFalse(self.fetch(_page(revised), NOW))
        self.assertFalse(self.fetch(_page(POSTPONED), LATER, persist=True))
        previous = self.delays.read_bytes()
        with patch.object(domestic, "durable_write_text", side_effect=OSError("模拟落盘失败")):
            with self.assertRaises(OSError):
                self.fetch(_page(revised), LATER + timedelta(days=1))
        self.assertEqual(self.delays.read_bytes(), previous)
        self.assertFalse(self.fetch(self.offline, LATER + timedelta(days=1)))

    def test_live_delay_stops_old_api_image_cached_catalog_and_remaining_recipients(self):
        module, saved = _load_main_module(self.root.data_dir, "main_delay_test")
        self.addCleanup(_restore_modules, saved)
        plugin = module.GameCardPlugin(_FakeContext(), config={
            "enabled_games": ["nte"], "enable_auto_sync": False, "enable_push": True,
            "enable_on_demand_sync": True,
        })
        self.paths.ensure_dirs()
        png = self.paths.cards_dir / "妮夏.png"
        png.write_bytes(b"old-png")
        item = ReadyPushItem("nte", "异环", "315", "妮夏", png, self.paths.chars_dir / "妮夏.json", True)
        plugin.push_state.record_sync_outcome("nte", CatalogEntry("315", "妮夏"), ready=True, now=NOW)
        for target in ("group:a", "group:b"):
            plugin.sub_store.subscribe(target, ["nte"])

        async def query():
            event = _StopTrackingEvent(umo="group:sim", message_str="/card 异环 妮夏")
            return [reply async for reply in plugin.on_card_direct_query(event)]

        with patch.object(domestic, "datetime", wraps=datetime) as clock:
            clock.now.return_value = LATER
            with patch("asyncio.sleep", side_effect=lambda _: self.fetch(_page(POSTPONED), NOW)):
                self.assertEqual(asyncio.run(plugin._push_ready_items([item])), 1)
            self.assertEqual(len(plugin.push_state.get_pending_ready_items("nte")), 1)
            status, _, body, _ = dispatch_api_request("/card?game=nte&name=妮夏", runtime_paths=self.root)
            self.assertEqual(status, 409)
            self.assertIn("复核", json.loads(body)["error"])
            self.assertEqual(png.read_bytes(), b"old-png")
            with patch.object(plugin, "_sync_single_char_subprocess") as sync, \
                    patch.object(plugin, "_lookup_catalog_entry_match", return_value=("妮夏", [])):
                self.assertIn("复核", asyncio.run(query())[0][1])
                png.unlink()
                self.assertIn("复核", asyncio.run(query())[0][1])
                sync.assert_not_called()
            png.write_bytes(b"old-png")
            self.assertEqual(self.fetch(_page(POSTPONED)), [NEW])
            with patch("asyncio.sleep", return_value=None):
                self.assertEqual(asyncio.run(plugin._push_ready_items([item])), 1)
            self.assertCountEqual([umo for umo, _ in plugin.context.sent], ["group:a", "group:b"])
            self.assertFalse(plugin.push_state.get_pending_ready_items("nte"))

    def test_server_delay_on_the_revised_day_keeps_the_explicit_corrected_time(self):
        self.assertFalse(self.fetch(_page(POSTPONED), NOW))
        delayed = f'<a href="{NEWS}20261219/1.html"><h2>延迟开服公告</h2></a>'
        self.assertFalse(self.fetch(Mock(return_value=delayed)))
        self.assertFalse(self.fetch(_page(POSTPONED), LATER + timedelta(hours=1)))
        tomorrow = LATER + timedelta(days=1)
        self.assertFalse(self.fetch(_page(ARTICLE), tomorrow))
        self.assertEqual(self.fetch(_page(POSTPONED), tomorrow), [NEW])

    def test_simultaneous_correction_and_maintenance_require_the_revised_board(self):
        delayed = f'<a href="{NEWS}20261219/1.html"><h2>延迟开服公告</h2></a>'
        pages = {NEWS + "index.html": INDEX + delayed, NOTICE: POSTPONED}
        self.assertFalse(self.fetch(Mock(side_effect=lambda url, **kwargs: pages[url]), LATER))
        self.assertFalse(self.fetch(_page(POSTPONED), LATER + timedelta(hours=1)))
        tomorrow = LATER + timedelta(days=1)
        self.assertFalse(self.fetch(_page(ARTICLE), tomorrow))
        self.assertFalse(self.fetch(self.offline, tomorrow))
        self.assertEqual(self.fetch(_page(POSTPONED), tomorrow), [NEW])

    def test_unverified_future_and_delay_are_not_sources_of_openings(self):
        before = NOW + timedelta(days=1)
        self.assertFalse(self.fetch(_page(POSTPONED), before))
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.fetch(self.offline, LATER + timedelta(days=40)))
        with patch.object(domestic, "_HISTORY", {}):
            self.assertFalse(self.fetch(_page(POSTPONED.replace("妮夏", "绘莉")), before))
            self.assertEqual(self.fetch(_page(POSTPONED)), [NEW])
            # 解除记录也不能替代官网、有效的已开放缓存或已审历史。
            self.assertFalse(self.fetch(self.offline))

    def test_broken_delay_state_is_preserved_and_old_history_waits_for_recheck(self):
        self.delays.parent.mkdir(parents=True)
        self.delays.write_bytes(b'{"delays":[')
        self.assertFalse(adapter.NteAdapter().allows_card_delivery("妮夏", self.root))
        self.assertFalse(list(self.cache.parent.glob("*.corrupt-*")))
        self.assertFalse(self.fetch(self.offline))
        backup, = self.cache.parent.glob("cn_release_delays.json.corrupt-*")
        self.assertEqual(backup.read_bytes(), b'{"delays":[')
        self.assertFalse(self.fetch(self.offline))
        self.assertEqual(self.fetch(_page(ARTICLE)), [OLD])
        self.assertFalse(self.cache.exists())

    def test_corrupt_legacy_cache_is_backed_up_before_phase_two_replaces_it(self):
        self.cache.parent.mkdir(parents=True)
        self.cache.write_bytes(b'{"releases":[')
        self.assertFalse(adapter.NteAdapter().allows_card_delivery("妮夏", self.root))
        self.assertFalse(self.fetch(self.offline))
        self.assertEqual(self.fetch(_page(ARTICLE)), [OLD])
        self.assertEqual(self.cache.read_bytes(), b'{"releases":[')
        self.assertEqual(self.fetch(_page(ARTICLE), persist=True), [OLD])
        backup, = self.cache.parent.glob("cn_releases.json.corrupt-*")
        self.assertEqual(backup.read_bytes(), b'{"releases":[')
        self.assertEqual(load_cached_dict(self.cache), {"releases": [OLD]})

    def test_two_http_probes_can_overlap_without_losing_independent_corrections(self):
        other = {**OLD, "name": "绘莉"}
        save_cached_dict(self.cache, {"releases": [OLD, other]})
        barrier = threading.Barrier(2, timeout=5)

        def probe(name, persist):
            def http(url, **kwargs):
                if url == NOTICE:
                    barrier.wait()
                    return POSTPONED.replace("妮夏", name)
                return INDEX

            self.fetch(http, NOW + timedelta(days=1), persist=persist)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(probe, "妮夏", False), pool.submit(probe, "绘莉", True)]
            for future in futures:
                future.result(timeout=10)
        self.assertEqual({r["name"] for r in load_cached_dict(self.delays)["delays"]}, {"妮夏", "绘莉"})
        self.assertFalse(self.fetch(self.offline))
        self.assertEqual(self.fetch(_page(POSTPONED), persist=True), [NEW])
        self.assertEqual([r["name"] for r in load_cached_dict(self.delays)["delays"]], ["绘莉"])

    def test_stage_two_cannot_reintroduce_a_delayed_role_from_either_catalog(self):
        self.assertFalse(self.fetch(_page(POSTPONED), NOW + timedelta(days=1)))
        game = adapter.NteAdapter()
        with (
            patch.object(domestic, "datetime", wraps=datetime) as clock,
            patch.object(adapter, "fetch_bwiki_catalog", return_value=[
                {"name": "残虹", "entry_id": "42"}, {"name": "妮夏", "entry_id": "315"},
            ]),
            patch.object(adapter, "fetch_prydwen_nte_catalog", return_value=[{"slug": "nitsa", "is_upcoming": False}]),
            patch.object(adapter, "fetch_bwiki_dictionaries", return_value=([], {})),
            patch.object(adapter, "fetch_gamekee_entry_index", return_value={}),
            patch.object(adapter, "fetch_prydwen_nte_arcs", return_value=[]),
            patch.object(adapter, "http_get_text", self.offline),
            patch.object(adapter, "create_jinja_env", side_effect=AssertionError("不得启动渲染")),
        ):
            clock.now.return_value = LATER
            stats = game.sync_all(chars=["妮夏"], data_dir=self.root.data_dir)
        self.assertEqual(stats["total"], 0)
        self.assertFalse(self.cache.exists())
