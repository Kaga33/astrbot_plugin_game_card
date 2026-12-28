"""本地速查、资料门控和离线图片缓存。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import get_adapter
from core.games.base import CardDeliveryHeld
from core.quick_card import quick_html, render_quick, summarize
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _load_main_module, _StopTrackingEvent


class QuickQueries(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mod, saved = _load_main_module(Path(tmp.name), "quick_query")
        self.addCleanup(_restore_modules, saved)
        self.plugin = self.mod.GameCardPlugin(_FakeContext(), config={"enable_auto_sync": False})
        self.gp = self.plugin.paths.for_game("wuthering_waves")
        self.gp.ensure_dirs()
        self.file = self.gp.chars_dir / "长离.json"
        self.data = {
            "character": {"name": "长离", "element": "热熔"},
            "weapons": {"items": [{"name": "测试迅刀"}]},
            "skills": {"rotation": "测试手法"},
            "meta": {"game_id": "wuthering_waves", "fetched_at": "2026-01-21T18:00:00"},
        }
        self.save()

    def save(self):
        self.file.write_text(json.dumps(self.data), encoding="utf-8")

    async def query(self, text):
        event = _StopTrackingEvent(umo="group:1", message_str=text)
        handler = self.plugin.cmd_yituliu_alias if text.startswith("/一图流") else self.plugin.on_card_direct_query
        with patch.object(self.plugin, "_search_catalogs", side_effect=AssertionError):
            replies = [r async for r in handler(event)]
        self.assertTrue(event.stop_calls)
        self.assertEqual(len(replies), 1)
        return replies[0][1]

    async def test_status_and_modules(self):
        state = await self.query("/card status 鸣潮 长离")
        self.assertIn("资料待补齐", state)
        self.assertIn("声骸", state)
        self.assertIn("采集 2026-01-21", state)
        self.assertIn("测试迅刀", await self.query("/一图流 长离 配装"))
        self.assertIn("测试手法", await self.query("/card 长离 手法"))
        self.assertNotIn("测试迅刀", await self.query("/card 长离 手法"))
        self.assertIn("先查完整卡", await self.query("/card 未缓存 文字"))

    async def test_degraded_render_and_old_profile(self):
        with patch.object(self.mod, "render_quick", side_effect=RuntimeError):
            self.assertIn("测试迅刀", await self.query("/card 长离 简"))
        self.data["meta"]["source_detail_url"] = "old"
        self.data["character"]["rarity"] = 5
        self.save()
        self.assertNotIn("测试迅刀", await self.query("/card 长离 配装"))
        self.assertIn("待复核", await self.query("/card 长离 状态"))

    async def test_identity_index_and_delivery_guards(self):
        self.data["character"]["name"] = "其他人"
        self.save()
        self.assertIn("身份不符", await self.query("/card 长离 文字"))
        self.data = {"character": {"name": "长离"}}
        self.save()
        self.assertIn("姓名索引", await self.query("/card 长离 状态"))
        adapter = self.plugin._get_adapter("wuthering_waves")
        with patch.object(adapter, "check_card_delivery", side_effect=CardDeliveryHeld("等待复核")):
            self.assertIn("等待复核", await self.query("/card 长离 简"))

    async def test_changed_during_render(self):
        def changed(*args):
            self.data["weapons"] = {}
            self.save()
            return self.gp.cards_dir / "test.png"
        with patch.object(self.mod, "render_quick", side_effect=changed):
            self.assertIn("资料已更新", await self.query("/card 长离 简"))

    def test_html_escaped_and_cache_by_content(self):
        adapter = get_adapter("wuthering_waves")
        self.data["weapons"]["items"][0]["name"] = "<script>alert(1)</script>"
        html = quick_html(summarize(adapter, self.data, "简"), adapter.game_id)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        with patch("core.quick_card.render_panel", side_effect=lambda h, p: p.write_bytes(b"png")) as draw:
            cache = self.gp.data_dir / "quick"
            first = render_quick(html, cache)
            self.assertEqual(first, render_quick(html, cache))
            self.assertNotEqual(first, render_quick(html + " ", cache))
            self.assertEqual(draw.call_count, 2)

    def test_equipment_fields_for_zzz_and_endfield(self):
        for gid, weapon, sets, expected in [
            ("zzz", "w_engines", {"drive_discs": {"four_pc": [{"name": "测试四件套"}],
                                                 "two_pc": [{"name": "测试两件套"}]}}, "测试两件套"),
            ("endfield", "weapons", {"gear": {"sets": [{"name": "测试装备"}]}}, "测试装备"),
        ]:
            with self.subTest(game=gid):
                data = {"character": {"name": "样例"}, weapon: {"items": [{"name": "武器样例"}]}, **sets}
                result = summarize(get_adapter(gid), data, "配装").text()
                self.assertIn(expected, result)
                self.assertIn("武器样例", result)

    async def test_filter_in_bot(self):
        self.data["teams"] = {"items": [
            {"members": [{"name": "长离"}, {"name": "甲队友"}]},
            {"members": [{"name": "长离"}, {"name": "乙队友"}]},
        ]}
        self.save()
        result = await self.query("/card 配队 鸣潮 长离 缺甲队友")
        self.assertIn("乙队友", result)
        self.assertNotIn("甲队友", result)
