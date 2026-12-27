"""同一份库存与重叠养成目标的交叉核算。"""
from __future__ import annotations

import asyncio
import unittest
from collections import Counter
from itertools import combinations_with_replacement
from unittest.mock import patch

from core import CatalogEntry
from core.atlas import catalog_rows
from core.material_steps import GROUPS
from core.material_view import material_html
from core.materials import CombinedQuery, MaterialError, MaterialQuery, build_plan
from core.sync_result import SyncSnapshot
from tests.test_materials import WW, profile, query, store_card
from tests.test_personal_lineups import PersonalCommandCase


def combine(*targets):
    return CombinedQuery(tuple((f"计划{i}", item) for i, item in enumerate(targets, 1)))


def complete(gid, name="甲"):
    mats = {"steps": {}}
    for group in GROUPS[gid]:
        rows = {skill: [{"通用": step + 1, skill: 1} for step in range(group.start, group.end)]
                for skill in group.slots}
        rows.update({skill: [{"通用": 100, skill: 2}] for skill in group.extras})
        total = sum((Counter(row) for levels in rows.values() for row in levels), Counter())
        mats[group.key] = [{"name": k, "count": v} for k, v in total.items()]
        mats["steps"][group.key] = rows
    return {"character": {"name": name}, "meta": {"game_id": gid}, "materials": mats}


