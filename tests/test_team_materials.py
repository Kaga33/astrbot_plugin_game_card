"""从个人配队到材料页，验证队号、可见性、顺序以及异步读写冲突。"""
from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import patch

from core import CatalogEntry, get_adapter
from core.atlas import AtlasIndex, catalog_rows
from core.choices import ATLAS_TTL
from core.lineups import Lineup
from tests.test_materials import profile, store_card
from tests.test_personal_lineups import PersonalCommandCase
from tests.test_team_identity import _card


class TeamMaterialsCommands(PersonalCommandCase):
    def seed(self, name, mate, factor=1):
        data = _card(get_adapter("endfield"), name, mate)
        mats = data["materials"]
        mats["elite_materials"] = [{"name": "折金票", "count": 15 * factor}]
        mats["steps"] = {"elite_materials": {
            "精英化": [{"折金票": (2**i) * factor} for i in range(4)],
        }}
        return store_card(self.plugin.paths, data)

    async def open_team(self):
        path = self.seed("小刻", "佩丽卡")
        self.assertIn("添加 1 位", await self.cmd("添加 终末地 小刻"))
        result = await self.cmd("我的配队 终末地 小刻")
        self.assertIn("协同参考 · 缺 佩丽卡", result)
        self.assertIn("/card 队伍材料 1", result)
        return path

    async def test_only_missing_local_teammate_requires_lookup_never_silent_skip(self):
        with patch.object(self.plugin, "_refresh_catalog", side_effect=AssertionError):
            await self.open_team()
            self.seed("佩丽卡特别版", "小刻")
            self.assertIn("/card 明日方舟：终末地 佩丽卡", await self.cmd("队伍材料 1 突破 1-3"))
            self.assertIn("过期", await self.cmd("库存 1=2"))
            self.assertIn("折金票　需 6", await self.cmd("队伍材料 01 已登记 突破 1-3", alias=True))
            self.assertIn("折金票=6", await self.cmd("库存 1=6"))
            self.assertIn("全部备齐", await self.cmd("缺口"))
            self.seed("佩丽卡", "小刻", factor=10)
            text = await self.cmd("队伍材料 1 精英化 1-3 2-4")
            self.assertIn("小刻 1→3 阶、佩丽卡 2→4 阶", text)
            self.assertIn("折金票　需 126　有 6　缺 120", text)
            self.assertIn("需 126", await self.cmd("刷新"))
            self.assertIn("过期", await self.cmd("选 1"))
            self.assertIn("图鉴", await self.cmd("登记 1"))
            self.assertIn("队员由配队编号确定", await self.cmd("队伍材料 1 其他人"))
            self.assertIn("过期", await self.cmd("库存 1=5"))

    async def test_team_plan_saves_exact_members_and_outlives_the_team_page(self):
        path = await self.open_team()
        self.seed("佩丽卡", "小刻", factor=10)
        self.assertIn("折金票　需 126", await self.cmd("队伍材料 1 精英化 1-3 2-4"))
        self.assertIn("已保存", await self.cmd("保存计划 升阶"))
        await self.cmd("库存 1=120")
        await self.cmd("清空角色 全部")
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("teams")
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertIn("过期", await self.cmd("队伍材料 1"))
        with patch.object(AtlasIndex, "lineups", side_effect=AssertionError):
            text = await self.cmd("计划 升阶 缺口")
            self.assertIn("小刻 1→3 阶、佩丽卡 2→4 阶", text)
            self.assertIn("有 120　缺 6", text)

    async def test_scoped_old_page_and_invalid_command_cannot_be_reused(self):
        await self.open_team()
        for sender, group in (("other", "g"), ("p", "other"), ("", "g"), ("p", "")):
            self.assertIn("过期", await self.cmd("队伍材料 1", sender=sender, group=group))
        self.assertIn("队号", await self.cmd("队伍材料"))
        self.assertIn("队号", await self.cmd("队伍材料 0"))
        self.assertIn("输入过长", await self.cmd("队伍材料 " + "1" * 5000))
        self.assertIn("可选队号", await self.cmd("队伍材料 2"))
        with patch("core.choices.time.monotonic", return_value=time.monotonic() + ATLAS_TTL + 1):
            self.assertIn("过期", await self.cmd("队伍材料 1 已登记"))
        await self.cmd("我的配队 终末地 小刻")
        self.assertIn("正整数", await self.cmd("我的配队 终末地 第0页"))
        self.assertIn("过期", await self.cmd("队伍材料 1 已登记"))
        await self.cmd("我的配队 终末地 小刻")
        self.assertIn("删除 1 位", await self.cmd("删除 终末地 小刻"))
        self.assertIn("过期", await self.cmd("队伍材料 1 已登记"))

    async def test_absolute_numbers_repeated_picks_and_latest_page(self):
        store_card(self.plugin.paths, profile())
        self.assertIn("添加 1 位", await self.cmd("添加 鸣潮 长离"))
        rows = [Lineup("长离", ("长离", "安娜", f"队员{i}"), f"队伍{i}", True) for i in range(1, 9)]
        with patch.object(AtlasIndex, "lineups", return_value=(rows, 0)) as lookup:
            self.assertIn("/card 队伍材料 7", await self.cmd("我的配队 ww 第2页"))
            self.assertIn("可选队号为 7、8", await self.cmd("队伍材料 1 已登记"))
            self.assertIn("/card 鸣潮 安娜\n/card 鸣潮 队员7", await self.cmd("队伍材料 7"))
            self.assertIn("需 12", await self.cmd("队伍材料 7 已登记 突破 2-4"))
            self.assertIn("需 24", await self.cmd("队伍材料 8 突破 3-5 已登记"))
            self.assertEqual(lookup.call_args.args, ("长离",))
            self.assertIn("队伍材料 1", await self.cmd("我的配队 ww"))
            self.assertIn("可选队号", await self.cmd("队伍材料 7 已登记"))
            self.assertIn("过期", await self.cmd("库存 1=4"))

    async def test_double_teams_and_bangboo_excluded(self):
        names = tuple(f"角色{i}" for i in range(6))
        self.plugin._rosters.update(("g", "p"), "添加", {"zzz": names})
        for name in names:
            store_card(self.plugin.paths, profile(name, "zzz"))
        rows = [Lineup(group[0], group, "", True, bangboo="助手") for group in (names[:3], names[3:])]
        with patch.object(AtlasIndex, "lineups", return_value=(rows, 0)), \
                patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True), \
                patch.object(self.module, "render_lineups", return_value=b"teams"), \
                patch.object(self.module, "render_materials", return_value=b"items") as render:
            self.assertEqual(b"teams", await self.cmd("双队 zzz 图片"))
            self.assertEqual(b"items", await self.cmd("队伍材料 一队 图片"))
            self.assertEqual(names[:3], render.call_args.args[1].query.names)
            self.assertIn("角色3、角色4、角色5", await self.cmd("队伍材料 2"))
            self.assertIn("需 489", await self.cmd("队伍材料 二队"))
            self.assertIn("可选队号为 1、2", await self.cmd("队伍材料 3"))

    async def test_guide_replacement_and_preview_even_for_excluded_member(self):
        path = await self.open_team()
        data = json.loads(path.read_text(encoding="utf-8"))
        data["teams"]["items"][0]["members"].reverse()
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertIn("已更新", await self.cmd("队伍材料 1 已登记"))
        await self.cmd("我的配队 终末地 小刻")
        self.plugin._atlas_catalog["endfield"] = catalog_rows([CatalogEntry("1", "佩丽卡", is_preview=True)])
        self.assertIn("已更新", await self.cmd("队伍材料 1 已登记"))
        self.plugin._atlas_catalog.clear()
        await self.cmd("我的配队 终末地 小刻")
        with patch.object(self.plugin._get_adapter("endfield"), "allows_card_delivery",
                          side_effect=lambda name, paths: name != "佩丽卡"):
            self.assertIn("已更新", await self.cmd("队伍材料 1 已登记"))

    async def test_stale_image_never_rebinds_the_next_team_page(self):
        await self.open_team()
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed(*args):
            started.set()
            await release.wait()
            return ("chain", [b"stale"])

        with patch.object(self.plugin, "_render_personal", side_effect=delayed):
            for query in ("我的配队 终末地 小刻 图片", "队伍材料 1 已登记 图片"):
                started.clear()
                release.clear()
                old = asyncio.create_task(self.cmd(query))
                await asyncio.wait_for(started.wait(), 2)
                self.assertIn("小刻", await self.cmd("我的配队 终末地 小刻"))
                release.set()
                self.assertIn("已更新", await old)
                self.assertIn("需 15", await self.cmd("队伍材料 1 已登记 精英化"))

    async def test_roster_change_mid_render_suppresses_personal_materials(self):
        await self.open_team()

        def clear(*args):
            self.plugin._rosters.update(("g", "p"), "清空角色", {})
            return b"old"

        with patch.object(self.module.Comp.Image, "fromBytes", create=True), \
                patch.object(self.module, "render_materials", side_effect=clear):
            self.assertIn("角色库已更新", await self.cmd("队伍材料 1 已登记 图片"))
        self.assertIn("过期", await self.cmd("库存 1=5"))
