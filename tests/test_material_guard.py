"""库存写入等待真实文件锁时，旧清单不能越过计划、档案或编号的变更。"""
from __future__ import annotations

import asyncio
import os
import threading
from contextlib import asynccontextmanager
from unittest.mock import patch

from core import CatalogEntry
from core.atlas import catalog_rows
from core.saved_plans import PlanStore
from core.storage import file_lock
from tests.test_materials import WW, profile, query, store_card
from tests.test_personal_lineups import PersonalCommandCase


class InventoryPageGuard(PersonalCommandCase):
    def setUp(self):
        super().setUp()
        self.scope = ("g", "p")
        self.inventory = self.plugin._materials.inventory
        self.other = PlanStore(self.plugin.paths)
        self.other.save(self.scope, "主队", query("ww 安娜 长离 突破 0-2 2-4"))
        self.other.save(self.scope, "副队", query("ww 长离 突破 3-5"))
        for name in ("长离", "安娜"):
            store_card(self.plugin.paths, profile(name))

    @asynccontextmanager
    async def waiting(self, command="备齐 本页", method="mark_ready"):
        locked, entered, release = threading.Event(), threading.Event(), threading.Event()

        def holder():
            with file_lock(self.inventory.folder / ".lock"):
                locked.set()
                release.wait(10)

        write = getattr(self.inventory, method)

        def notify(*args, **kwargs):
            entered.set()
            return write(*args, **kwargs)

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(await asyncio.to_thread(locked.wait, 3))
            with patch.object(self.inventory, method, side_effect=notify):
                work = asyncio.create_task(self.cmd(command))
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                yield work
        finally:
            release.set()
            await asyncio.to_thread(thread.join, 3)
            self.assertFalse(thread.is_alive())

    async def test_combination_deleted_during_wait_cannot_register_old_total(self):
        self.assertIn("需 31", await self.cmd("合算 主队 副队"))
        async with self.waiting() as work:
            self.assertIn("已删除", await asyncio.wait_for(self.cmd("删除计划 副队"), timeout=3))
        self.assertIn("没有「副队」", await work)
        self.assertEqual({}, self.inventory.read(self.scope))
        self.assertIn("需 15", await self.cmd("计划 主队"))
        self.assertIn("登记", await self.cmd("备齐 1"))
        self.assertEqual({"贝币": 15}, self.inventory.read(self.scope)[WW])

    async def test_clear_waits_for_first_registration_before_reporting_empty(self):
        self.assertIn("需 15", await self.cmd("计划 主队"))
        writing, clearing, release = threading.Event(), threading.Event(), threading.Event()
        save, clear = self.inventory._save, self.inventory.clear

        def delay_save(*args, **kwargs):
            writing.set()
            release.wait(10)
            return save(*args, **kwargs)

        def notify_clear(*args, **kwargs):
            clearing.set()
            return clear(*args, **kwargs)

        with patch.object(self.inventory, "_save", side_effect=delay_save), \
                patch.object(self.inventory, "clear", side_effect=notify_clear):
            try:
                edit = asyncio.create_task(self.cmd("备齐 1"))
                self.assertTrue(await asyncio.to_thread(writing.wait, 3))
                reset = asyncio.create_task(self.cmd("清空库存 全部"))
                self.assertTrue(await asyncio.to_thread(clearing.wait, 3))
            finally:
                release.set()
            self.assertIn("登记", await edit)
            self.assertIn("共 1 种", await reset)
        self.assertEqual({}, self.inventory.read(self.scope))

    async def test_another_instance_changes_single_or_combined_target(self):
        for action in ("计划 主队", "合算 主队 副队"):
            with self.subTest(action=action):
                self.assertIn("贝币", await self.cmd(action))
                async with self.waiting("库存 1=22 2=8", "set_amounts") as work:
                    self.other.save(self.scope, "主队", query("ww 长离 技能"), overwrite=True)
                self.assertIn("已更新", await work)
                self.assertEqual({}, self.inventory.read(self.scope))
                self.other.save(self.scope, "主队", query("ww 安娜 长离 突破 0-2 2-4"), overwrite=True)

    async def test_changed_menu_profile_or_preview_cancels_entire_batch(self):
        for change in ("menu", "profile", "preview"):
            with self.subTest(change=change):
                self.assertIn("贝币", await self.cmd("材料 ww 长离"))
                async with self.waiting() as work:
                    if change == "menu":
                        self.assertIn("贝币", await self.cmd("材料 ww 安娜"))
                    elif change == "profile":
                        path = self.plugin.paths.for_game(WW).chars_dir / "长离.json"
                        before = path.stat()
                        updated = profile()
                        updated["materials"]["skill_upgrade"][0]["count"] = 200
                        store_card(self.plugin.paths, updated)
                        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                        self.assertEqual(path.stat().st_size, before.st_size)
                    else:
                        self.plugin._atlas_catalog[WW] = catalog_rows([CatalogEntry("1", "长离", is_preview=True)])
                self.assertIn("预告" if change == "preview" else "变动", await work)
                self.assertEqual({}, self.inventory.read(self.scope))
