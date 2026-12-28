"""只在临时数据目录中验证计划存储、重算和个人指令。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from core import CatalogEntry, RuntimePaths
from core.atlas import catalog_rows
from core.choices import ATLAS_TTL
from core.materials import MaterialError
from core.saved_plans import MAX_PLANS, PlanStore
from tests.test_materials import WW, profile, query, store_card
from tests.test_personal_lineups import PersonalCommandCase


class PlanStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.store = PlanStore(self.paths)
        self.scope = ("test:GroupMessage:privateGroup", "privateSender")
        self.target = query("ww 安娜 长离 突破 2-4 3-5 缺口 图片 第2页")

    def test_opt_in_scope_exact_persistence_and_no_temporary_fields(self):
        self.assertFalse(self.store.read(self.scope))
        self.assertEqual(self.store.clear(self.scope, None), 0)
        with self.assertRaises(MaterialError):
            self.store.delete(self.scope, "主队")
        self.assertFalse(self.store.folder.exists())
        for scope in (("", "user"), ("group", ""), ("a", " ")):
            with self.assertRaises(MaterialError):
                self.store.save(scope, "主队", self.target)
        self.assertTrue(self.store.save(self.scope, "主队", self.target))
        self.assertFalse(self.store.save(self.scope, "主队", self.target.target()))
        path = next(self.store.folder.glob("*.json"))
        raw = path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw), {"format": 1, "games": {WW: {"主队": {
            "names": ["安娜", "长离"], "group": "突破", "slot": "", "ranges": [[2, 4], [3, 5]]}}}})
        for item in self.scope:
            self.assertNotIn(item, path.name + raw)
        self.assertFalse(self.store.read((self.scope[0], "other")))
        self.assertFalse(self.store.read(("other", self.scope[1])))
        self.assertEqual(PlanStore(self.paths).get(self.scope, "主队"), self.target.target())
        self.store.delete(self.scope, "主队")
        self.assertFalse(path.exists())

    def test_titles_cap_and_explicit_same_game_overwrite(self):
        for name in ("", "../", "一 队", "全部", "aLl", "-", "_", "x" * 21, "主队\n", "<html>", "x=1"):
            with self.subTest(name=name), self.assertRaises(MaterialError):
                self.store.save(self.scope, name, self.target)
        self.assertFalse(self.store.folder.exists())
        for i in range(MAX_PLANS):
            self.store.save(self.scope, f"队伍-{i}", self.target)
        with self.assertRaisesRegex(MaterialError, "最多"):
            self.store.save(self.scope, "额外", query("异环 妮夏"))
        other = query("ww 安娜 技能 5-8")
        with self.assertRaisesRegex(MaterialError, "覆盖"):
            self.store.save(self.scope, "队伍-1", other)
        with self.assertRaisesRegex(MaterialError, "跨游戏"):
            self.store.save(self.scope, "队伍-1", query("异环 妮夏"), overwrite=True)
        self.assertTrue(self.store.save(self.scope, "队伍-1", other, overwrite=True))
        self.assertEqual(self.store.get(self.scope, "队伍-1"), other)
        self.store.delete(self.scope, "队伍-2")
        self.store.save(self.scope, "异环_1", query("异环 妮夏"))
        self.assertEqual(self.store.clear(self.scope, WW), MAX_PLANS - 1)
        self.assertEqual(self.store.read(self.scope), {"nte": {"异环_1": query("异环 妮夏")}})
        self.assertEqual(self.store.clear(self.scope, None), 1)
        self.assertFalse(list(self.store.folder.glob("*.json")))

    def test_reject_invalid_target_before_modifying_and_preserve_file_on_write_failure(self):
        q = self.target
        for invalid in (replace(q, game_id="../test"), replace(q, group="其他"), replace(q, names=("甲", "甲")),
                        replace(q, names=("../甲", "乙")), replace(q, names=("甲",)),
                        replace(q, individual=((1, 4), (3, 7))), replace(q, individual=((True, 4), (1, 4))),
                        replace(q, interval=(1, 4))):
            with self.subTest(target=invalid), self.assertRaises(MaterialError):
                self.store.save(self.scope, "无效", invalid)
        self.assertFalse(self.store.folder.exists())
        self.store.save(self.scope, "主队", q)
        with patch("core.user_records.durable_write_text", side_effect=OSError), self.assertRaises(OSError):
            self.store.save(self.scope, "主队", query("ww 长离"), overwrite=True)
        self.assertEqual(self.store.get(self.scope, "主队"), q.target())

    def test_corruption_backup_never_silently_resets_or_writes_new_target(self):
        self.store.save(self.scope, "主队", self.target)
        path = next(self.store.folder.glob("*.json"))
        data = json.loads(path.read_text(encoding="utf-8"))
        bad = ["[]", "{", '{"format":1,"games":{},"games":{}}', '{"format":true,"games":{}}']
        for fields in ({"names": ["甲", "甲"]}, {"names": ["../", "乙"]}, {"names": [1, 2]},
                       {"unexpected": 8}, {"ranges": [[0, 1], [1, 2], [2, 3]]}, {"ranges": [[1.0, 2]]},
                       {"ranges": [[1, False]]}, {"ranges": [[2, 8]]}, {"slot": "战技"}, {"group": None}):
            doc = deepcopy(data)
            doc["games"][WW]["主队"].update(fields)
            bad.append(json.dumps(doc))
        data["games"]["nte"] = data["games"][WW]
        bad.append(json.dumps(data))
        for i, raw in enumerate(bad, 1):
            with self.subTest(i=i):
                path.write_text(raw, encoding="utf-8")
                with self.assertRaisesRegex(MaterialError, "备份"):
                    self.store.save(self.scope, "备用", self.target)
                self.assertFalse(path.exists())
                backups = list(self.store.folder.glob("*.corrupt-*"))
                self.assertEqual(len(backups), i)
                self.assertIn(raw, {p.read_text(encoding="utf-8") for p in backups})

    def test_concurrent_changes_do_not_overwrite_other_targets_or_cross_scopes(self):
        def write(pair):
            scope, label = pair
            PlanStore(self.paths).save(scope, label, self.target)

        labels = [f"目标{i}" for i in range(MAX_PLANS)]
        scopes = [self.scope, ("other", self.scope[1])]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write, [(scope, name) for name in labels for scope in scopes]))
        for scope in scopes:
            self.assertEqual(set(self.store.read(scope)[WW]), set(labels))
        self.store.clear(self.scope, None)
        self.assertEqual(len(self.store.read(scopes[1])[WW]), MAX_PLANS)

    def test_symlinked_file_is_never_read_written_or_removed(self):
        path = self.store._path(self.scope)
        path.parent.mkdir()
        outside = self.paths.data_dir / "external.json"
        outside.write_text("original", encoding="utf-8")
        try:
            path.symlink_to(outside)
        except OSError:
            self.skipTest("此平台不支持符号链接")
        with self.assertRaises(MaterialError):
            self.store.save(self.scope, "主队", self.target)
        with self.assertRaises(MaterialError):
            self.store.clear(self.scope, None)
        self.assertEqual(outside.read_text(encoding="utf-8"), "original")

    def test_trial_compare_and_save_cannot_resurrect_or_replace_another_edit(self):
        original = self.target.target()
        revised = query("ww 安娜 长离 突破 3-4 4-5")
        newer = query("ww 安娜 长离 突破 3-6 4-6")
        self.store.save(self.scope, "主队", original)
        self.store.save(self.scope, "主队", newer, overwrite=True)
        with self.assertRaisesRegex(MaterialError, "已变动"):
            self.store.save(self.scope, "主队", revised, overwrite=True, expected=original)
        self.assertEqual(self.store.get(self.scope, "主队"), newer)
        self.store.delete(self.scope, "主队")
        with self.assertRaisesRegex(MaterialError, "已变动"):
            self.store.save(self.scope, "主队", revised, overwrite=True, expected=newer)
        self.assertFalse(self.store.read(self.scope))


class PlanCommands(PersonalCommandCase):
    def seed(self):
        store_card(self.plugin.paths, profile("安娜"))
        return store_card(self.plugin.paths, profile())

    async def test_trial_preserves_bound_roles_and_defers_new_progress_until_explicit_save(self):
        self.seed()
        await self.cmd("材料 ww 安娜 长离 突破 2-4 3-5")
        await self.cmd("库存 1=10")
        await self.cmd("保存计划 主队")
        file = next(self.plugin._materials.plans.folder.glob("*.json"))
        original = file.read_bytes()
        with patch.object(self.plugin.multi_resolver, "resolve_any_game_detailed", side_effect=AssertionError):
            preview = await self.cmd("试算 主队 3-4 4-5", alias=True)
            self.assertIn("安娜 3→4 阶、长离 4→5 阶", preview)
            self.assertIn("需 24　有 10　缺 14", preview)
            self.assertIn("试算未保存", preview)
            self.assertIn("/card 保存计划 主队 覆盖", preview)
            self.assertIn("试算未保存", await self.cmd("刷新"))
            self.assertIn("试算未保存", await self.cmd("缺口"))
            self.assertIn("长离 · 突破 4→5 阶　16", await self.cmd("明细 贝币"))
            self.assertIn("安娜 2→4 阶", await self.cmd("我的计划"))
            self.assertIn("已有其他目标", await self.cmd("保存计划 主队"))
            self.assertEqual(file.read_bytes(), original)
            self.assertIn("已保存", await self.cmd("保存计划 主队 覆盖"))
            self.assertNotIn("试算未保存", await self.cmd("清单"))
            self.assertIn("缺 14", await self.cmd("明细 1"))
            self.assertIn("需 24", await self.cmd("计划 主队"))
            self.assertIn("试算未保存", await self.cmd("试算 主队 突破 0-1"))
            self.assertIn("已保存", await self.cmd("保存计划 另一队"))
            self.assertIn("需 24", await self.cmd("计划 主队"))
            self.assertIn("需 2", await self.cmd("计划 另一队"))

    async def test_trial_checks_purpose_and_stage_bounds_and_never_substitutes_members(self):
        self.seed()
        await self.cmd("材料 ww 长离 安娜")
        await self.cmd("保存计划 全部目标")
        for cmd, hint in (
            ("试算", "请指定"), ("试算 全部目标", "请指定"), ("试算 全部目标 1-3", "用途"),
            ("试算 全部目标 安娜 突破 2-4", "已确定"), ("试算 全部目标 突破 0-8", "范围"),
            ("试算 全部目标 突破 1-2 2-3 3-4", "每人"), ("试算 全部目标 图片", "请指定"),
        ):
            with self.subTest(cmd=cmd):
                self.assertIn(hint, await self.cmd(cmd))
                self.assertIn("过期", await self.cmd("保存计划 全部目标 覆盖"))
        self.assertIn("没有", await self.cmd("试算 全部目标 突破", group="elsewhere"))
        self.assertIn("需 326", await self.cmd("计划 全部目标"))
        self.assertIn("需 126", await self.cmd("试算 全部目标 突破"))
        self.assertIn("需 200", await self.cmd("试算 全部目标 技能"))
        self.assertIn("已保存", await self.cmd("保存计划 训练"))
        self.assertIn("需 200", await self.cmd("计划 训练"))

    async def test_trial_image_suppressed_when_source_plan_changes(self):
        self.seed()
        await self.cmd("材料 ww 长离 突破 0-4")
        await self.cmd("保存计划 主队")

        def change(gp, plan):
            self.assertTrue(plan.trial)
            self.assertEqual(plan.query.interval, (2, 4))
            self.plugin._materials.plans.save(("g", "p"), "主队", query("ww 安娜"), overwrite=True)
            return b"old"

        with patch.object(self.module.Comp.Image, "fromBytes", create=True), \
                patch.object(self.module, "render_materials", side_effect=change) as render:
            self.assertIn("已更新", await self.cmd("试算 主队 2-4 图片"))
            render.assert_called_once()
        self.assertIn("过期", await self.cmd("保存计划 主队 覆盖"))
        self.assertIn("安娜", await self.cmd("计划 主队"))

    async def test_reopen_after_expiry_recalculates_profiles_and_inventory(self):
        self.seed()
        text = await self.cmd("材料 ww 长离 安娜 突破 2-4 3-5 缺口")
        self.assertIn("需 36", text)
        self.assertIn("已保存", await self.cmd("保存计划 主队", alias=True))
        self.assertIn("目标未变", await self.cmd("保存计划 主队"))
        self.assertIn("贝币=30", await self.cmd("库存 1=30"))
        updated = profile()
        mats = updated["materials"]
        mats["steps"]["ascension_90"]["突破"][2]["贝币"] += 100
        mats["ascension_90"][0]["count"] += 100
        store_card(self.plugin.paths, updated)
        self.assertIn("变动", await self.cmd("保存计划 过期档案"))
        with patch("core.choices.time.monotonic", return_value=time.monotonic() + ATLAS_TTL + 1):
            self.assertIn("过期", await self.cmd("保存计划 过期"))
        self.assertIn("长离 2→4 阶、安娜 3→5 阶", await self.cmd("我的计划 鸣潮"))
        self.assertIn("暂无", await self.cmd("我的计划 异环"))
        with patch.object(self.plugin.multi_resolver, "resolve_any_game_detailed", side_effect=AssertionError), \
                patch.object(self.plugin, "_refresh_catalog", side_effect=AssertionError):
            text = await self.cmd("计划 主队")
            self.assertIn("材料清单 · 主队", text)
            self.assertIn("需 136　有 30　缺 106", text)
            self.assertIn("长离 · 突破 2→4 阶　112", await self.cmd("明细 贝币"))
            self.assertIn("材料缺口 · 主队", await self.cmd("缺口"))
            self.assertIn("贝币=140", await self.cmd("库存 1=140"))
            self.assertIn("全部备齐", await self.cmd("计划 主队 缺口"))
            self.assertIn("贝币　140", await self.cmd("库存"))

    async def test_user_and_group_isolation_and_non_destructive_deletion(self):
        self.seed()
        await self.cmd("添加 ww 长离")
        await self.cmd("材料 ww 长离")
        await self.cmd("库存 1=10")
        await self.cmd("保存计划 主队")
        for options in ({"group": "h"}, {"sender": "q"}):
            self.assertIn("暂无", await self.cmd("我的计划", **options))
            self.assertIn("没有", await self.cmd("计划 主队", **options))
            self.assertIn("未删除", await self.cmd("删除计划 主队", **options))
            self.assertIn("共 0 个", await self.cmd("清空计划 全部", **options))
        for cmd in ("我的计划", "计划 主队", "保存计划 主队", "删除计划 主队", "清空计划 全部"):
            self.assertIn("发送者", await self.cmd(cmd, sender=""))
        self.assertIn("需 163", await self.cmd("计划 主队"))
        self.assertIn("已删除", await self.cmd("删除计划 主队"))
        self.assertIn("过期", await self.cmd("库存 1=100"))
        self.assertIn("过期", await self.cmd("缺口"))
        self.assertIn("暂无", await self.cmd("我的计划"))
        self.assertIn("长离", await self.cmd("我的角色"))
        self.assertIn("贝币　10", await self.cmd("库存"))

    async def test_no_implicit_overwrite_no_implicit_clear_and_selective_clear(self):
        self.seed()
        store_card(self.plugin.paths, profile("妮夏", "nte"))
        self.assertIn("过期", await self.cmd("保存计划 主队"))
        self.assertIn("请使用", await self.cmd("计划"))
        self.assertIn("请使用", await self.cmd("我的计划 不存在"))
        await self.cmd("材料 ww 长离")
        await self.cmd("保存计划 主队")
        await self.cmd("材料 ww 安娜")
        self.assertIn("已有其他目标", await self.cmd("保存计划 主队"))
        self.assertIn("长离", await self.cmd("我的计划"))
        self.assertIn("已保存", await self.cmd("保存计划 主队 覆盖"))
        self.assertIn("安娜", await self.cmd("我的计划"))
        await self.cmd("材料 异环 妮夏")
        self.assertIn("跨游戏", await self.cmd("保存计划 主队 覆盖"))
        await self.cmd("保存计划 异环队")
        for bad in ("清空计划", "清空计划 所有游戏", "清空计划 鸣潮 全部", "清空计划 全部 鸣潮"):
            self.assertIn("请指定游戏", await self.cmd(bad))
        for bad in ("计划 主队 新名字", "计划 主队 技能", "计划 主队 图片 文字", "计划 主队 2-4"):
            self.assertIn("请使用", await self.cmd(bad))
        self.assertIn("过期", await self.cmd("库存 1=2"))
        self.assertIn("共 2 个", await self.cmd("我的计划"))
        await self.cmd("计划 异环队")
        self.assertIn("共 1 个", await self.cmd("清空计划 ww"))
        self.assertIn("妮夏", await self.cmd("刷新"))
        self.assertIn("共 1 个", await self.cmd("清空计划 全部"))
        self.assertIn("过期", await self.cmd("缺口"))

    async def test_images_paging_and_deleted_or_replaced_during_render(self):
        store_card(self.plugin.paths, profile(extra=14))
        await self.cmd("材料 ww 长离 第2页 缺口")
        await self.cmd("保存计划 主队")
        self.assertIn("1/2", await self.cmd("计划 主队"))
        self.assertIn("材料清单 · 主队", await self.cmd("下一页"))
        with patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_materials", return_value=b"image") as render:
            self.assertEqual(b"image", await self.cmd("计划 主队 图片 第2页"))
            self.assertEqual("主队", render.call_args.args[1].saved_name)
            self.assertEqual("材料11", render.call_args.args[1].rows[0].name)
            self.assertIn("材料11=9", await self.cmd("库存 1=9"))

            def change(*args):
                self.plugin._materials.plans.save(("g", "p"), "主队", query("ww 长离 突破"), overwrite=True)
                return b"obsolete"

            render.side_effect = change
            self.assertIn("已更新", await self.cmd("计划 主队 图片"))
            self.assertIn("过期", await self.cmd("库存 1=7"))
            self.assertIn("需 63", await self.cmd("计划 主队"))
            render.side_effect = lambda *_: self.plugin._materials.plans.delete(("g", "p"), "主队") or b"old"
            self.assertIn("没有", await self.cmd("缺口 图片"))
            self.assertIn("没有", await self.cmd("明细 1"))
            self.assertIn("没有", await self.cmd("库存 1=9"))

    async def test_invalid_page_suggests_the_same_saved_or_trial_view(self):
        self.seed()
        await self.cmd("材料 ww 长离 安娜 突破 1-2")
        await self.cmd("保存计划 队伍")
        result = await self.cmd("计划 队伍 图片 第3页 缺口")
        self.assertTrue(result.endswith("/card 计划 队伍 缺口 图片"), result)
        result = await self.cmd("试算 队伍 1-3 2-5 缺口 第9页")
        self.assertTrue(result.endswith("/card 试算 队伍 突破 1-3 2-5 缺口"), result)
        retry = result.split("/card ")[1]
        self.assertIn("试算未保存", await self.cmd(retry))
        self.assertIn("1 → 2 阶", await self.cmd("计划 队伍"))

    async def test_no_retarget_when_a_member_disappears_or_is_held(self):
        path = self.seed()
        await self.cmd("材料 ww 长离 安娜")
        await self.cmd("保存计划 双人")
        self.plugin._atlas_catalog[WW] = catalog_rows([CatalogEntry("1", "长离", is_preview=True)])
        self.assertIn("预告", await self.cmd("计划 双人"))
        self.plugin._atlas_catalog.clear()
        with patch.object(self.plugin._get_adapter(WW), "allows_card_delivery", return_value=False):
            self.assertIn("复核", await self.cmd("计划 双人"))
        path.unlink()
        store_card(self.plugin.paths, profile("长离特别版"))
        self.assertIn("缺失", await self.cmd("计划 双人"))
        self.assertIn("过期", await self.cmd("库存 1=10"))
        self.assertIn("已删除", await self.cmd("删除计划 双人"))

    async def test_failed_newer_request_cannot_revive_an_old_inventory_number(self):
        self.seed()
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed(*_):
            started.set()
            await release.wait()
            return ("chain", [b"obsolete"])

        with patch.object(self.plugin, "_render_personal", side_effect=delayed):
            old = asyncio.create_task(self.cmd("材料 长离 图片"))
            await asyncio.wait_for(started.wait(), 2)
            self.assertIn("没有", await self.cmd("计划 不存在"))
            release.set()
            self.assertIn("已变动", await old)
        self.assertIn("过期", await self.cmd("库存 1=10"))