class CombinedTests(unittest.TestCase):
    def test_per_member_ranges_inventory_and_duplicate_breakdown(self):
        q = combine(query("ww 安娜 长离 突破 0-2 2-4"), query("ww 长离 突破 3-5"))
        self.assertEqual(q.names, ("安娜", "长离"))
        stock = {"贝币": 4, "素材": 9}
        result = build_plan(q, "鸣潮", [profile(n) for n in q.names], stock)
        money, item = result.rows
        self.assertEqual((money.need, money.held, money.missing, money.duplicate), (31, 4, 27, 8))
        self.assertEqual((item.need, item.duplicate, item.ready), (5, 0, True))
        self.assertIn("重叠部分已扣除 8", money.detail_text("鸣潮"))
        self.assertIn("长离 · 突破 2 → 5 阶　28", money.detail_text("鸣潮"))
        self.assertIn("安娜 0→2 阶、长离 2→4 阶", result.text())
        self.assertIn("已去重", result.note)
        self.assertNotIn("保存计划", result.text())
        self.assertEqual(stock, {"贝币": 4, "素材": 9})

    def test_all_pairs_of_intervals_for_every_game_match_independent_step_union(self):
        for gid, groups in GROUPS.items():
            card = complete(gid)
            for group in groups:
                if not group.end:
                    continue
                pairs = [(lo, hi) for lo in range(group.start, group.end) for hi in range(lo + 1, group.end + 1)]
                for x, y in combinations_with_replacement(pairs, 2):
                    # 给每一段升级独立编码，直接按区间集合求期望值。
                    left = set(range(*x))
                    right = set(range(*y))
                    slot = group.slots[0] if len(group.slots) > 1 else ""
                    plan = combine(MaterialQuery(gid, ("甲",), group.title, interval=x),
                                   MaterialQuery(gid, ("甲",), group.title, slot, y))
                    result = build_plan(plan, gid, [card])
                    money = next(item for item in result.items if item.name == "通用")
                    expected = sum(i + 1 for i in left) * len(group.slots) + sum(i + 1 for i in right - left)
                    self.assertEqual(money.need, expected, (gid, group.title, x, y))
                    self.assertEqual(money.duplicate, sum(i + 1 for i in left & right))
                    self.assertEqual(sum(c.need for c in money.contributions), expected)
                    self.assertEqual("已去重" in result.note, bool(left & right))

    def test_gaps_never_filled_and_empty_intersection_does_not_signal_overlap(self):
        q = combine(query("ww 长离 突破 0-1"), query("ww 长离 突破 2-4"), query("ww 长离 突破 4-6"))
        row = build_plan(q, "鸣潮", [profile()]).items[0]
        self.assertEqual((row.need, row.duplicate), (61, 0))
        self.assertEqual([c.purpose for c in row.contributions], ["突破 0 → 1 阶", "突破 2 → 6 阶"])

    def test_aliases_extra_nodes_and_whole_group_are_independent(self):
        q = combine(query("ww 甲 技能 1-4"), query("ww 甲 普攻 2-5"),
                    query("ww 甲 常态攻击 2-3"), query("ww 甲 分支"))
        card = complete(WW)
        result = build_plan(q, "鸣潮", [card])
        rows = {r.name: r for r in result.items}
        self.assertEqual((rows["常态攻击"].need, rows["常态攻击"].duplicate), (4, 3))
        self.assertEqual((rows["分支"].need, rows["分支"].duplicate), (2, 0))
        self.assertEqual(rows["通用"].need, (2 + 3 + 4) * 5 + 5 + 100)
        q = combine(query("ww 甲 技能"), query("ww 甲 普攻 1-10"), query("ww 甲 分支"), query("ww 甲"))
        result = build_plan(q, "鸣潮", [card])
        single = build_plan(query("ww 甲"), "鸣潮", [card])
        self.assertEqual({r.name: r.need for r in result.items}, {r.name: r.need for r in single.items})
        self.assertEqual(next(r for r in result.items if r.name == "分支").duplicate, 4)

    def test_mastery_never_suppresses_regular_skill_and_estimate_preserved(self):
        q = combine(query("终末地 甲 战技 专精 1-3"), query("终末地 甲 战技 1-3"),
                    query("终末地 甲 突破 1-4"), query("终末地 甲 精英化 2-4"))
        rows = {r.name: r for r in build_plan(q, "终末地", [complete("endfield")]).items}
        self.assertEqual((rows["战技"].need, rows["战技"].duplicate), (4, 0))
        self.assertEqual((rows["精英化"].need, rows["精英化"].duplicate), (3, 2))
        q = combine(query("zzz 甲 核心技"), query("zzz 甲 主动技能"), query("zzz 甲 核心技"))
        result = build_plan(q, "绝区零", [complete("zzz")])
        self.assertIn("估算", result.note)
        money = next(r for r in result.items if r.name == "通用")
        self.assertEqual((money.need, money.duplicate), (200, 100))
        self.assertEqual([c.estimated for c in money.contributions], [False, True])
        self.assertIn("主动技能（估算）", money.detail_text("绝区零"))

    def test_full_plan_never_masks_missing_steps_pending_data_or_absent_group(self):
        card = profile()
        card["materials"].pop("steps")
        with self.assertRaisesRegex(MaterialError, "不能拆分"):
            build_plan(combine(query("ww 长离"), query("ww 长离 突破 2-4")), "鸣潮", [card])
        del card["materials"]["skill_upgrade"]
        with self.assertRaisesRegex(MaterialError, "没有可用"):
            build_plan(combine(query("ww 长离"), query("ww 长离 技能")), "鸣潮", [card])
        partial = build_plan(combine(query("ww 长离"), query("ww 长离 突破")), "鸣潮", [card], {"贝币": 100})
        self.assertTrue(partial.warnings)
        self.assertTrue(all(r.partial and not r.ready for r in partial.items))
        self.assertEqual(partial.items[0].balance, "待核")
        legacy = complete("zzz")
        legacy["meta"]["schema_version"] = 2
        result = build_plan(combine(query("zzz 甲"), query("zzz 甲 技能")), "绝区零", [legacy])
        self.assertTrue(all(r.partial for r in result.items))
        legacy["meta"]["hoyowiki_materials_pending"] = True
        with self.assertRaisesRegex(MaterialError, "暂无"):
            build_plan(combine(query("zzz 甲"), query("zzz 甲 技能")), "绝区零", [legacy])

    def test_limits_games_and_repeated_members(self):
        first = query("ww 甲 乙 丙 丁")
        second = query("ww 戊 己 庚 辛")
        result = build_plan(combine(first, second), "鸣潮", [profile(n) for n in first.names + second.names])
        self.assertEqual(result.items[0].need, 8 * 163)
        for args in ((first,), (first,) * 5, (first, second, query("ww 壬")),
                     (first, query("异环 妮夏")), (query("ww 甲 甲"), first),
                     (query("ww abc"), query("ww ABC")), (query("ww 甲 图片"), first)):
            with self.subTest(args=args), self.assertRaises(MaterialError):
                combine(*args)


