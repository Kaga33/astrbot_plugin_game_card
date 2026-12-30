"""原神、星铁的速查与个人配队。全部为合成资料，只写入临时用户目录。"""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import patch

from core import CatalogEntry, RuntimePaths, get_adapter
from core.aliases import normalize_key
from core.games.genshin import guide
from core.lineup_view import lineup_html
from core.lineups import lineups_from_guide, plan
from core.material_steps import active_groups
from core.quick_card import quick_html, summarize
from tests.test_materials import store_card
from tests.test_personal_lineups import PersonalCommandCase


GI = ("雷电将军", "旅行者·草", "行秋", "班尼特")
SR = ("黄泉", "开拓者·同谐", "佩拉", "加拉赫")


def _team(names):
    return {"members": [{"name": name} for name in names]}


def _lineups(game, names):
    return lineups_from_guide(game, names[0], {"teams": {"items": [_team(names)]}})


def _card(game, names):
    gi = game == "genshin"
    skills = ("普通攻击", "元素战技", "元素爆发") if gi else ("普攻", "战技", "终结技", "天赋")
    stats = ("时之沙", "空之杯", "理之冠") if gi else ("躯干", "脚部", "位面球", "连结绳")
    identity = {"entry_id": "2404" if gi else "2300", "avatar_id": "10000052" if gi else "1308"}
    hero = {**identity, "name": names[0], "element": "雷", "rarity": 5, "avatar_local": "头像", "portrait_stand_local": "立绘",
            "weapon_type" if gi else "path": "长柄武器" if gi else "虚无",
            "constellations" if gi else "eidolons": [
                {"node_num": n, "title": f"节点{n}", "summary": "说明"} for n in range(6, 0, -1)]}
    if not gi:
        hero["special_eidolon"] = {"title": "特别节点", "summary": "测试"}
    sets = ([{"name": "套装甲", "kind": "限定条件", "pieces": 4}] if gi else
            [{"name": "套装乙", "kind": "隧洞遗器", "pieces": 4}, {"name": "套装丙", "kind": "位面饰品", "pieces": 2}])
    card = {
        "character": hero,
        "meta": {**identity, "game_id": game, "schema_version": 1, "profile_name": names[0],
                 "guide_sources": [{"name": "离线测试", "url": "https://example.invalid/guide"}],
                 "build_role": "示例流派" if gi else ""},
        "skills": {"priority_text": "元素爆发≥元素战技" if gi else "终结技 > 战技 = 天赋",
                   "priority": [{"slot": skill, "name": "测试技能", "summary": "测试效果"} for skill in skills]},
        "weapons" if gi else "light_cones": {"items": [{"name": "示例武器" if gi else "示例光锥",
                                                        "note": "可选武器" if gi else "叠影5阶"}]},
        "artifacts" if gi else "relics": {"sets": sets, "sub_stats": ["暴击率 = 暴击伤害", "攻击力百分比"],
                                          "main_stats": [{"slot": s, "stat": "主属性"} for s in stats]},
        "teams": {"items": [_team(names)]},
        "materials": {"steps": {}},
    }
    for group in active_groups(game, card):
        steps = {s: [{"测试材料": 1}] * (group.end - group.start) for s in group.slots}
        steps.update({s: [{"测试材料": 1}] for s in group.extras})
        card["materials"]["steps"][group.key] = steps
        card["materials"][group.key] = [{"name": "测试材料", "count": sum(map(len, steps.values()))}]
    return card


