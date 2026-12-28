"""独立目录、增量整理、选角隔离和图鉴出图，不访问在线接口。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import CatalogEntry, RuntimePaths, get_adapter
from core.atlas import PAGE_SIZE, AtlasIndex, AtlasQuery, catalog_rows
from core.atlas_view import _avatar, _online_avatar, _thumbnail, atlas_html
from core.choices import Choice, Menu, Menus
from core.paths import GAME_ICONS_DIR
from core.storage import atomic_write_text
from core.sync_result import SyncSnapshot
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _load_main_module, _StopTrackingEvent


def profile(paths, gid, name, **attrs):
    gp = paths.for_game(gid)
    gp.ensure_dirs()
    path = gp.chars_dir / f"{name}.json"
    atomic_write_text(path, json.dumps({"character": {"name": name, **attrs}, "meta": {"game_id": gid}}))
    return path


class AtlasData(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.index = AtlasIndex(get_adapter("zzz"), self.paths)
        self.query = AtlasQuery("zzz", text=True)

    def test_parser(self):
        query = AtlasQuery.parse("zzz", "冰 强攻 S级 第2页 在线 文字".split())
        self.assertEqual(query.filters, ("冰", "强攻", "S级"))
        self.assertEqual(query.command("绝区零"), "/card 图鉴 绝区零 冰 强攻 S级 在线 文字 第2页")
        for invalid in ("0", "第0页", "2 3", "-1", "99" * 50, "冰 /", "第几页"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                AtlasQuery.parse("zzz", invalid.split())

    def test_filters_across_games_do_not_infer_unknown_ranks(self):
        for gid, attrs, query in [
            ("zzz", dict(element="冰", rarity_grade="S", specialty="强攻"), "冰 s 强攻"),
            ("wuthering_waves", dict(element="热熔", rarity=5, weapon_type="迅刀"), "热熔 迅刀 五星"),
            ("endfield", dict(element="自然", rarity=6, op_class="辅助", weapon_type="施术单元"), "6星 自然 辅助"),
            ("nte", dict(element="魂", rarity_grade="S", role="输出", arc_compat="固态"), "魂 输出 S级 固态"),
        ]:
            with self.subTest(game=gid):
                profile(self.paths, gid, "测试角色", **attrs)
                profile(self.paths, gid, "资料未全", element=attrs["element"])
                index = AtlasIndex(get_adapter(gid), self.paths)
                result = index.page(AtlasQuery.parse(gid, query.split()))
                self.assertEqual([x.name for x in result.entries], ["测试角色"])
                self.assertEqual(index.page(AtlasQuery(gid)).total, 2)
        self.assertEqual(catalog_rows([CatalogEntry("1", "未知")])[0].rank, "")

    def test_bounded_index_invalidation_and_removal(self):
        for i in range(32):
            profile(self.paths, "zzz", f"测试{i:02}", element="火")
        with patch.object(SyncSnapshot, "read", wraps=SyncSnapshot.read) as read:
            first = self.index.page(self.query)
            self.assertEqual(first.total, 32)
            self.assertEqual(first.pending, 32 - PAGE_SIZE)
            self.assertEqual(read.call_count, PAGE_SIZE)
            while first.pending:
                old = read.call_count
                if not self.index.advance():
                    break
                self.assertLessEqual(read.call_count - old, 4)
            self.assertEqual(self.index.page(self.query).pending, 0)
            self.assertEqual(read.call_count, 32)
            path = profile(self.paths, "zzz", "测试00", element="以太")
            self.assertFalse(self.index.current(first))
            self.assertIn("以太", self.index.page(self.query).text())
            self.assertEqual(read.call_count, 33)
            path.unlink()
            self.assertEqual(self.index.page(self.query).total, 31)

    def test_bad_files_links_mismatches_and_holds_are_not_selectable(self):
        gp = self.index.gp
        path = profile(self.paths, "zzz", "姓名")
        (gp.chars_dir / "空白.json").write_text("{")
        (gp.chars_dir / "错名.json").write_bytes(path.read_bytes())
        (gp.cards_dir / "错名.png").write_bytes(b"png")
        (gp.cards_dir / "旧卡.png").write_bytes(b"png")
        (gp.cards_dir / ".正在生成.png").write_bytes(b"tmp")
        try:
            (gp.chars_dir / "软链.json").symlink_to(path)
        except OSError:
            pass
        self.assertEqual({e.status for e in self.index.page(self.query).entries}, {"姓名索引", "仅图片"})
        with patch.object(self.index.adapter, "allows_card_delivery", return_value=False):
            self.assertFalse(self.index.page(self.query).entries)

    def test_avatar_binding_and_no_untrusted_paths(self):
        profile(self.paths, "zzz", "角色", avatar_local="assets/chars/其他/avatar.png")
        self.assertIsNone(self.index.page(self.query).entries[0].avatar)
        profile(self.paths, "zzz", "角色", avatar_local="assets/chars/角色/avatar.png")
        row = self.index.page(self.query).entries[0]
        self.assertEqual(row.avatar, self.index.gp.char_assets_dir / "角色" / "avatar.png")
        row.avatar.parent.mkdir(parents=True, exist_ok=True)
        row.avatar.write_bytes((GAME_ICONS_DIR / "zzz.png").read_bytes())
        self.assertTrue(_avatar(row, False, "").startswith("data:image/png;base64,"))
        with patch("core.atlas_view.build_opener") as network:
            for url in ("http://patchwiki.biligame.com/a.png", "https://example.org/a", "file:///a"):
                self.assertFalse(_online_avatar(url, "", 0))
            network.assert_not_called()
        self.assertFalse(_thumbnail(b"x" * (3 * 1024 * 1024 + 1)))

    def test_zzz_catalog_avatars_use_the_official_https_path_only(self):
        domain = "act-upload.mihoyo.com"
        with patch("core.atlas_view.build_opener") as network:
            for url in (f"https://{domain}/other/1.png", f"http://{domain}/nap-obc-indep/1.png",
                        f"https://{domain}/nap-obc-indep/../other/1.png",
                        f"https://{domain}.example.org/nap-obc-indep/1.png"):
                self.assertFalse(_online_avatar(url, "", 0))
            network.assert_not_called()
            opened = network.return_value.open
            opened.return_value.__enter__.return_value.read.return_value = (GAME_ICONS_DIR / "zzz.png").read_bytes()
            url = f"https://{domain}/nap-obc-indep/2026/12/01/example.png"
            self.assertTrue(_online_avatar(url, "", 0).startswith("data:image/png;base64,"))
            request = opened.call_args.args[0]
            self.assertEqual(request.full_url, url)
            self.assertEqual(request.get_header("Referer"), "https://baike.mihoyo.com/")

    def test_menus_bound_and_expire_independently(self):
        choices = (Choice("nte", "测试"),)
        menus = Menus(limit=2)
        with patch("core.choices.time.monotonic", return_value=0) as clock:
            menus.put(("g", "a"), Menu(choices))
            menus.put(("g", "b"), Menu(choices, self.query))
            menus.put(("g", "c"), Menu(choices))
            self.assertIsNone(menus.get(("g", "a")))
            clock.return_value = 30
            self.assertIsNone(menus.get(("g", "c")))
            self.assertIsNotNone(menus.get(("g", "b")))
            clock.return_value = 120
            self.assertIsNone(menus.get(("g", "b")))


class BotAtlas(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mod, saved = _load_main_module(Path(tmp.name), "atlas_plugin")
        self.addCleanup(_restore_modules, saved)
        self.plugin = self.mod.GameCardPlugin(_FakeContext(), config={"enable_auto_sync": False})
        self.addAsyncCleanup(self.plugin.terminate)
        self.paths = self.plugin.paths
        self.gp = self.paths.for_game("zzz")
        self.gp.ensure_dirs()

    async def send(self, cmd, sender="a", session="group:1", alias=False):
        event = _StopTrackingEvent(umo=session, sender_id=sender,
                                   message_str=("/一图流 " if alias else "/card ") + cmd)
        handler = self.plugin.cmd_yituliu_alias if alias else self.plugin.on_card_direct_query
        replies = [r async for r in handler(event)]
        self.assertEqual(len(replies), 1, replies)
        self.assertGreater(event.stop_calls, 0)
        return replies[0][1]

    async def test_pagination_local_numbers_and_sender_isolation(self):
        for i in range(14):
            (self.gp.cards_dir / f"测试{i:02}.png").write_bytes(b"picture")
        text = await self.send("图鉴 zzz 文字", alias=True)
        self.assertIn("1/2", text)
        self.assertNotIn("测试12", text)
        self.assertIn("过期", await self.send("选 1", sender="b"))
        self.assertIn("过期", await self.send("选 1", session="group:2"))
        self.assertIn("2/2", await self.send("下一页"))
        self.assertIn("最后一页", await self.send("下一页"))
        self.assertIn("1 到 2", await self.send("选 3"))
        self.assertTrue((await self.send("选 01")).endswith("测试12.png"))
        self.assertIn("1/2", await self.send("上一页"))
        self.assertTrue((await self.send("选 1", alias=True)).endswith("测试00.png"))
        self.assertIn("超出范围", await self.send("图鉴 绝区零 文字 第5页"))
        self.assertIn("过期", await self.send("选 1"))
        self.assertIsNone(self.mod.CARD_DIRECT_QUERY_PATTERN.fullmatch("1"))

    async def test_ambiguity_keeps_original_mode_and_rechecks_full_name(self):
        for name in ("测试甲", "测试乙"):
            profile(self.paths, "zzz", name, element="火")
        prompt = await self.send("绝区零 测试 状态")
        self.assertIn("30 秒", prompt)
        self.assertIn("01  /card", prompt)
        first = sorted(("测试甲", "测试乙"))[0]
        self.assertIn(first, await self.send("选 1"))
        (self.gp.chars_dir / (first + ".json")).unlink()
        profile(self.paths, "zzz", first + "新", element="火")
        self.assertIn("缺失", await self.send("选 1"))
        self.assertIn("可选列表", await self.send("选 1", sender=""))

    async def test_natural_prompt_and_stale_selection(self):
        for name in ("测试甲", "测试乙"):
            (self.gp.cards_dir / f"{name}.png").write_bytes(b"pic")
        event = _StopTrackingEvent(umo="group:1", sender_id="a", message_str="绝区零测试一图流")
        replies = [r async for r in self.plugin.on_game_card_query(event)]
        self.assertIn("/card 选 1", replies[0][1])
        first = sorted(("测试甲", "测试乙"))[0]
        (self.gp.cards_dir / f"{first}.png").unlink()
        (self.gp.cards_dir / f"{first}新.png").write_bytes(b"pic")
        self.assertIn("资料已变动", await self.send("选 1"))

    async def test_online_and_alias_queries_share_probe_and_never_sync_on_browse(self):
        adapter = self.plugin._get_adapter("zzz")
        items = [CatalogEntry("1", "测试甲", element="冰", raw={"rarity_grade": "S"}),
                 CatalogEntry("2", "测试乙", element="火", is_preview=True)]
        with patch.object(adapter, "probe_catalog_for_runtime", return_value=items) as probe, \
                patch.object(self.plugin, "_sync_single_char_subprocess") as sync:
            match, result = await asyncio.gather(
                self.plugin._lookup_catalog_entry_match("zzz", "测试甲"),
                self.send("图鉴 绝区零 在线 文字"),
            )
            self.assertEqual(match[0], "测试甲")
            self.assertIn("预告", result)
            self.assertIn("未收录", result)
            self.assertIn("测试甲", await self.send("atlas zzz s 冰 online text"))
            self.assertNotIn("测试乙", await self.send("刷新"))
            self.assertIn("请先查完整卡", await self.send("选 1 简"))
            self.assertIn("预告", await self.send("图鉴 zzz 预告 在线 文字"))
            self.assertIn("仍为预告", await self.send("选 1"))
            probe.assert_called_once()
            sync.assert_not_called()

    async def test_timeout_disabled_and_fallback(self):
        profile(self.paths, "zzz", "本地角色", element="冰")
        adapter = self.plugin._get_adapter("zzz")
        with patch.object(adapter, "probe_catalog_for_runtime", side_effect=TimeoutError) as probe:
            text = await self.send("图鉴 zzz 在线 文字")
            self.assertIn("暂时不可用", text)
            self.assertIn("本地角色", text)
            self.plugin.enable_on_demand_sync = False
            self.assertIn("仅展示本地", await self.send("图鉴 zzz 在线 文字"))
            probe.assert_called_once()
        with patch.object(self.mod, "render_quick", side_effect=RuntimeError):
            text = await self.send("图鉴 zzz 冰")
            self.assertIn("本地角色", text)
        self.assertIn("本地角色", await self.send("选 1 状态"))

    async def test_markup_and_changed_during_render(self):
        p = profile(self.paths, "zzz", "测试角色", element="冰")
        page = AtlasIndex(self.plugin._get_adapter("zzz"), self.paths).page(AtlasQuery("zzz"))
        with patch("core.atlas_view._online_avatar", side_effect=AssertionError) as online:
            html = await atlas_html(page, asyncio.Semaphore(2))
            self.assertIn('class="initial"', html)
            self.assertIn("测试角色", html)
            online.assert_not_called()

        def mutate(*args):
            p.write_text("{}")
            return self.gp.cards_dir / "atlas.png"

        with patch.object(self.mod, "render_quick", side_effect=mutate):
            self.assertIn("已变化", await self.send("图鉴 绝区零"))
        self.assertIn("过期", await self.send("选 1"))

    async def test_filtered_first_query_includes_later_profiles(self):
        for i in range(20):
            profile(self.paths, "zzz", f"测试{i:02}", element="火" if i < 19 else "冰")
        text = await self.send("图鉴 zzz 冰 文字")
        self.assertIn("测试19", text)
        self.assertNotIn("正在整理", text)

    async def test_recheck_held_selection_and_worker_teardown(self):
        for i in range(14):
            profile(self.paths, "zzz", f"合成{i}", element="冰")
        text = await self.send("图鉴 zzz 文字")
        self.assertIn("正在整理", text)
        jobs = list(self.plugin._atlas_workers.values())
        self.assertTrue(jobs)
        with patch.object(self.plugin._get_adapter("zzz"), "allows_card_delivery", return_value=False):
            self.assertIn("复核", await self.send("选 1"))
        await self.plugin.terminate()
        self.assertTrue(all(task.done() for task in jobs))
        self.assertIn("过期", await self.send("选 1"))
