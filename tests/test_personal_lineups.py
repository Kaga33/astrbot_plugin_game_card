"""只使用临时用户、会话和离线攻略。"""
from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from core import CatalogEntry, RuntimePaths, get_adapter
from core.atlas import AtlasIndex, catalog_rows
from core.lineup_view import lineup_html, render_lineups
from core.lineups import Lineup, lineups_from_guide, plan
from core.roster import RosterError, RosterStore
from core.storage import atomic_write_text
from tests.test_atlas import profile
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _load_main_module, _StopTrackingEvent
from tests.test_team_identity import _card


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.store = RosterStore(self.paths)
        self.key = ("a:group:private-group-id", "private-member-id")

    def test_isolation_opt_in_and_complete_removal(self):
        self.assertEqual(self.store.read(self.key), {})
        self.assertFalse(self.store.folder.exists())
        self.store.update(self.key, "添加", {"nte": ["异能者·零", "异能者零"]})
        contents = next(self.store.folder.glob("*.json"))
        for raw in self.key:
            self.assertNotIn(raw, contents.name + contents.read_text(encoding="utf-8"))
        self.assertEqual(RosterStore(self.paths).read(self.key), {"nte": ["异能者·零"]})
        self.assertFalse(self.store.read(("other", self.key[1])))
        self.assertFalse(self.store.read((self.key[0], "other")))
        self.store.update(self.key, "清空角色", {})
        self.assertFalse(contents.exists())

    def test_concurrent_writes_never_lose_a_registration(self):
        def add(i):
            RosterStore(self.paths).update(self.key, "添加", {"zzz": [f"测试{i}"]})
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(add, range(16)))
        self.assertCountEqual(self.store.read(self.key)["zzz"], [f"测试{i}" for i in range(16)])

    def test_corruption_and_failed_save(self):
        self.store.update(self.key, "添加", {"nte": ["妮夏"]})
        with patch("core.user_records.durable_write_text", side_effect=OSError), self.assertRaises(OSError):
            self.store.update(self.key, "添加", {"nte": ["早雾"]})
        self.assertEqual(self.store.read(self.key), {"nte": ["妮夏"]})
        path = next(self.store.folder.glob("*.json"))
        path.write_text("bad", encoding="utf-8")
        with self.assertRaisesRegex(RosterError, "备份"):
            self.store.update(self.key, "添加", {"nte": ["早雾"]})
        self.assertFalse(path.exists())
        self.assertEqual(next(self.store.folder.glob("*.corrupt-*")).read_text(), "bad")

    def test_unsafe_scope_and_path(self):
        for scope in (("", "1"), ("group", "")):
            with self.assertRaises(RosterError):
                self.store.read(scope)
        self.store.update(self.key, "添加", {"zzz": ["测试"]})
        path = next(self.store.folder.glob("*.json"))
        target = self.paths.data_dir / "elsewhere.json"
        path.rename(target)
        try:
            path.symlink_to(target)
        except OSError:
            self.skipTest("需要文件链接支持")
        with self.assertRaises(RosterError):
            self.store.read(self.key)

    def test_repeated_game_or_invalid_format_is_preserved_before_any_update(self):
        self.store.folder.mkdir(parents=True)
        original = self.store._path(self.key)
        for raw in ('{"format":1,"games":{"nte":["甲"],"nte":["乙"]}}', '{"format":true,"games":{}}'):
            original.write_text(raw, encoding="utf-8")
            with self.assertRaisesRegex(RosterError, "已备份"):
                self.store.update(self.key, "添加", {"nte": ["丙"]})
            self.assertFalse(original.exists())
            self.assertIn(raw, [p.read_text(encoding="utf-8") for p in self.store.folder.glob("*.corrupt-*")])


