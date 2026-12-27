"""以独立的累计用量核对库存上限、同步进度和下一轮缺口。"""
from __future__ import annotations

import asyncio
import time
import unittest
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from itertools import combinations
from unittest.mock import patch

from core import CatalogEntry
from core.atlas import catalog_rows
from core.choices import ATLAS_TTL
from core.material_steps import GROUPS
from core.material_view import material_html
from core.materials import MaterialError, MaterialQuery, build_plan
from core.sync_result import SyncSnapshot
from core.upgrade_progress import build_progress
from tests.test_combined_plans import combine, complete
from tests.test_materials import WW, profile, query, store_card
from tests.test_personal_lineups import PersonalCommandCase


class ProgressTests(unittest.TestCase):
    def test_budget_boundary_never_skips_a_shortage_and_keeps_actual_stock(self):
        q = query("ww 长离 突破 0-5")
        for held, reached, next_cost in ((0, 0, 1), (2, 1, 3), (3, 2, 7), (30, 4, 31), (31, 5, None)):
            stock = {"贝币": held, "素材": 5}
            result = build_progress(q, "鸣潮", [profile()], stock)
            member = result.progress.members[0]
            self.assertEqual((member.start, member.reached, member.solo, member.end), (0, reached, reached, 5))
            self.assertEqual([(r.name, r.need, r.held) for r in result.rows],
                             [("贝币", next_cost, held)] if next_cost else [])
            self.assertEqual(stock, {"贝币": held, "素材": 5})
        result = build_progress(q, "鸣潮", [profile()], {"贝币": 100})
        self.assertEqual(result.progress.completed, 0)
        self.assertEqual([(r.name, r.missing) for r in result.rows], [("素材", 5)])

    def test_shared_currency_synchronous_rounds_and_already_finished_members(self):
        q = query("ww 长离 安娜 突破 0-2 2-5")
        cards = [profile(n) for n in q.names]
        # 三轮累计费用分别为 5、15、31，第二轮后长离不再参与。
        for money, reached, next_cost in ((4, (0, 2), 5), (14, (1, 3), 15),
                                          (30, (2, 4), 31), (31, (2, 5), 0)):
            stock = {"贝币": money, "素材": 5}
            result = build_progress(q, "鸣潮", cards, stock)
            actual = tuple(m.reached for m in result.progress.members)
            self.assertEqual(actual, reached)
            self.assertEqual(result.progress.total, 5)
            reverse = replace(q, names=q.names[::-1], individual=q.individual[::-1])
            backwards = build_progress(reverse, "鸣潮", cards[::-1], stock)
            self.assertEqual(backwards.progress.members[::-1], result.progress.members)
            if next_cost:
                row, = result.rows
                self.assertEqual(row.need, next_cost)
                self.assertEqual(sum(c.need for c in row.contributions), row.need)
                self.assertEqual(row.missing, next_cost - money)
            else:
                self.assertFalse(result.rows)
        result = build_progress(q, "鸣潮", cards, {"贝币": 4, "素材": 5})
        self.assertEqual([m.solo for m in result.progress.members], [2, 3])
        self.assertIn("不能相加", result.text())

    def test_all_games_first_missing_step_across_ranges_slots_and_mastery(self):
        for gid, groups in GROUPS.items():
            card = complete(gid)
            for group in groups:
                if not group.end:
                    continue
                for slot in ("", group.slots[0]):
                    for start, end in combinations(range(group.start, group.end + 1), 2):
                        q = MaterialQuery(gid, ("甲",), group.title, slot, (start, end))
                        target = Counter()
                        for step in range(start, end):
                            new = Counter(target)
                            for key in (slot,) if slot else group.slots:
                                new.update(card["materials"]["steps"][group.key][key][step - group.start])
                            result = build_progress(q, gid, [card], dict(target))
                            self.assertEqual(result.progress.members[0].reached, step, (q, step))
                            self.assertEqual({r.name: r.missing for r in result.rows}, new - target)
                            self.assertNotIn("分支", [r.name for r in result.rows])
                            target = new
                        self.assertFalse(build_progress(q, gid, [card], target).rows)

    def test_contiguous_plans_normalize_aliases_and_never_fill_gaps(self):
        q = combine(query("ww 甲 普攻 1-4"), query("ww 甲 常态攻击 3-6"), query("ww 甲 普攻 6-7"))
        card = complete(WW)
        self.assertEqual(build_plan(q, "鸣潮", [card]).progress_hint, "/card 进度")
        plan = build_progress(q, "鸣潮", [card], {"通用": 5, "常态攻击": 9})
        member, = plan.progress.members
        self.assertEqual((member.purpose, member.start, member.reached, member.end), ("常态攻击", 1, 3, 7))
        row, = plan.rows
        self.assertEqual((row.need, row.missing, row.duplicate), (9, 4, 0))
        for other in ("ww 甲 普攻 5-8", "ww 甲 技能 2-4", "ww 甲 突破 1-2", "ww 甲 共鸣技能 2-4"):
            combined = combine(query("ww 甲 普攻 1-4"), query(other))
            self.assertFalse(build_plan(combined, "鸣潮", [card]).progress_hint)
            with self.subTest(other=other), self.assertRaisesRegex(MaterialError, "无法确定"):
                build_progress(combined, "鸣潮", [card], {})

    def test_missing_ranges_offer_a_valid_command_for_the_same_game_and_character(self):
        for text, game, example in (
            ("终末地 甲", "终末地", "精英化 0-4"),
            ("终末地 甲 战技 专精", "终末地", "专精 战技 0-3"),
            ("绝区零 甲 核心技", "绝区零", "晋升 0-5"),
            ("鸣潮 甲 分支", "鸣潮", "突破 0-6"),
            ("异环 甲 普攻", "异环", "技能 普通攻击 1-10"),
        ):
            target = query(text)
            cmd = f"{game} 甲 {example}"
            with self.subTest(text=text), self.assertRaisesRegex(MaterialError, cmd):
                build_progress(target, game, [complete(target.game_id)], {})
            self.assertTrue(build_progress(query(cmd), game, [complete(target.game_id)], {}).progress)

    def test_whole_group_missing_or_changed_data_never_used_as_steps(self):
        for words in ("ww 甲", "ww 甲 突破", "ww 甲 技能", "ww 甲 分支", "zzz 甲 主动技能"):
            q = query(words)
            with self.subTest(words=words), self.assertRaisesRegex(MaterialError, "明确的起点"):
                build_progress(q, q.game_id, [complete(q.game_id)], {})
        card = complete("zzz")
        original = query("zzz 甲 晋升 0-4")
        for edit in ("wrong", "partial", "missing", "mismatch"):
            data = deepcopy(card)
            if edit == "wrong":
                data["materials"]["steps"]["ascension_60"]["晋升"][0]["通用"] = 300
            elif edit == "partial":
                data["meta"]["hoyowiki_materials_partial"] = ["ascension_60"]
            elif edit == "missing":
                del data["materials"]["steps"]
            else:
                data["character"]["name"] = "乙"
            with self.subTest(edit=edit), self.assertRaises(MaterialError):
                build_progress(original, "绝区零", [data], {})