class HoyoQuickAndLineups(unittest.TestCase):
    def test_unverified_team_hides_only_its_advice_when_build_is_sourced(self):
        data = _card("genshin", GI)
        data["meta"]["team_source"] = "Genshin-Builds"
        adapter = get_adapter("genshin")
        for mode in ("简", "文字", "配队", "状态"):
            summary = summarize(adapter, data, mode)
            self.assertEqual(summary.state, "待复核")
            self.assertIn("配队", summary.text())
            self.assertIn("命座", summary.text())
            self.assertNotIn(GI[2], summary.text())
            if mode in ("简", "文字"):
                self.assertIn("示例武器", summary.text())
                self.assertIn(data["skills"]["priority_text"], summary.text())
        self.assertNotIn("未在已收录队伍", summarize(adapter, data, "配队", GI[1]).text())
        self.assertFalse(lineups_from_guide("genshin", GI[0], data))
        data["meta"].pop("guide_sources")
        self.assertNotIn("示例武器", summarize(adapter, data, "简").text())

    def test_genshin_team_notes_follow_the_right_members_in_every_quick_mode(self):
        data = _card("genshin", GI)
        data["meta"]["team_source"] = "Genshin-Builds"
        data["skills"]["rotation"] = "示例手法"
        data["teams"]["items"] = [
            {**_team((*GI[:3], name)), "tag": "雷电将军 · 主输出", "note": f"示例命座　{name} 2 命"}
            for name in ("班尼特", "菲谢尔", "香菱", "久岐忍")
        ]
        adapter = get_adapter("genshin")
        short = summarize(adapter, data, "简")
        self.assertIn(("队内定位", "雷电将军 · 主输出"), short.rows)
        for content in (short.text(), quick_html(short, "genshin")):
            self.assertIn("雷电将军 · 主输出", content)
            self.assertIn("班尼特 2 命", content)
            self.assertNotIn("菲谢尔", content)
        for mode in ("文字", "配队"):
            text = summarize(adapter, data, mode).text()
            self.assertEqual(text.count("示例命座"), 4)
            self.assertIn("久岐忍 2 命", text)
        filtered = summarize(adapter, data, "配队", "班尼特").text()
        self.assertNotIn("班尼特", filtered)
        self.assertIn("菲谢尔 2 命", filtered)

    def test_personal_single_and_double_keep_owner_once_and_example_constellations(self):
        first = ("纳西妲", "久岐忍", "托马", "夜兰")
        second = ("雷电将军", "行秋", "香菱", "班尼特")
        rows = []
        for names, role in ((first, "副输出"), (second, "主输出")):
            team = {**_team(names), "tag": f"{names[0]} · {role}", "note": f"示例命座　{names[1]} 2 命"}
            rows.extend(lineups_from_guide("genshin", names[0], {"teams": {"items": [team]}}))
        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("genshin")
            for result in (plan("原神", rows, first + second), plan("原神", rows, first + second, double=True),
                           plan("原神", rows[:1], first, owner=first[0])):
                for content in (result.text(), lineup_html(gp, result)):
                    self.assertIn("纳西妲 · 副输出", content)
                    self.assertIn("久岐忍 2 命", content)
                    self.assertNotIn("纳西妲 · 纳西妲", content)
                    if not result.owner:
                        self.assertIn("雷电将军 · 主输出", content)
                        self.assertIn("行秋 2 命", content)

    def test_star_rail_keeps_existing_mode_label_and_detail_only_note(self):
        card = _card("hsr", SR)
        card["teams"]["items"][0].update(tag="混沌回忆", note="示例说明")
        adapter = get_adapter("hsr")
        self.assertIn("示例说明", summarize(adapter, card, "配队").text())
        for mode in ("简", "文字"):
            text = summarize(adapter, card, mode).text()
            self.assertIn("混沌回忆", text)
            self.assertNotIn("示例说明", text)
        rows = lineups_from_guide("hsr", SR[0], card)
        personal = plan("星铁", rows, SR).text()
        self.assertIn("黄泉 · 混沌回忆", personal)
        self.assertNotIn("示例说明", personal)

    def test_builds_group_slots_and_preserve_conditions(self):
        for game, names, labels in (
            ("genshin", GI, ("示例流派", "武器", "圣遗物", "套装甲 ×4（限定条件）", "空之杯 主属性")),
            ("hsr", SR, ("示例光锥（叠影5阶）", "隧洞遗器　套装乙 ×4", "位面饰品　套装丙 ×2", "连结绳 主属性")),
        ):
            with self.subTest(game=game):
                data = _card(game, names)
                adapter = get_adapter(game)
                build = summarize(adapter, data, "配装").text()
                for label in (*labels, "暴击率 = 暴击伤害 > 攻击力百分比"):
                    self.assertIn(label, build)
                self.assertNotIn("节点", build)
                quick = summarize(adapter, data, "简")
                self.assertEqual(quick.state, "攻略就绪", quick.text())
                self.assertIn("命之座" if game == "genshin" else "星魂", quick.text())
                self.assertIn("1·节点1 / 2·节点2", quick.text())
                self.assertIn("1·节点1", quick_html(quick, game))
                self.assertEqual("奇缘星魂　特别节点" in quick.text(), game == "hsr")
                self.assertIn(data["skills"]["priority_text"], quick.text())

    def test_incomplete_data_and_unverified_recommendations(self):
        adapter = get_adapter("hsr")
        data = _card("hsr", SR)
        data["relics"]["sets"].pop()
        data["character"]["eidolons"][0]["node_num"] = 5
        data["character"]["eidolons"][-1]["title"] = "1魂"
        data["light_cones"]["items"].append({"name": "待补充"})
        data["relics"]["main_stats"][-1]["stat"] = "未知"
        state = summarize(adapter, data, "状态").text()
        for label in ("资料待补齐", "位面饰品", "星魂"):
            self.assertIn(label, state)
        text = summarize(adapter, data, "文字").text()
        self.assertNotIn("位面饰品", text)
        self.assertNotIn("5·", text)
        self.assertNotIn("1魂", text)
        self.assertNotIn("待补充", text)
        self.assertNotIn("连结绳 未知", text)
        self.assertIn("4·节点4", text)
        data["meta"]["guide_sources"][0].pop("url")
        text = summarize(adapter, data, "简").text()
        self.assertIn("待复核", text)
        self.assertNotIn("示例光锥", text)
        data["meta"]["overrides_applied"] = ["测试"]
        self.assertIn("示例光锥", summarize(adapter, data, "简").text())
        data["light_cones"]["items"][0]["name"] = "Example Weapon"
        self.assertNotIn("Example Weapon", summarize(adapter, data, "简").text())

    def test_quick_filters_incomplete_conflicting_and_held_teams(self):
        for game, names in (("genshin", GI), ("hsr", SR)):
            adapter = get_adapter(game)
            data = _card(game, names)
            data["teams"]["items"].extend([_team(names[:3]), _team((*names[:2], names[1] + "（女）", names[3]))])
            self.assertEqual(summarize(adapter, data, "配队").text().count(" / "), 3)
            for previews in ({normalize_key(names[2])}, {normalize_key(names[1] + "（男）")}):
                self.assertNotIn(names[2], summarize(adapter, data, "配队", previews=previews).text())
            self.assertNotIn(names[2], summarize(adapter, data, "配队", names[1] + "（女）").text())
            self.assertFalse(_lineups(game, names[:3]))
            self.assertFalse(_lineups(game, (*names[:2], names[1] + "（女）", names[3])))
            self.assertFalse(_lineups(game, (names[0], names[1].split("·")[0], *names[2:])))
            self.assertFalse(_lineups(game, (names[0], " " + names[1], *names[2:])))
            data["meta"]["guide_pending"] = True
            self.assertFalse(lineups_from_guide(game, names[0], data))

    def test_protagonist_needs_exact_path_and_unique_registration(self):
        for game, names, wrong in (("genshin", GI, "旅行者·火（女）"), ("hsr", SR, "开拓者·记忆（女）")):
            first, hero, third, fourth = names
            rows = _lineups(game, names)
            exact = (first, hero + "（女）", third, fourth)
            result = plan(game, rows + _lineups(game, exact), exact)
            self.assertEqual((result.complete, result.total), (1, 1))
            bound, missing = result.choices[0]
            self.assertEqual(bound.members, exact)
            self.assertEqual(bound.original, rows[0])
            self.assertFalse(missing)
            for roster in ((first, wrong, third, fourth), (*exact, hero + "（男）"), names):
                uncertain = plan(game, rows, roster)
                self.assertEqual(uncertain.complete, 0)
                self.assertEqual(uncertain.choices[0][1], (hero,))
            self.assertFalse(plan(game, _lineups(game, exact), (first, hero + "（男）", third, fourth)).complete)

    def test_shared_slots_block_double_teams_without_merging_independent_units(self):
        for game, left, right, can_pair in (
            ("genshin", "旅行者·风（女）", "旅行者·草（男）", False),
            ("hsr", "开拓者·同谐（女）", "开拓者·记忆（女）", False),
            ("hsr", "三月七", "仙舟三月七", False),
            ("hsr", "丹恒", "丹恒·饮月", True),
        ):
            a, b = ("甲", left, "乙", "丙"), ("丁", right, "戊", "己")
            result = plan(game, _lineups(game, a) + _lineups(game, b), a + b, double=True)
            self.assertEqual(result.complete, 2)
            self.assertEqual(bool(result.choices), can_pair)
            self.assertEqual(bool(_lineups(game, ("甲", left, right, "乙"))), can_pair)

    def test_genshin_source_keeps_element_without_choosing_gender(self):
        roster = [CatalogEntry(str(i), name, is_preview=False)
                  for i, name in enumerate([GI[0], *GI[2:], "旅行者·草（女）", "旅行者·草（男）"])]
        crumb = {"name": GI[0], "item": guide._BUILDS + "raiden_shogun"}
        schema = json.dumps({"@type": "BreadcrumbList", "itemListElement": [crumb]})
        html = (f'<script type="application/ld+json">{schema}</script>'
                '<section id="teams"><article><div class="guide-members">')
        for entry, role, element in zip((roster[0], roster[3], roster[1], roster[2]),
                                        ("Main DPS", "Sub DPS", "Sub DPS", "Support"),
                                        ("Electro", "Dendro", "Hydro", "Pyro")):
            slug, name = guide._builds_identity(entry)
            html += (f'<a href="/cn/character/{slug}"><p><small>{role}</small><span>{name}</span>'
                     f'<small>{element}</small></p></a>')
        html += "</div></article></section>"
        self.assertEqual(guide._teams(roster[0], roster, html),
                         [{**_team(GI), "tag": "雷电将军 · 主输出", "note": ""}])
        self.assertFalse(guide._teams(roster[0], roster, html.replace("traveler_dendro", "traveler_geo")))
        roster.append(CatalogEntry("5", "旅行者·岩（男）", is_preview=False))
        conflict = html.replace("xingqiu", "traveler_geo").replace("行秋", "旅行者 (岩)")
        self.assertFalse(guide._teams(roster[0], roster, conflict))


