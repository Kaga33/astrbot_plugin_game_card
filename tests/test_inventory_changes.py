"""库存增减、单次撤销与平台重复投递。仅访问临时测试目录。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from core import RuntimePaths
from core.choices import ATLAS_TTL
from core.inventory import Delta, InventoryStore, parse_updates
from core.materials import MaterialError
from tests.test_materials import WW, profile, store_card
from tests.test_personal_lineups import PersonalCommandCase


class ChangeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.store = InventoryStore(self.paths)
        self.scope = ("test-group", "test-user")

    def test_decimal_units_separators_and_ambiguous_names(self):
        names = ("贝币", "声核", "素材")
        for text in ("1+=15000 2-=3 3=9", "贝币＋＝1.5万，声核－＝3、素材＝9",
                     "1+=15,000,02-=0.0003万，3=9"):
            self.assertEqual(parse_updates(text, names), {"贝币": Delta(15000), "声核": Delta(-3), "素材": 9})
        for text in ("1-=-1", "1+=0", "1-=0", "1+=1 01=9", "贝币=9 贝币+=5", "1+=0.00005万", "2+=3.5",
                     "1+ =2", "1+=1,2", "1++=4", "1=+2", "声核-=1e9", "1+=" + "0" * 1024):
            with self.subTest(text=text), self.assertRaises(MaterialError):
                parse_updates(text, names)
        self.assertEqual(parse_updates("素材+=1", ("素材+",)), {"素材+": 1})
        with self.assertRaisesRegex(MaterialError, "歧义"):
            parse_updates("素材+=1", ("素材+", "素材"))

    def test_underflow_or_overflow_fails_every_item_and_preserves_undo(self):
        self.store.set_amounts(self.scope, WW, {"贝币": 20, "素材": 2})
        self.store.edit(self.scope, WW, {"贝币": Delta(5), "素材": 7})
        original = self.store._path(self.scope).read_bytes()
        for invalid in (Delta(-8), Delta(10**12), Delta(0), Delta(True), Delta("5"), -10, True, 1.0):
            with self.subTest(invalid=invalid), self.assertRaises(MaterialError):
                self.store.edit(self.scope, WW, {"贝币": Delta(-1), "素材": invalid})
            self.assertEqual(self.store._path(self.scope).read_bytes(), original)
        self.assertFalse(self.store.edit(self.scope, WW, {"贝币": 25}))
        self.assertEqual(self.store.undo(self.scope), (WW, {"贝币": (25, 20), "素材": (7, 2)}))
        self.assertEqual(self.store.read(self.scope), {WW: {"贝币": 20, "素材": 2}})
        with self.assertRaisesRegex(MaterialError, "没有可撤销"):
            self.store.undo(self.scope)

    def test_concurrent_writes_and_repeated_delivery_apply_once(self):
        def add(i):
            try:
                self.store.edit(self.scope, WW, {"贝币": Delta(1)}, message_id=f"delivery-{i}")
            except MaterialError as exc:
                self.assertIn("重复投递", str(exc))
                return 0
            return 1

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(add, [1, 1, 1, 2, 2, 1])), 2)
            self.assertEqual(sum(pool.map(add, range(3, 25))), 22)
        self.assertEqual(self.store.read(self.scope), {WW: {"贝币": 24}})
        self.assertEqual(self.store.undo(self.scope)[1], {"贝币": (24, 23)})
        self.assertEqual(add(1), 0)
        raw = self.store._path(self.scope).read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw), {"format": 1, "games": {WW: {"贝币": 23}}})
        self.assertNotIn("delivery-", raw)
        self.assertNotIn(self.scope[0], raw)

    def test_repeated_initial_clear_does_not_delete_later_inventory(self):
        self.assertFalse(self.store.folder.exists())
        self.assertEqual(self.store.clear(self.scope, None, message_id="clear"), 0)
        self.store.edit(self.scope, WW, {"贝币": 2000}, message_id="add")
        with self.assertRaisesRegex(MaterialError, "重复投递"):
            self.store.clear(self.scope, None, message_id="clear")
        self.assertEqual(self.store.read(self.scope)[WW], {"贝币": 2000})
        self.assertEqual(self.store.undo(self.scope), (WW, {"贝币": (2000, 0)}))

    def test_clear_and_expiry_remove_undo_even_if_previous_action_removed_last_item(self):
        self.store.edit(self.scope, WW, {"贝币": 4})
        self.store.edit(self.scope, WW, {"贝币": Delta(-4)})
        self.assertFalse(self.store._path(self.scope).exists())
        self.assertEqual(self.store.undo(self.scope)[1], {"贝币": (0, 4)})
        self.store.edit(self.scope, WW, {"贝币": 0})
        self.assertEqual(self.store.clear(self.scope, None), 0)
        with self.assertRaises(MaterialError):
            self.store.undo(self.scope)
        self.assertFalse(self.store.read(self.scope))
        self.store.mark_ready(self.scope, WW, {"贝币": 9}, message_id="r")
        with patch("core.inventory.time.monotonic", return_value=time.monotonic() + ATLAS_TTL + 1):
            with self.assertRaisesRegex(MaterialError, "2 分钟"):
                self.store.undo(self.scope)
            self.assertFalse(self.store._seen)
            self.assertFalse(self.store._last)
        self.assertEqual(self.store.read(self.scope)[WW]["贝币"], 9)

    def test_latest_external_write_is_not_overwritten_even_if_same_amount_returns(self):
        other = InventoryStore(self.paths)
        self.store.set_amounts(self.scope, WW, {"贝币": 9})
        self.store.edit(self.scope, WW, {"贝币": Delta(-2)})
        with self.assertRaises(MaterialError):
            other.undo(self.scope)
        other.set_amounts(self.scope, WW, {"贝币": 1})
        other.set_amounts(self.scope, WW, {"贝币": 7})
        with self.assertRaisesRegex(MaterialError, "已变动"):
            self.store.undo(self.scope)
        self.assertEqual(self.store.read(self.scope)[WW]["贝币"], 7)

    def test_failed_write_does_not_mark_event_seen_or_use_up_undo(self):
        self.store.set_amounts(self.scope, WW, {"贝币": 12})
        with patch("core.user_records.durable_write_text", side_effect=OSError), self.assertRaises(OSError):
            self.store.edit(self.scope, WW, {"贝币": Delta(-2)}, message_id="e")
        self.assertEqual(self.store.read(self.scope)[WW]["贝币"], 12)
        self.store.edit(self.scope, WW, {"贝币": Delta(-2)}, message_id="e")
        with patch("core.user_records.durable_write_text", side_effect=OSError), self.assertRaises(OSError):
            self.store.undo(self.scope, message_id="u")
        self.assertEqual(self.store.read(self.scope)[WW]["贝币"], 10)
        self.store.undo(self.scope, message_id="u")
        self.assertEqual(self.store.read(self.scope)[WW]["贝币"], 12)


class ChangeCommands(PersonalCommandCase):
    def seed(self):
        return store_card(self.plugin.paths, profile(extra=14))

    async def test_named_or_numbered_mixed_batch_scope_and_duplicate_message(self):
        self.seed()
        await self.cmd("材料 ww 长离 突破 0-3")
        await self.cmd("库存 贝币=3万 2=4")
        applied = await self.cmd("库存 1-=0.5万 素材+=3", message_id=42, alias=True)
        self.assertIn("贝币 30,000→25,000", applied)
        self.assertIn("素材 4→7", applied)
        self.assertIn("/card 撤销库存", applied)
        self.assertIn("重复投递", await self.cmd("库存 1-=0.5万 素材+=3", message_id="42"))
        self.assertIn("本次未修改", await self.cmd("库存 1=1 素材-=8"))
        self.assertIn("有 25,000", await self.cmd("明细 1"))
        for opts in ({"sender": "q"}, {"group": "g2"}):
            self.assertIn("没有可撤销", await self.cmd("撤销库存", **opts))
            await self.cmd("材料 ww 长离 突破", **opts)
            self.assertIn("0→2", await self.cmd("库存 1+=2", message_id=42, **opts))
        self.assertIn("发送者", await self.cmd("撤销库存", sender=""))
        self.assertIn("直接发送", await self.cmd("撤销库存 全部"))
        self.assertIn("贝币 25,000→30,000", await self.cmd("撤销库存", alias=True, message_id=43))
        self.assertIn("素材　4", await self.cmd("库存"))
        self.assertIn("没有可撤销", await self.cmd("撤销库存"))
        self.assertIn("已更新", await self.cmd("库存 素材+=1", message_id=44))
        self.assertIn("重复投递", await self.cmd("撤销库存", message_id=43))
        self.assertIn("素材　5", await self.cmd("库存"))
        self.assertIn("重复投递", await self.cmd("库存 1-=0.5万 素材+=3", message_id=42))

    async def test_ready_can_be_undone_after_refresh_and_clear_is_final(self):
        self.seed()
        await self.cmd("材料 ww 长离 突破 0-3")
        await self.cmd("库存 1=1")
        self.assertIn("0/3", await self.cmd("进度"))
        self.assertIn("/card 撤销库存", await self.cmd("备齐 本页", message_id="a"))
        self.assertIn("1/3", await self.cmd("刷新"))
        self.assertIn("已撤销", await self.cmd("撤销库存"))
        self.assertIn("0/3", await self.cmd("刷新"))
        self.assertIn("重复投递", await self.cmd("备齐 本页", message_id="a"))
        self.assertIn("已更新", await self.cmd("库存 1+=2", message_id="b"))
        self.assertIn("共 2 种", await self.cmd("清空库存 鸣潮", message_id="c"))
        self.assertIn("没有可撤销", await self.cmd("撤销库存"))
        await self.cmd("材料 ww 长离")
        self.assertIn("已更新", await self.cmd("库存 1+=3"))
        self.assertIn("重复投递", await self.cmd("清空库存 鸣潮", message_id="c"))
        self.assertIn("贝币　3", await self.cmd("库存"))

    async def test_page_changes_stale_file_and_latest_game(self):
        path = self.seed()
        store_card(self.plugin.paths, profile("妮夏", gid="nte"))
        self.assertIn("过期", await self.cmd("库存 1+=2"))
        await self.cmd("材料 ww 长离 第2页")
        self.assertIn("材料11 0→2", await self.cmd("库存 1+=2"))
        self.assertIn("材料11 2→7", await self.cmd("库存 1+=5"))
        path.unlink()
        self.assertIn("变动", await self.cmd("库存 1-=1"))
        await self.cmd("材料 nte 妮夏")
        self.assertIn("已更新", await self.cmd("库存 2=8"))
        self.assertIn("《异环》", await self.cmd("撤销库存"))
        self.assertIn("没有可撤销", await self.cmd("撤销库存"))
        self.assertIn("材料11　7", await self.cmd("库存 鸣潮"))
        self.assertIn("暂无", await self.cmd("库存 异环"))