class ProgressCommands(PersonalCommandCase):
    def seed(self):
        self.scope = ("g", "p")
        self.store = self.plugin._materials.plans
        for name in ("安娜", "长离"):
            store_card(self.plugin.paths, profile(name))
        self.store.save(self.scope, "主队", query("ww 长离 安娜 突破 0-2 2-5"))
        self.store.save(self.scope, "副队", query("ww 长离 突破 1-4"))

    async def test_one_round_then_refresh_preserves_full_goal_and_tried_ranges(self):
        self.seed()
        original = self.store._path(self.scope).read_bytes()
        self.assertIn("先查材料", await self.cmd("进度"))
        with patch.object(self.plugin, "_refresh_catalog", side_effect=AssertionError):
            text = await self.cmd("进度 主队", alias=True)
        self.assertIn("整队同步可升 0/5 步", text)
        self.assertIn("累计需 5　有 0　缺 5", text)
        self.assertIn("登记 2 种", await self.cmd("备齐 本页"))
        self.assertIn("整队同步可升 2/5 步", await self.cmd("刷新"))
        self.assertIn("合计需 15　有 5　缺 10", await self.cmd("明细 1"))
        self.assertIn("更新目标", await self.cmd("保存计划 主队 覆盖"))
        self.assertIn("需 31　有 5　缺 26", await self.cmd("缺口"))
        self.assertIn("下一轮", await self.cmd("进度 文字"))
        self.assertIn("材料清单 · 主队", await self.cmd("清单"))
        self.assertIn("试算未保存", await self.cmd("试算 主队 0-1 2-3"))
        progress = await self.cmd("进度")
        self.assertIn("试算未保存", progress)
        self.assertNotIn("/card 保存计划", progress)
        self.assertIn("/card 清单", progress)
        self.assertIn("全部备齐", progress)
        self.assertIn("本页没有", await self.cmd("备齐 本页"))
        self.assertIn("/card 保存计划 主队 覆盖", await self.cmd("清单"))
        self.assertEqual(self.store._path(self.scope).read_bytes(), original)
        self.assertIn("贝币　5", await self.cmd("库存"))

    async def test_combined_page_reads_once_per_owner_and_rechecks_all_sources(self):
        self.seed()
        with patch.object(SyncSnapshot, "read", wraps=SyncSnapshot.read) as read:
            msg = await self.cmd("进度 主队 副队")
        self.assertIn("合算 · 主队、副队", msg)
        self.assertIn("整队同步可升 0/7 步", msg)
        self.assertEqual(read.call_count, 2)
        self.assertIn("需 43", await self.cmd("清单"))
        self.assertIn("整队同步可升 0/7 步", await self.cmd("进度"))
        self.store.save(self.scope, "副队", query("ww 长离 突破 4-5"), overwrite=True)
        self.assertIn("已更新", await self.cmd("备齐 本页"))
        self.assertIn("无法确定", await self.cmd("进度 主队、副队"))
        self.assertIn("过期", await self.cmd("库存 1=9"))
        self.assertIn("暂无", await self.cmd("库存"))

    async def test_image_fallback_scope_expiry_and_suppression_if_stock_changes(self):
        self.seed()
        for opts in ({"sender": "q"}, {"group": "h"}):
            self.assertIn("没有", await self.cmd("进度 主队", **opts))
        self.assertIn("发送者", await self.cmd("进度 主队", sender=""))
        with patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_materials", return_value=b"ok") as render:
            self.assertEqual(await self.cmd("进度 主队 图片"), b"ok")
            gp, plan = render.call_args.args
            html = material_html(gp, plan)
            for word in ("升级进度", "下一轮缺口", "累计需求", "同步可到", "单独可到", "主队"):
                self.assertIn(word, html)
            self.assertNotIn("保存计划", html)
            render.side_effect = RuntimeError("offline")
            self.assertIn("升级进度", await self.cmd("刷新"))

            def change(*_):
                self.plugin._materials.inventory.set_amounts(self.scope, WW, {"贝币": 35})
                return b"stale"

            render.side_effect = change
            self.assertIn("库存已更新", await self.cmd("进度 主队 图片"))
            self.assertIn("过期", await self.cmd("库存 1=1"))
        self.assertIn("有 0　缺 5", await self.cmd("进度 主队"))
        self.plugin._atlas_catalog[WW] = catalog_rows([CatalogEntry("1", "安娜", is_preview=True)])
        self.assertIn("预告", await self.cmd("进度"))
        self.plugin._atlas_catalog.clear()
        with patch("core.choices.time.monotonic", return_value=time.monotonic() + ATLAS_TTL + 1):
            self.assertIn("先查材料", await self.cmd("进度"))
            self.assertIn("过期", await self.cmd("备齐 1"))

    async def test_page_changes_use_current_numbers_and_late_images_cannot_revive_them(self):
        data = profile()
        amounts = {f"甲材料{i:02}": 2 for i in range(15)}
        data["materials"]["steps"]["ascension_90"]["突破"][0].update(amounts)
        data["materials"]["ascension_90"].extend({"name": key, "count": n} for key, n in amounts.items())
        store_card(self.plugin.paths, data)
        await self.cmd("材料 ww 长离 突破 0-3")
        self.assertIn("升级进度｜1/2", await self.cmd("进度"))
        self.assertIn("甲材料10", await self.cmd("下一页"))
        self.assertIn("登记 5 种", await self.cmd("备齐 本页"))
        self.assertIn("升级进度｜1/1", await self.cmd("刷新"))
        self.assertIn("贝币", await self.cmd("明细 1"))
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*_):
            started.set()
            await release.wait()
            return b"old"

        with patch.object(self.plugin, "_render_personal", side_effect=delayed):
            old = asyncio.create_task(self.cmd("进度 图片"))
            await asyncio.wait_for(started.wait(), 2)
            self.assertIn("没有", await self.cmd("进度 不存在"))
            release.set()
            self.assertIn("变动", await old)
        self.assertIn("过期", await self.cmd("库存 1=200"))

    async def test_adjustments_during_source_validation_invalidate_or_update_the_answer(self):
        self.seed()
        service = self.plugin._materials
        validate = service._validate

        async def adjust(scope, sheet):
            await validate(scope, sheet)
            service.inventory.set_amounts(scope, WW, {"贝币": 3})

        with patch.object(service, "_validate", side_effect=adjust), \
                patch.object(self.plugin, "_render_personal", return_value=b"outdated"):
            self.assertIn("库存已更新", await self.cmd("进度 主队 图片"))
        self.assertIn("过期", await self.cmd("备齐 本页"))
        service.inventory.set_amounts(self.scope, WW, {"贝币": 1})
        await self.cmd("进度 主队")
        with patch.object(service, "_validate", side_effect=adjust):
            result = await self.cmd("明细 贝币")
            self.assertIn("有 3　缺 2", result)
            self.assertIn("按进度页的累计需求", result)

    async def test_long_invalid_and_reserved_titles_and_combined_view_options(self):
        self.seed()
        self.store.save(self.scope, "图片", query("ww 长离 突破 2-3"))
        self.assertIn("进度 · 图片", await self.cmd("进度 图片 文字"))
        self.assertIn("合算 · 主队、图片", await self.cmd("进度 主队、图片 文字"))
        for invalid in ("主队 主队", "主队 图片 文字", "主队、副队、图片、甲、乙", "主队、、副队", "甲" * 513):
            with self.subTest(args=invalid):
                self.assertIn("请发送", await self.cmd("进度 " + invalid))
                self.assertIn("过期", await self.cmd("库存 1+=1"))
