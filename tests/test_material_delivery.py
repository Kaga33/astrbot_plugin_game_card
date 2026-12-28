"""发出文字、图片、进度和明细前，最后的库存回读也可能遇到来源变动。"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

from core import CatalogEntry
from core.choices import Menu
from core.preview_state import PreviewCheck
from core.saved_plans import PlanStore
from tests.test_materials import WW, profile, query, store_card
from tests.test_personal_lineups import PersonalCommandCase


class LastInventoryRead(PersonalCommandCase):
    def setUp(self):
        super().setUp()
        self.scope = ("g", "p")
        self.service = self.plugin._materials
        self.plans = PlanStore(self.plugin.paths)
        self.plans.save(self.scope, "主队", query("ww 长离 突破 0-3"))
        self.service.inventory.set_amounts(self.scope, WW, {"贝币": 1})
        store_card(self.plugin.paths, profile())

    def hold(self):
        PreviewCheck(self.plugin.paths, WW).publish(
            [CatalogEntry("1", "长离", is_preview=True)], datetime.now(timezone.utc), query=True,
        )

    async def changed_during_read(self, command, change, *, at=2):
        read = self.service.inventory.read
        count = 0

        def changed(scope):
            nonlocal count
            count += 1
            stock = read(scope)
            if count == at:
                change()
            return stock

        with patch.object(self.service.inventory, "read", side_effect=changed), \
                patch.object(self.plugin, "_render_personal", return_value=b"stale image") as render:
            result = await self.cmd(command)
            self.assertEqual(count, at)
            if "图片" in command:
                render.assert_awaited_once()
        self.assertIsInstance(result, str)
        self.assertNotIn("贝币", result)
        return result

    async def test_preview_blocks_text_before_it_opens_a_menu(self):
        result = await self.changed_during_read("材料 ww 长离 突破 0-3", self.hold)
        self.assertIn("预告", result)
        self.assertIn("过期", await self.cmd("备齐 1"))

    async def test_preview_suppresses_rendered_progress_image(self):
        self.assertIn("预告", await self.changed_during_read("进度 主队 图片", self.hold))

    async def test_preview_suppresses_detail_on_already_open_page(self):
        self.assertIn("贝币", await self.cmd("计划 主队"))
        self.assertIn("预告", await self.changed_during_read("明细 1", self.hold, at=1))

    async def test_partial_repair_does_not_release_an_unverified_member_or_old_page(self):
        def damaged():
            self.hold()
            previous = PreviewCheck(self.plugin.paths, WW)
            previous.path.write_text("{", encoding="utf-8")
            PreviewCheck(self.plugin.paths, WW).publish(
                [CatalogEntry("2", "安娜", is_preview=False)], datetime.now(timezone.utc), query=True,
            )

        self.assertIn("贝币", await self.cmd("计划 主队"))
        self.assertIn("待核实", await self.changed_during_read("明细 1", damaged, at=1))
        self.assertIn("待核实", await self.cmd("库存 1+=2", message_id="queued"))
        PreviewCheck(self.plugin.paths, WW).publish(
            [CatalogEntry("1", "长离", is_preview=False)], datetime.now(timezone.utc), query=True,
        )
        self.assertIn("重复投递", await self.cmd("库存 1+=2", message_id="queued"))
        self.assertEqual(self.service.inventory.read(self.scope)[WW], {"贝币": 1})

    async def test_plan_replacement_during_read_discards_rendered_image(self):
        def replace_plan():
            self.plans.save(self.scope, "主队", query("ww 长离 突破 1-5"), overwrite=True)

        self.assertIn("已更新", await self.changed_during_read("计划 主队 图片", replace_plan))

    async def test_changed_document_or_menu_never_uses_old_numbers(self):
        for change in (lambda: store_card(self.plugin.paths, profile(extra=1)),
                       lambda: self.service.menus.put(self.scope, Menu(()))):
            self.assertIn("变动", await self.changed_during_read("计划 主队", change))
            self.assertIn("过期", await self.cmd("库存 1+=4"))
        self.assertEqual(self.service.inventory.read(self.scope)[WW], {"贝币": 1})

    async def test_first_registration_during_validation_invalidates_empty_snapshot(self):
        self.service.inventory.clear(self.scope, None)
        result = await self.changed_during_read(
            "计划 主队", lambda: self.service.inventory.set_amounts(self.scope, WW, {"贝币": 7}),
        )
        self.assertIn("库存已更新", result)
        self.assertIn("已备齐", await self.cmd("计划 主队"))
