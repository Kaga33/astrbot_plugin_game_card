"""在插件入口检验编号与上一张实际可见页面、用户及会话的绑定。"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

from core import CatalogEntry
from core.atlas import catalog_rows
from core.choices import ATLAS_TTL
from tests.test_materials import WW, profile, store_card
from tests.test_personal_lineups import PersonalCommandCase


class MaterialCommands(PersonalCommandCase):
    def seed(self, name="长离", gid=WW, **kwargs):
        return store_card(self.plugin.paths, profile(name, gid, **kwargs))

    async def test_query_registration_deficit_restore_no_sync(self):
        self.seed()
        self.seed("安娜")
        with patch.object(self.plugin, "_refresh_catalog", side_effect=AssertionError):
            result = await self.cmd("材料 ww 长离 安娜 突破 0-3", alias=True)
            self.assertIn("01 贝币　需 14", result)
            self.assertIn("02 素材　需 10", result)
            self.assertIn("已更新 2 种", await self.cmd("库存 01=5，素材＝10"))
            self.assertIn("已更新 0 种", await self.cmd("库存 1=5"))
            for _ in range(2):
                text = await self.cmd("缺口")
                self.assertIn("需 14　有 5　缺 9", text)
                self.assertNotIn("素材", text)
            self.assertIn("本次未修改", await self.cmd("库存 1=6 2=8"))
            self.assertIn("有 5", await self.cmd("清单"))
            self.assertIn("已更新 1 种", await self.cmd("库存 1=15"))
            self.assertIn("全部备齐", await self.cmd("缺口"))
            self.assertIn("不在当前", await self.cmd("库存 1=0"))
            self.assertIn("已备齐 2/2", await self.cmd("清单 文字"))
            self.assertIn("已更新 1 种", await self.cmd("库存 2=0"))
            self.assertIn("缺 10", await self.cmd("缺口"))
            self.assertIn("需 163", await self.cmd("鸣潮 长离 材料"))

    async def test_scope_isolation_expiry_and_refresh(self):
        self.seed()
        await self.cmd("材料 ww 长离")
        for opts in ({"sender": "q"}, {"group": "h"}):
            self.assertIn("过期", await self.cmd("库存 1=10", **opts))
            self.assertIn("过期", await self.cmd("缺口", **opts))
        await self.cmd("库存 1=10")
        self.assertIn("暂无", await self.cmd("库存", group="h"))
        self.assertIn("暂无", await self.cmd("库存", sender="q"))
        self.assertIn("需 163", await self.cmd("材料 ww 长离", sender=""))
        self.assertNotIn("库存", await self.cmd("材料 ww 长离", sender=""))
        self.assertIn("发送者", await self.cmd("库存", sender=""))
        self.assertIn("发送者", await self.cmd("材料 ww 长离 缺口", sender=""))
        self.assertIn("有 10", await self.cmd("刷新"))
        with patch("core.choices.time.monotonic", return_value=time.monotonic() + ATLAS_TTL + 1):
            self.assertIn("过期", await self.cmd("库存 1=500"))
        self.assertIn("贝币　10", await self.cmd("库存 ww"))

    async def test_breakdown_includes_roles_and_uses_updated_stock_without_consuming(self):
        self.seed()
        self.seed("安娜")
        text = await self.cmd("材料 鸣潮 安娜 长离 突破 2-4 3-5")
        self.assertIn("/card 明细 1", text)
        self.assertIn("贝币=30", await self.cmd("库存 1=30"))
        with patch("core.material_service.read_plan", side_effect=AssertionError):
            by_number = await self.cmd("明细 01", alias=True)
            by_name = await self.cmd("明细 贝币")
            self.assertEqual(by_number, by_name)
            self.assertIn("安娜 · 突破 2→4 阶　12", by_number)
            self.assertIn("长离 · 突破 3→5 阶　24", by_number)
            self.assertIn("合计需 36　有 30　缺 6", by_number)
            self.assertEqual(by_number.count("有 30"), 1)
        self.assertIn("贝币　30", await self.cmd("库存"))
        self.assertIn("需 36", await self.cmd("缺口"))
        self.assertIn("贝币=36", await self.cmd("库存 1=36"))
        self.assertIn("已齐", await self.cmd("明细 1"))
        self.assertIn("全部备齐", await self.cmd("刷新"))
        self.assertIn("当前材料页", await self.cmd("明细 1"))

    async def test_breakdown_uses_visible_page_only_after_refresh_or_next_page(self):
        path = self.seed(extra=14)
        await self.cmd("材料 ww 长离 缺口")
        text = await self.cmd("明细 贝币")
        self.assertIn("长离 · 突破　63", text)
        self.assertIn("长离 · 技能　100", text)
        self.assertIn("合计需 163", text)
        for cmd in ("明细", "明细 0", "明细 1 2", "明细 贝", "明细 材料13", "明细 13"):
            self.assertIn("当前材料页", await self.cmd(cmd))
        self.assertIn("过期", await self.cmd("明细 1", sender="other"))
        self.assertIn("过期", await self.cmd("明细 1", group="other"))
        self.assertIn("发送者", await self.cmd("明细 1", sender=""))
        self.assertIn("材料11", await self.cmd("下一页"))
        self.assertIn("当前材料页", await self.cmd("明细 贝币"))
        self.assertIn("材料11", await self.cmd("明细 1"))
        await self.cmd("库存 1=11")
        self.assertIn("材料11", await self.cmd("明细 1"))
        await self.cmd("刷新")
        self.assertIn("材料12", await self.cmd("明细 1"))
        path.unlink()
        self.assertIn("变动", await self.cmd("明细 1"))

    async def test_breakdown_never_turns_unknown_into_zero_or_assigns_per_person_inventory(self):
        card = profile()
        card["materials"]["ascension_90"][0].pop("count")
        store_card(self.plugin.paths, card)
        self.seed("安娜")
        await self.cmd("材料 ww 长离 安娜")
        await self.cmd("库存 贝币=900")
        text = await self.cmd("明细 贝币")
        self.assertIn("长离 · 突破　待补", text)
        self.assertIn("合计需 ≥263　有 900　待核", text)
        self.assertNotIn("已齐", text)
        self.assertNotIn("缺 0", text)
        self.assertEqual(text.count("900"), 1)

    async def test_explicit_clear_and_update_scope_are_per_game(self):
        self.seed()
        self.seed("妮夏", "nte")
        await self.cmd("材料 ww 长离")
        await self.cmd("库存 贝币=50")
        self.assertIn("有 0", await self.cmd("材料 异环 妮夏"))
        await self.cmd("库存 1=10")
        for bad in ["清空库存", "清空库存 其他", "清空库存 异环 其他"]:
            self.assertIn("请指定", await self.cmd(bad))
        self.assertIn("贝币　10", await self.cmd("库存 异环"))
        self.assertIn("共 1 种", await self.cmd("清空库存 鸣潮"))
        self.assertIn("过期", await self.cmd("库存 1=0"))
        self.assertNotIn("鸣潮", await self.cmd("库存"))
        self.assertIn("共 1 种", await self.cmd("清空库存 全部", alias=True))
        self.assertIn("暂无", await self.cmd("库存"))

    async def test_invalid_second_query_drops_previous_numbering(self):
        self.seed()
        await self.cmd("材料 ww 长离")
        self.assertIn("请先查完整卡", await self.cmd("材料 ww 缺档案"))
        self.assertIn("过期", await self.cmd("库存 1=10"))
        self.assertIn("重复", await self.cmd("材料 ww 长离 长离"))
        self.assertIn("未打开", await self.cmd("缺口"))
        self.assertIn("暂无", await self.cmd("库存"))

    async def test_paged_material_numbers_are_frozen_across_updates_until_redrawn(self):
        self.seed(extra=15)
        self.assertIn("下一页", await self.cmd("材料 长离 缺口"))
        self.assertIn("第一页", await self.cmd("上一页"))
        self.assertIn("01 材料11", await self.cmd("下一页"))
        self.assertIn("最后一页", await self.cmd("下一页"))
        self.assertIn("材料11=20", await self.cmd("库存 1=20"))
        self.assertIn("材料12=30", await self.cmd("库存 2=30"))
        self.assertIn("01 材料13", await self.cmd("刷新"))
        self.assertIn("01 贝币", await self.cmd("上一页"))
        self.assertIn("第2页", await self.cmd("材料 ww 长离 第5页"))
        self.assertIn("过期", await self.cmd("库存 1=50"))
        self.assertIn("材料11　20", await self.cmd("库存"))

    async def test_ambiguous_names_preserve_requested_interval_and_picture(self):
        self.seed("测试甲")
        self.seed("测试乙")
        self.seed("测试甲", "nte")
        text = await self.cmd("材料 测试甲 突破 1-4 图片")
        self.assertIn("/card 材料 鸣潮 测试甲 突破 1-4 图片", text)
        self.assertIn("/card 材料 异环 测试甲 突破 1-4 图片", text)
        number = next(line[:2] for line in text.splitlines() if "鸣潮" in line)
        self.assertIn("过期", await self.cmd(f"选 {number}", sender="other"))
        with patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_materials", return_value=b"png") as render:
            self.assertEqual(b"png", await self.cmd(f"选 {number}"))
            plan = render.call_args.args[1]
            self.assertEqual(plan.items[0].need, 14)
            self.assertEqual(plan.query.names, ("测试甲",))
        self.assertIn("过期", await self.cmd("选 1"))
        text = await self.cmd("材料 ww 测试 突破 1-4")
        self.assertIn("/card 选 1", text)
        pick = self.plugin._menus.get(("g", "p")).choices[0]
        gp = self.plugin.paths.for_game(WW)
        (gp.chars_dir / (pick.name + ".json")).unlink()
        self.assertIn("缺失", await self.cmd("选 1"))

    async def test_refresh_after_last_deficit_page_disappears_rebinds_numbers(self):
        self.seed(extra=11)
        self.assertIn("01 材料11", await self.cmd("材料 ww 长离 缺口 第2页"))
        self.assertIn("材料11=11", await self.cmd("库存 1=11"))
        refreshed = await self.cmd("刷新")
        self.assertIn("01 贝币", refreshed)
        self.assertNotIn("材料11", refreshed)
        self.assertIn("贝币｜用量明细", await self.cmd("明细 1"))
        self.assertIn("贝币=30,000", await self.cmd("库存 1=3万"))
        self.assertIn("材料11　11", await self.cmd("库存"))

    async def test_atlas_and_material_numbers_never_interchange(self):
        self.seed()
        self.assertIn("长离", await self.cmd("图鉴 ww 文字"))
        self.assertIn("过期", await self.cmd("库存 1=11"))
        self.assertIn("需 163", await self.cmd("选 1 材料"))
        self.assertIn("图鉴", await self.cmd("登记 1"))
        self.assertIn("已更新 1 种", await self.cmd("库存 1=5"))
        await self.cmd("图鉴 ww 文字")
        self.assertIn("过期", await self.cmd("缺口"))
        self.assertIn("过期", await self.cmd("库存 1=12"))
        self.assertIn("长离", await self.cmd("刷新"))

    async def test_changed_files_hold_and_preview_do_not_allow_stale_updates(self):
        path = self.seed()
        adapter = self.plugin._get_adapter(WW)
        await self.cmd("材料 ww 长离")
        path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
        self.assertIn("变动", await self.cmd("库存 1=1"))
        await self.cmd("材料 ww 长离")
        with patch.object(adapter, "allows_card_delivery", return_value=False):
            self.assertIn("变动", await self.cmd("库存 1=5"))
            self.assertIn("复核", await self.cmd("刷新"))
        self.plugin._atlas_catalog[WW] = catalog_rows([CatalogEntry("1", "长离", is_preview=True)])
        self.assertIn("预告", await self.cmd("库存 1=5"))
        self.assertIn("预告", await self.cmd("材料 ww 长离"))
        self.assertIn("暂无", await self.cmd("库存"))

    async def test_image_fallback_and_changes_during_render(self):
        path = self.seed()
        with patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_materials", side_effect=OSError) as render:
            self.assertIn("需 163", await self.cmd("材料 ww 长离 图片"))
            self.assertIn("贝币=9", await self.cmd("库存 1=9"))

            def stale_inventory(*args):
                self.plugin._materials.inventory.clear(("g", "p"), WW)
                return b"stale"
            render.side_effect = stale_inventory
            self.assertIn("库存已更新", await self.cmd("缺口 图片"))

            def stale_profile(*args):
                path.unlink()
                return b"stale"
            render.side_effect = stale_profile
            self.assertIn("变动", await self.cmd("清单 图片"))

    async def test_waiting_for_an_image_cannot_override_a_newer_menu(self):
        self.seed("长离")
        self.seed("安娜")
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed(*args):
            started.set()
            await release.wait()
            return ("chain", [b"stale"])

        with patch.object(self.plugin, "_render_personal", side_effect=delayed):
            old = asyncio.create_task(self.cmd("材料 长离 图片"))
            await asyncio.wait_for(started.wait(), 2)
            self.assertIn("安娜", await self.cmd("材料 安娜"))
            release.set()
            self.assertIn("变动", await old)
        self.assertIn("安娜", await self.cmd("缺口"))