class LineupRules(unittest.TestCase):
    def test_do_not_mix_members_or_rank_duplicates(self):
        rows = [Lineup("甲", ("甲", "乙", "丙"), "原队", True),
                Lineup("乙", ("乙", "甲", "丙"), "重复队", True),
                Lineup("乙", ("乙", "戊", "己"), "跨队", True),
                Lineup("甲", ("甲", "丁"), "两人", False)]
        text = plan("鸣潮", rows, ["乙", "戊", "己", "甲", "丁"]).text()
        self.assertNotIn("重复队", text)
        self.assertIn("缺 丙", text)
        self.assertLess(text.index("跨队"), text.index("原队"))
        self.assertIn("协同参考", text)
        self.assertIn("还找不到", plan("鸣潮", rows, ["甲", "乙", "丙", "丁", "戊", "己"], double=True).text())

    def test_two_full_teams_disjoint_even_when_first_choice_overlaps_both(self):
        rows = [Lineup("甲", ("甲", "乙", "庚"), "", True),
                Lineup("甲", ("甲", "丙", "丁"), "", True),
                Lineup("乙", ("乙", "戊", "己"), "", True)]
        result = plan("鸣潮", rows, list("甲乙丙丁戊己庚"), double=True).text()
        self.assertIn("一队　甲 / 丙 / 丁", result)
        self.assertIn("二队　乙 / 戊 / 己", result)
        self.assertNotIn("庚", result)

    def test_rover_forms_require_correct_registration_but_share_a_slot(self):
        def guide(*names):
            members = [{"name": n} for n in names]
            return lineups_from_guide("wuthering_waves", names[0], {"teams": {"items": [{"members": members}]}})

        a = ("长离", "吟霖", "漂泊者-女-衍射")
        b = ("安可", "白芷", "漂泊者-男-湮灭")
        rows = guide(*a) + guide(*b)
        self.assertIn("缺 漂泊者-男-湮灭", plan("鸣潮", rows, a + b[:2]).text())
        result = plan("鸣潮", rows, a + b, double=True)
        self.assertEqual(result.complete, 2)
        self.assertFalse(result.choices)
        self.assertFalse(guide(a[0], a[2], b[2]))

    def test_only_real_members_and_correct_team_size(self):
        for gid, size in (("nte", 4), ("endfield", 4), ("wuthering_waves", 3), ("zzz", 3)):
            members = [{"name": n} for n in list("甲乙丙丁")[:size]]
            data = {"teams": {"items": [{"members": members, "bangboo": {"name": "帮手"}},
                                        {"members": members[1:]}, {"members": members[:1] * 2}]}}
            rows = lineups_from_guide(gid, "甲", data)
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0].full)
            self.assertEqual(rows[0].bangboo, "帮手" if gid == "zzz" else "")
            data["meta"] = {"guide_pending": True}
            self.assertFalse(lineups_from_guide(gid, "甲", data))

    def test_roster_index_rechecks_held_member_and_corrupt_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = get_adapter("endfield")
            index = AtlasIndex(game, RuntimePaths.from_data_dir(tmp))
            index.gp.ensure_dirs()
            path = index.gp.chars_dir / "小刻.json"
            data = _card(game, "小刻", "佩丽卡")
            path.write_text(json.dumps(data))
            self.assertEqual(len(index.lineups()[0]), 1)
            self.assertFalse(index.lineups()[0][0].full)
            with patch.object(game, "allows_card_delivery", side_effect=lambda n, p: n != "佩丽卡"):
                self.assertEqual(index.lineups()[0], [])
            data["character"]["name"] = "不符"
            atomic_write_text(path, json.dumps(data))
            self.assertFalse(index.lineups()[0])
            self.assertFalse(index.lineups("小刻")[0])


class PersonalCommandCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.module, saved = _load_main_module(Path(tmp.name), "personal_game_card")
        self.addCleanup(_restore_modules, saved)
        self.plugin = self.module.GameCardPlugin(_FakeContext(), config={"enable_auto_sync": False})
        self.addAsyncCleanup(self.plugin.terminate)

    async def cmd(self, query, sender="p", group="g", alias=False, message_id=None):
        event = _StopTrackingEvent(umo=group, sender_id=sender,
                                   message_str=("/一图流 " if alias else "/card ") + query)
        if message_id is not None:
            event.message_obj.message_id = message_id
        event.chain_result = lambda chain: ("chain", chain)
        handler = self.plugin.cmd_yituliu_alias if alias else self.plugin.on_card_direct_query
        replies = [r async for r in handler(event)]
        self.assertTrue(event.stop_calls)
        self.assertEqual(len(replies), 1)
        if replies[0][0] == "chain":
            self.assertEqual(len(replies[0][1]), 1)
            return replies[0][1][0]
        self.assertEqual(replies[0][0], "plain")
        self.assertIsInstance(replies[0][1], str)
        return replies[0][1]