class HoyoTeamCommands(PersonalCommandCase):
    async def seed(self, game, names, *variants):
        card = _card(game, names)
        store_card(self.plugin.paths, card)
        roster = [names[0], *names[2:], *variants]
        for name in roster[1:]:
            store_card(self.plugin.paths, {"character": {"name": name}, "meta": {"game_id": game},
                                           "materials": card["materials"]})
        self.plugin._rosters.update(("g", "p"), "添加", {game: roster})

    async def test_new_constellation_note_invalidates_a_published_number(self):
        await self.seed("genshin", GI, "旅行者·草（女）")
        card = _card("genshin", GI)
        team = card["teams"]["items"][0]
        team.update(tag="雷电将军 · 主输出", note="示例命座　行秋 2 命")
        store_card(self.plugin.paths, card)
        self.assertIn("行秋 2 命", await self.cmd("我的配队 原神 雷电将军"))
        team["note"] = "示例命座　行秋 6 命"
        store_card(self.plugin.paths, card)
        self.assertIn("已更新", await self.cmd("队伍材料 1 已登记 突破 0-1"))

    async def test_team_image_materials_and_original_guide_recheck(self):
        concrete = SR[1] + "（女）"
        await self.seed("hsr", SR, concrete, "开拓者·记忆（男）")
        with (patch.object(self.module.Comp.Image, "fromBytes", side_effect=lambda raw: raw, create=True),
              patch.object(self.module, "render_lineups", return_value=b"picture") as draw):
            self.assertEqual(await self.cmd("我的配队 星铁 黄泉 图片"), b"picture")
            self.assertEqual(draw.call_args.args[1].choices[0][0].members[1], concrete)
        query = await self.cmd("队伍材料 1 晋阶 0-1")
        self.assertIn(concrete, query)
        self.assertIn("需 4", query)
        # 新攻略恰好指定了旧页登记的性别，仍须让用户重新核对队伍。
        store_card(self.plugin.paths, _card("hsr", (SR[0], concrete, *SR[2:])))
        self.assertIn("已更新", await self.cmd("队伍材料 1 已登记"))

    async def test_unknown_gender_never_guesses_materials_from_local_names(self):
        await self.seed("genshin", GI, "旅行者·风（女）")
        self.assertIn("缺 旅行者·草", await self.cmd("我的配队 原神 雷电将军"))
        self.assertIn("未确认性别", await self.cmd("队伍材料 1"))
        text = await self.cmd("队伍材料 1 已登记 突破 0-1")
        self.assertIn("需 3", text)
        self.assertNotIn("旅行者", text)

    async def test_preview_of_resolved_member_invalidates_number(self):
        concrete = SR[1] + "（男）"
        await self.seed("hsr", SR, concrete)
        self.assertIn(concrete, await self.cmd("我的配队 星铁 黄泉"))
        with patch.object(self.plugin._team_materials, "previews", return_value={normalize_key(concrete)}):
            self.assertIn("已更新", await self.cmd("队伍材料 1 已登记 晋阶 0-1"))
        self.assertIn("过期", await self.cmd("队伍材料 1"))
        with patch.object(self.plugin, "_catalog_previews", return_value={normalize_key(concrete)}):
            self.assertNotIn(concrete, await self.cmd("我的配队 星铁 黄泉"))

    async def test_quick_rechecks_member_hold_after_failed_render(self):
        store_card(self.plugin.paths, _card("genshin", GI))
        self.assertIn("示例武器", await self.cmd("原神 雷电将军 配装"))
        held = set()

        def fail(*args):
            held.add(normalize_key("行秋"))
            raise RuntimeError("模拟渲染失败")

        with (patch.object(self.plugin, "_catalog_previews", side_effect=lambda gid: held.copy()),
              patch.object(self.module, "render_quick", side_effect=fail)):
            self.assertIn("开放状态已更新", await self.cmd("原神 雷电将军 简"))
            self.assertNotIn("行秋", await self.cmd("配队 原神 雷电将军"))

    async def test_team_materials_reject_mismatched_protagonist_profile(self):
        concrete = SR[1] + "（女）"
        await self.seed("hsr", SR, concrete)
        self.assertIn(concrete, await self.cmd("我的配队 星铁 黄泉"))
        store_card(self.plugin.paths, {"character": {"name": concrete, "path": "记忆"},
                                       "meta": {"game_id": "hsr"}, "materials": _card("hsr", SR)["materials"]})
        denied = await self.cmd("队伍材料 1 晋阶 0-1")
        self.assertNotIn("需 4", denied)
        self.assertIn(concrete, denied)
