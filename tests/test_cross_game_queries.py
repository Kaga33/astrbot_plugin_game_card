"""显式查卡在各游戏内外都必须消歧。"""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import CatalogEntry
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _load_main_module, _StopTrackingEvent


class CrossGameQueries(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mod, saved = _load_main_module(Path(tmp.name), "cross_game_queries")
        self.addCleanup(_restore_modules, saved)
        self.plugin = mod.GameCardPlugin(_FakeContext(), config={
            "enabled_games": ["zzz", "nte"], "enable_auto_sync": False, "enable_on_demand_sync": True,
        })

    def add(self, game, *names):
        gp = self.plugin.paths.for_game(game)
        gp.ensure_dirs()
        for name in names:
            (gp.cards_dir / (name + ".png")).write_bytes(b"png")

    async def query(self, text="星河"):
        event = _StopTrackingEvent(umo="group:1", message_str="/card " + text)
        replies = [r async for r in self.plugin.on_card_direct_query(event)]
        self.assertTrue(event.stop_calls)
        self.assertEqual(len(replies), 1)
        return replies[0]

    async def test_local_mixed_ambiguity_and_exact_priority(self):
        self.add("zzz", "星河甲")
        self.add("nte", "星河乙", "星河丙")
        kind, text = await self.query()
        self.assertEqual(kind, "plain")
        for name in ("绝区零 星河甲", "异环 星河乙", "异环 星河丙"):
            self.assertIn("/card " + name, text)
        self.assertFalse(self.plugin.multi_resolver.resolve_any_game("星河", self.plugin.paths))
        _, prompt = await self.query("星河 简")
        self.assertIn("/card 异环 星河乙 简", prompt)
        _, prompt = await self.query("配队 星河 缺早雾")
        self.assertIn("/card 配队 绝区零 星河甲 缺早雾", prompt)
        self.add("zzz", "星河")
        self.assertEqual((await self.query())[0], "image")

    async def test_catalog_mixed_ambiguity_and_exact_priority(self):
        def probe(gid, *names):
            adapter = self.plugin._get_adapter(gid)
            mocked = patch.object(adapter, "probe_catalog_for_runtime",
                                  return_value=[CatalogEntry(str(i), n) for i, n in enumerate(names)])
            mocked.start()
            self.addCleanup(mocked.stop)
        probe("zzz", "星河甲")
        probe("nte", "星河乙", "星河丙")
        kind, text = await self.query()
        self.assertEqual(kind, "plain")
        self.assertIn("星河甲", text)
        self.assertIn("星河乙", text)
        self.plugin._catalog_name_cache.clear()
        probe("zzz", "星河")
        self.assertEqual(await self.plugin._search_catalogs("星河"), ([("zzz", "星河")], {}, []))

    async def test_partial_timeout_never_selects_one_result(self):
        self.plugin._catalog_query_timeout = .1
        both_started = asyncio.Event()

        async def lookup(gid, query, **kwargs):
            if gid == "nte":
                both_started.set()
                await asyncio.Event().wait()
            await both_started.wait()
            return self.plugin.multi_resolver.get_resolver(gid).match_candidates(query, ["星河甲"])

        with patch.object(self.plugin, "_catalog_match", side_effect=lookup):
            kind, text = await self.query()
        self.assertEqual(kind, "plain")
        self.assertIn("暂时不可用", text)
        self.assertIn("/card 绝区零 星河甲", text)