class PersonalCommands(PersonalCommandCase):
    async def test_names_and_aliases_atomic_edit_and_delete(self):
        with patch.object(self.plugin, "_refresh_catalog", side_effect=AssertionError):
            reply = await self.cmd("添加 异环 妮夏，鬼郎丸 达芙 达芙蒂尔", alias=True)
            self.assertIn("添加 3 位", reply)
            self.assertIn("早雾", reply)
            self.assertIn("未变", await self.cmd("添加 异环 早雾"))
            self.assertIn("本次未修改", await self.cmd("添加 异环 黑羽 不存在的角色"))
            self.assertNotIn("黑羽", await self.cmd("我的角色 异环"))
            self.assertNotIn("妮夏", await self.cmd("我的角色", sender="q"))
            self.assertNotIn("妮夏", await self.cmd("我的角色", group="h"))
            self.assertIn("删除 1 位", await self.cmd("删除 异环 达芙"))
            self.assertNotIn("达芙蒂尔", await self.cmd("我的角色"))
            self.assertIn("发送者", await self.cmd("我的角色", sender=""))
            self.assertIn("指定", await self.cmd("清空角色"))
            self.assertIn("已清除 2 条", await self.cmd("清空角色 全部"))

    async def test_multiple_games_never_guess_a_shared_name(self):
        for game in ["nte", "zzz"]:
            gp = self.plugin.paths.for_game(game)
            gp.ensure_dirs()
            (gp.cards_dir / "同名角色.png").write_bytes(b"png")
        self.assertIn("多个匹配", await self.cmd("添加 同名角色"))
        self.assertIn("添加 1 位", await self.cmd("添加 zzz 同名角色"))
        self.assertIn("添加 1 位", await self.cmd("添加 nte 同名角色"))
        self.assertIn("多个匹配", await self.cmd("删除 同名角色"))
        self.assertIn("请指定游戏", await self.cmd("我的配队"))
        self.assertIn("已清除 1 条", await self.cmd("清空角色 异环"))
        self.assertIn("绝区零", await self.cmd("我的角色"))
        self.assertNotIn("异环（", await self.cmd("我的角色"))

    async def test_atlas_registration_and_repeated_choice(self):
        entries = [CatalogEntry("1", "角色甲"), CatalogEntry("2", "角色乙"), CatalogEntry("3", "角色丙")]
        with patch.object(self.plugin._get_adapter("zzz"), "probe_catalog_for_runtime", return_value=entries):
            await self.cmd("图鉴 zzz 在线 文字")
            self.assertIn("请先打开图鉴", await self.cmd("登记 1", sender="q"))
            self.assertIn("本次未修改", await self.cmd("登记 1 4"))
            self.assertIn("添加 2 位", await self.cmd("登记 01，02"))
            self.assertIn("未变", await self.cmd("登记 2"))
            self.assertIn("绝区零（2）", await self.cmd("我的角色"))
            with patch.object(self.plugin._get_adapter("zzz"), "allows_card_delivery", return_value=False):
                self.assertIn("复核", await self.cmd("登记 3"))
                self.assertIn("复核", await self.cmd("添加 zzz 角色丙"))
                self.assertIn("删除 1 位", await self.cmd("删除 zzz 角色乙"))

    async def test_preview_registration_and_empty_scope(self):
        entries = [CatalogEntry("1", "未开放角色", is_preview=True)]
        with patch.object(self.plugin._get_adapter("zzz"), "probe_catalog_for_runtime", return_value=entries):
            await self.cmd("图鉴 zzz 在线 文字")
            self.assertIn("预告", await self.cmd("登记 1"))
            self.assertIn("预告", await self.cmd("添加 绝区零 未开放角色"))
            self.assertIn("无法确认", await self.cmd("添加 妮夏", group=""))
            self.assertNotIn("未开放角色", await self.cmd("我的角色"))

    async def test_unrecognized_name_points_to_the_right_catalog_without_requesting_it(self):
        with patch.object(self.plugin, "_refresh_catalog", side_effect=AssertionError):
            text = await self.cmd("添加 鸣潮 未知测试角色")
            self.assertIn("/card 图鉴 鸣潮 在线 文字", text)
            self.plugin.enable_on_demand_sync = False
            self.assertNotIn("在线", await self.cmd("添加 鸣潮 未知测试角色"))
            self.assertFalse(self.plugin._rosters.folder.exists())

    async def test_personal_atlas_scope_and_refresh(self):
        for name, element in (("示例甲", "冰"), ("示例乙", "冰"), ("示例丙", "火")):
            profile(self.plugin.paths, "zzz", name, element=element, rarity_grade="S")
        await self.cmd("添加 绝区零 示例甲 示例丙")
        registered = await self.cmd("图鉴 zzz 已登记 冰 S级 文字")
        self.assertIn("示例甲", registered)
        self.assertNotIn("示例乙", registered)
        self.assertNotIn("示例丙", registered)
        self.assertNotIn("/card 登记 1", registered)
        for msg in (await self.cmd("图鉴 zzz 已登记 文字", sender="q"),
                    await self.cmd("图鉴 zzz 已登记 文字", group="h")):
            self.assertIn("/card 我的角色 绝区零", msg)
            self.assertNotIn("示例甲", msg)
        self.assertIn("无法确认", await self.cmd("图鉴 zzz 未登记 文字", sender=""))
        self.assertIn("只能选一个", await self.cmd("图鉴 zzz 已登记 未登记"))
        missing = await self.cmd("图鉴 zzz 未登记 文字")
        self.assertIn("示例乙", missing)
        self.assertNotIn("示例甲", missing)
        self.assertIn("示例乙", await self.cmd("登记 1"))
        self.assertIn("没有符合", await self.cmd("刷新"))
        await self.cmd("图鉴 zzz 已登记 文字")
        await self.cmd("清空角色 全部")
        self.assertIn("请先打开图鉴", await self.cmd("登记 1"))

    async def test_personal_atlas_uses_no_external_or_shared_images(self):
        entries = [CatalogEntry(str(i), f"角色{i:02}", icon_url="https://patchwiki.biligame.com/a.png")
                   for i in range(14)]
        with patch.object(self.plugin._get_adapter("zzz"), "probe_catalog_for_runtime", return_value=entries), \
                patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_panel", return_value=b"PNG") as render, \
                patch.object(self.module, "render_quick", side_effect=AssertionError) as shared, \
                patch("core.atlas_view._online_avatar", side_effect=AssertionError) as remote:
            self.assertEqual(await self.cmd("图鉴 zzz 在线 未登记"), b"PNG")
            self.assertIn("角色00", render.call_args.args[0])
            self.assertEqual(await self.cmd("下一页"), b"PNG")
            self.assertIn("角色13", render.call_args.args[0])
            self.assertNotIn("角色00", render.call_args.args[0])
            self.assertIn("角色12", await self.cmd("登记 1"))
            self.assertEqual(await self.cmd("图鉴 zzz 在线 已登记"), b"PNG")
            self.assertNotIn("角色13", render.call_args.args[0])
            self.assertIn("角色12", render.call_args.args[0])
            self.assertNotIn("/card 登记 1", render.call_args.args[0])
            shared.assert_not_called()
            remote.assert_not_called()

    async def test_do_not_send_changed_personal_atlas(self):
        profile(self.plugin.paths, "nte", "妮夏")
        await self.cmd("添加 异环 妮夏")

        def remove(_html):
            self.plugin._rosters.update(("g", "p"), "清空角色", {})
            return b"old"

        with patch.object(self.module.Comp.Image, "fromBytes", create=True), \
                patch.object(self.module, "render_panel", side_effect=remove):
            self.assertIn("角色库已更新", await self.cmd("图鉴 异环 已登记"))
            self.assertIn("请先打开图鉴", await self.cmd("登记 1"))

    async def test_lineup_pages_are_numbered_after_sorting_and_deduplication(self):
        await self.cmd("添加 异环 妮夏")
        rows = [Lineup("妮夏", ("妮夏", "甲", "乙", f"队员{i}"), f"队伍{i}", True) for i in range(1, 9)]
        with patch.object(AtlasIndex, "lineups", return_value=([rows[0], *rows], 0)):
            first = await self.cmd("我的配队 异环")
            self.assertIn("/card 我的配队 异环 第2页", first)
            self.assertIn("6. 妮夏 · 队伍6", first)
            self.assertNotIn("队伍7", first)
            second = await self.cmd("我的配队 异环 第2页 文字")
            self.assertIn("7. 妮夏 · 队伍7", second)
            self.assertNotIn("队伍6", second)
            self.assertIn("页码超出范围", await self.cmd("我的配队 第3页"))
            self.assertIn("正整数", await self.cmd("我的配队 第0页"))
            self.assertIn("只能指定一次", await self.cmd("我的配队 第1页 第2页"))
            self.assertIn("只能指定一次", await self.cmd("我的配队 文字 图片"))
            self.assertIn("只展示一组", await self.cmd("双队 第2页"))
            html = lineup_html(self.plugin.paths.for_game("nte"), plan("异环", rows, ["妮夏"], owner="妮夏"))
            self.assertIn("/card 我的配队 异环 妮夏 第2页 图片", html)

    async def seed_guide(self):
        from tests.test_nte_cn_guide import TestDomesticGuide

        fixture = TestDomesticGuide()
        fixture.setUp()
        try:
            card, _ = fixture._sync(prydwen=False)
        finally:
            fixture.doCleanups()
        gp = self.plugin.paths.for_game("nte")
        gp.ensure_dirs()
        path = gp.chars_dir / "妮夏.json"
        path.write_text(json.dumps(card), encoding="utf-8")
        self.assertIn("添加 4 位", await self.cmd("添加 异环 妮夏 达芙蒂尔 黑羽 伊洛伊"))
        return path

    async def test_real_guide_text_commands_and_default_game(self):
        await self.seed_guide()
        with patch.object(self.plugin, "_refresh_catalog", side_effect=AssertionError):
            for cmd in ("我的配队 妮夏", "我的配队 异环 文字", "我的配队", "我的配队 异环 妮夏 图片"):
                text = await self.cmd(cmd)
                self.assertIn("有 1 套队伍已集齐", text)
                self.assertLess(text.index("治疗续航队｜已集齐"), text.index("黯星增伤队｜缺 早雾"))
            self.assertIn("先查完整卡", await self.cmd("我的配队 早雾"))
            self.assertIn("添加 1 位", await self.cmd("添加 早雾"))
            double = await self.cmd("双队 异环 图片")
            self.assertIn("有 2 套队伍已集齐", double)
            self.assertIn("还找不到", double)
            self.assertIn("请先登记", await self.cmd("我的配队", sender="q"))

    async def test_known_preview_member_is_not_recommended(self):
        await self.seed_guide()
        self.plugin._atlas_catalog["nte"] = catalog_rows([CatalogEntry("1", "早雾", is_preview=True)])
        text = await self.cmd("我的配队 妮夏")
        self.assertIn("治疗续航队", text)
        self.assertNotIn("早雾", text)

    async def test_image_choice_and_plain_fallback(self):
        await self.seed_guide()
        with patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_lineups", return_value=b"PNG") as render:
            self.assertEqual(await self.cmd("我的配队 图片"), b"PNG")
            self.assertEqual(render.call_args[0][1].complete, 1)
            other = self.plugin.paths.for_game("zzz")
            other.ensure_dirs()
            (other.cards_dir / "妮夏.png").write_bytes(b"test")
            await self.cmd("添加 绝区零 妮夏")
            choices = await self.cmd("我的配队 妮夏 图片")
            self.assertIn("/card 我的配队 异环 妮夏 图片", choices)
            pick = next(line[:2] for line in choices.splitlines() if "/card 我的配队 异环" in line)
            self.assertEqual(await self.cmd("选 " + pick), b"PNG")
            await self.cmd("删除 绝区零 妮夏")
            self.assertEqual(render.call_args[0][1].owner, "妮夏")
            render.side_effect = RuntimeError("缺少浏览器")
            self.assertIn("缺 早雾", await self.cmd("我的配队 图片"))
            self.assertEqual(render.call_count, 3)
            self.assertIn("缺 早雾", await self.cmd("我的配队 文字"))
            self.assertEqual(render.call_count, 3)

    async def test_do_not_send_changed_data_even_when_rendering_failed(self):
        path = await self.seed_guide()
        def replace_guide(gp, result):
            path.write_text("{}", encoding="utf-8")
            raise RuntimeError()

        with patch.object(self.module.Comp.Image, "fromBytes", create=True), \
                patch.object(self.module, "render_lineups", side_effect=replace_guide):
            self.assertIn("攻略已更新", await self.cmd("我的配队 妮夏 图片"))

    async def test_do_not_send_image_after_deletion(self):
        await self.seed_guide()
        def remove(gp, result):
            self.plugin._rosters.update(("g", "p"), "清空角色", {})
            return b"old"

        with patch.object(self.module.Comp.Image, "fromBytes", create=True), \
                patch.object(self.module, "render_lineups", side_effect=remove):
            self.assertIn("角色库已更新", await self.cmd("我的配队 图片"))
            self.assertNotIn("妮夏", await self.cmd("我的角色"))


class LineupImage(unittest.TestCase):
    def test_only_bound_local_avatars_and_memory_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("nte")
            row = Lineup("甲", ("甲", "乙", "丙", "丁"), "<测试>", True, avatars=(
                "assets/chars/甲/avatar.png", "assets/chars/丙/avatar.png",
                "https://example.org/chars/丙/avatar.png", "../avatar.png",
            ))
            result = plan("异环", [row], ["甲", "乙"])
            with patch("core.lineup_view._local_avatar", return_value="verified") as read:
                html = lineup_html(gp, result)
                read.assert_called_once_with(gp.char_assets_dir / "甲" / "avatar.png")
            self.assertIn("缺 丙、丁", html)
            self.assertIn("&lt;测试&gt;", html)
            self.assertNotIn("example.org", html)
            self.assertEqual(html.count("未登记"), 2)
            with patch("core.lineup_view.render_panel", return_value=b"PNG") as render:
                self.assertEqual(render_lineups(gp, result), b"PNG")
                self.assertEqual(len(render.call_args.args), 1)
            self.assertFalse(list(Path(tmp).rglob("*.png")))