class CombinedCommands(PersonalCommandCase):
    def seed(self, *, extra=0):
        self.store = self.plugin._materials.plans
        self.scope = ("g", "p")
        self.store.save(self.scope, "主队", query("ww 安娜 长离 突破 0-2 2-4"))
        self.store.save(self.scope, "副队", query("ww 长离 突破 3-5"))
        store_card(self.plugin.paths, profile("安娜"))
        return store_card(self.plugin.paths, profile(extra=extra))

    async def test_query_inventory_read_once_per_member_and_plan_list(self):
        self.seed()
        before = self.store._path(self.scope).read_bytes()
        self.assertIn("/card 合算 主队 副队 缺口", await self.cmd("我的计划"))
        with patch.object(SyncSnapshot, "read", wraps=SyncSnapshot.read) as read, \
                patch.object(self.plugin, "_refresh_catalog", side_effect=AssertionError):
            text = await self.cmd("合算 主队 副队", alias=True)
            self.assertEqual(read.call_count, 2)
        self.assertIn("计划合算 · 2 个计划 · 2 名角色", text)
        self.assertIn("01 贝币　需 31", text)
        self.assertIn("已更新 2 种", await self.cmd("库存 1=4 2=5"))
        self.assertIn("合计需 31　有 4　缺 27", await self.cmd("明细 贝币"))
        for action in ("缺口", "刷新", "合算 主队、副队 缺口"):
            text = await self.cmd(action)
            self.assertIn("有 4　缺 27", text)
            self.assertNotIn("素材", text)
            self.assertNotIn("保存计划", text)
        self.assertIn("已更新 1 种", await self.cmd("库存 1=31"))
        self.assertIn("全部备齐", await self.cmd("缺口"))
        self.assertIn("当前材料页", await self.cmd("明细 1"))
        self.assertIn("已备齐 2/2", await self.cmd("清单 文字"))
        for cmd in ("保存计划 重叠", "保存计划 主队 覆盖"):
            self.assertIn("单个计划", await self.cmd(cmd))
        with self.assertRaises(MaterialError):
            self.store.save(self.scope, "合算", self.store.combine(self.scope, "主队 副队"))
        self.assertEqual(before, self.store._path(self.scope).read_bytes())
        self.assertIn("需 15", await self.cmd("计划 主队"))

    async def test_display_arguments_reserved_titles_and_roundtrip_for_all_four(self):
        self.seed()
        for title in ("图片", "缺口"):
            self.store.save(self.scope, title, query("ww 长离 突破 0-1"))
        q = self.store.combine(self.scope, "主队， 副队、图片、缺口 缺口 图片 第2页")
        self.assertEqual(q.titles, ("主队", "副队", "图片", "缺口"))
        self.assertTrue(q.picture and q.deficit and q.page == 2)
        self.assertEqual(q, self.store.combine(self.scope, q.command("鸣潮").removeprefix("/card 合算 ")))
        self.assertIn("4 个计划", await self.cmd("合算 主队、副队、图片、缺口 文字"))
        self.assertIn("2 个计划", await self.cmd("合算 缺口 图片"))
        self.assertIn("/card 合算 主队、副队 缺口 图片", await self.cmd("合算 主队 副队 缺口 图片 第5页"))
        for args in ("", "主队", "副队 副队", "主队、、副队", "主队 副队 图片 文字",
                     "主队 副队 缺口 第0页", "主队 副队 缺口 技能", "主队，副队，图片，缺口，主力", "主" * 513):
            with self.subTest(args=args), self.assertRaises(MaterialError):
                self.store.combine(self.scope, args)

    async def test_mark_ready_uses_deduplicated_total_and_never_lowers_higher_stock(self):
        self.seed()
        self.assertIn("/card 备齐 1", await self.cmd("合算 主队 副队"))
        self.assertIn("更新 2 种", await self.cmd("库存 1=4 2=99"))
        reply = await self.cmd("备齐 本页", alias=True)
        self.assertIn("登记 1 种", reply)
        self.assertIn("贝币 4→31", reply)
        self.assertIn("未修改", await self.cmd("备齐 01，素材"))
        self.assertIn("素材　99", await self.cmd("库存"))
        self.assertIn("全部备齐", await self.cmd("缺口"))
        self.assertIn("没有待登记", await self.cmd("备齐 本页"))
        self.assertNotIn("/card 备齐", await self.cmd("清单"))
        self.assertIn("更新 1 种", await self.cmd("库存 1=0"))
        self.store.save(self.scope, "主队", query("ww 长离 技能"), overwrite=True)
        self.assertIn("已更新", await self.cmd("备齐 1"))
        self.assertNotIn("贝币", await self.cmd("库存"))

    async def test_ready_batch_is_scoped_atomic_and_limited_to_displayed_page(self):
        path = self.seed(extra=14)
        await self.cmd("材料 ww 长离 第2页")
        self.assertIn("过期", await self.cmd("备齐 本页", sender="q"))
        self.assertIn("过期", await self.cmd("备齐 1", group="h"))
        self.assertIn("发送者", await self.cmd("备齐 1", sender=""))
        for invalid in ("备齐", "备齐 1 0", "备齐 1 5", "备齐 1 贝币", "备齐 1 01", "备齐 1 本页", "备齐 全部"):
            self.assertNotIn("已按需求", await self.cmd(invalid))
            self.assertIn("暂无", await self.cmd("库存"))
        self.assertIn("登记 2 种", await self.cmd("备齐 1、材料12"))
        self.assertIn("登记 2 种", await self.cmd("备齐 本页"))
        self.assertIn("4 种", await self.cmd("库存"))
        self.assertNotIn("贝币", await self.cmd("库存"))
        self.assertIn("需 163", await self.cmd("上一页"))
        path.unlink()
        self.assertIn("变动", await self.cmd("备齐 1"))
        self.assertIn("4 种", await self.cmd("库存"))

    async def test_ready_refuses_estimates_or_incomplete_materials_before_any_write(self):
        store_card(self.plugin.paths, complete("zzz"))
        await self.cmd("材料 zzz 甲")
        self.assertIn("估算", await self.cmd("备齐 晋升 通用"))
        self.assertIn("暂无", await self.cmd("库存"))
        self.assertIn("登记 1 种", await self.cmd("备齐 晋升"))
        legacy = profile()
        legacy["materials"].pop("skill_upgrade")
        store_card(self.plugin.paths, legacy)
        self.assertNotIn("/card 备齐", await self.cmd("材料 ww 长离"))
        self.assertIn("未修改", await self.cmd("备齐 本页"))
        self.assertIn("暂无", await self.cmd("库存 鸣潮"))

    async def test_missing_cross_game_and_other_scopes_never_fall_back(self):
        self.seed()
        self.store.save(self.scope, "异环队", query("异环 妮夏"))
        for opts in ({"sender": "q"}, {"group": "h"}):
            self.assertIn("没有", await self.cmd("合算 主队 副队", **opts))
        self.assertIn("发送者", await self.cmd("合算 主队 副队", sender=""))
        self.assertIn("同一游戏", await self.cmd("合算 主队 异环队"))
        self.assertIn("暂无", await self.cmd("库存"))
        await self.cmd("合算 主队 副队")
        self.assertIn("没有", await self.cmd("合算 主队 丢失"))
        self.assertIn("过期", await self.cmd("库存 1=1"))
        await self.cmd("合算 主队 副队")
        self.assertIn("共 1 个", await self.cmd("清空计划 异环"))
        self.assertIn("需 31", await self.cmd("刷新"))
        self.assertIn("删除", await self.cmd("删除计划 副队"))
        self.assertIn("过期", await self.cmd("明细 1"))
        self.assertNotIn("/card 合算", await self.cmd("我的计划"))
        self.store.save(self.scope, "新队", query("ww 安娜"))
        self.assertIn("新队", await self.cmd("合算 主队 新队"))
        self.assertIn("共 2 个", await self.cmd("清空计划 鸣潮"))
        self.assertIn("过期", await self.cmd("库存 1=1"))

    async def test_image_followups_numbering_and_recalculated_last_page(self):
        self.seed(extra=14)
        self.store.save(self.scope, "技能", query("ww 长离 技能"))
        with patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_materials", return_value=b"image") as render:
            self.assertEqual(b"image", await self.cmd("合算 主队 副队 技能 图片 缺口"))
            gp, plan = render.call_args.args
            html = material_html(gp, plan)
            self.assertIn("主队", html)
            self.assertIn("副队", html)
            self.assertIn("安娜 0→2 阶", html)
            self.assertNotIn("保存计划", html)
            self.assertEqual(b"image", await self.cmd("下一页"))
            self.assertEqual(render.call_args.args[1].query.page, 2)
            self.assertIn("材料11", await self.cmd("明细 1"))
            self.assertIn("更新 4 种", await self.cmd("库存 1=11 2=12 3=13 4=14"))
            self.assertEqual(b"image", await self.cmd("刷新"))
            self.assertEqual(render.call_args.args[1].query.page, 1)
            self.assertIn("贝币", await self.cmd("明细 1"))
            self.assertIn("材料清单｜1/2", await self.cmd("清单 文字"))
            self.assertIn("材料11", await self.cmd("下一页"))
            self.assertIn("贝币", await self.cmd("上一页"))

    async def test_other_plan_replaced_or_removed_during_render_never_publishes(self):
        self.seed()
        with patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_materials") as render:
            def change(*_):
                self.store.save(self.scope, "副队", query("ww 长离 突破 1-6"), overwrite=True)
                return b"obsolete"

            render.side_effect = change
            self.assertIn("已更新", await self.cmd("合算 主队 副队 图片"))
            self.assertIn("过期", await self.cmd("库存 1=1"))
            self.assertIn("需 65", await self.cmd("合算 主队 副队"))
            render.side_effect = lambda *_: self.store.delete(self.scope, "主队") or b"obsolete"
            self.assertIn("没有", await self.cmd("缺口 图片"))
            self.assertIn("没有", await self.cmd("明细 1"))
            self.assertIn("没有", await self.cmd("库存 1=1"))
            self.assertIn("暂无", await self.cmd("库存"))

    async def test_unavailable_members_preview_and_stale_inventory_number(self):
        path = self.seed()
        await self.cmd("合算 主队 副队")
        self.plugin._atlas_catalog[WW] = catalog_rows([CatalogEntry("1", "安娜", is_preview=True)])
        self.assertIn("预告", await self.cmd("库存 1=2"))
        self.assertIn("预告", await self.cmd("合算 主队 副队"))
        self.plugin._atlas_catalog.clear()
        with patch.object(self.plugin._get_adapter(WW), "allows_card_delivery", return_value=False):
            self.assertIn("复核", await self.cmd("合算 主队 副队"))
        await self.cmd("合算 主队 副队")
        path.unlink()
        self.assertIn("变动", await self.cmd("库存 1=2"))
        self.assertIn("缺失", await self.cmd("合算 主队 副队"))
        self.assertIn("暂无", await self.cmd("库存"))

    async def test_newer_invalid_request_cannot_restore_old_combination(self):
        self.seed()
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*_):
            started.set()
            await release.wait()
            return b"obsolete"

        with patch.object(self.plugin, "_render_personal", side_effect=delayed):
            previous = asyncio.create_task(self.cmd("合算 主队 副队 图片"))
            await asyncio.wait_for(started.wait(), 2)
            self.assertIn("不同计划", await self.cmd("合算 主队 主队"))
            release.set()
            self.assertIn("变动", await previous)
        self.assertIn("过期", await self.cmd("库存 1=3"))
