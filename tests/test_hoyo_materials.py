"""双源材料、分技能等级、特殊命途和多形态清单的离线回归。"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from core.games.hoyo_materials import build_materials
from core.material_steps import inspect_groups
from core.materials import CombinedQuery, MaterialError, MaterialQuery, build_plan, parse_query
from core.upgrade_progress import build_progress


def _genshin():
    # 前两项天赋与元素爆发之间插入无升级材料的特殊冲刺槽。
    costs = [(3, 6), (2, 3), (4, 4), (6, 6), (9, 9), (4, 4, 1), (6, 6, 1), (12, 9, 2), (16, 12, 2, 1)]
    mora = [12500, 17500, 25000, 30000, 37500, 120000, 260000, 450000, 700000]
    items = {str(i): {"name": name, "icon": f"UI_ItemIcon_{i}"}
             for i, name in enumerate(("书甲", "素材", "周本", "智识之冕", "书乙", "书丙"), 1)}
    talents = {"2": {"type": 0, "name": "特殊冲刺"}}
    for key, book in ((0, "1"), (1, "5"), (3, "6")):
        levels = {str(i): {"level": i, "coinCost": coin, "costItems": dict(zip((book, "2", "3", "4"), amounts))}
                  for i, (coin, amounts) in enumerate(zip(mora, costs), 2)}
        talents[str(key)] = {"type": int(key == 3), "skillId": key + 100, "name": f"技能{key}", "promote": levels}
    rows = [(1, 3, 3), (3, 10, 15, 2), (6, 20, 12, 4), (3, 30, 18, 8), (6, 45, 12, 12), (6, 60, 24, 20)]
    asc = [{"promoteLevel": i, "coinCost": i * 20000, "unlockMaxLevel": 30 + i * 10,
            "costItems": dict(zip(("1", "2", "3", "5"), amounts))} for i, amounts in enumerate(rows, 1)]
    return {"name": "测试", "upgrade": {"promote": asc[::-1]}, "talent": talents, "items": items}


def _official_gi(source):
    asc = [{"tab_name": "1级属性/突破所需材料", "materials": [{"nickname": "摩拉", "amount": 2092530}]}]
    for r in source["upgrade"]["promote"]:
        materials = [{"ep_id": i, "nickname": source["items"][i]["name"], "amount": n, "status": "Online",
                      "img": f"https://act-upload.mihoyo.com/test/{i}.png"}
                     for i, n in r["costItems"].items()]
        level = 20 if r["promoteLevel"] == 1 else r["unlockMaxLevel"] - 10
        asc.append({"tab_name": f"{level}级突破", "materials": materials})
    talents = []
    for k, slot in (("0", "普通攻击"), ("1", "元素战技"), ("3", "元素爆发")):
        costs = ["<p>升级材料</p>", ""]
        for step in source["talent"][k]["promote"].values():
            costs.append("".join(
                f'<span data-entry-id="{i}" data-entry-status="Online" data-entry-amount="{n}"'
                f' data-entry-name="{source["items"][i]["name"]}">×{n}</span>'
                for i, n in step["costItems"].items()))
        talents.append({"tab_name": f"天赋（{slot}）", "attr": {
            "header": ["属性", *(f"LV{i}" for i in range(1, 11))], "row": [costs],
        }})
    return {"name": "测试", "modules": [{"components": [
        {"component_id": "role_ascension", "data": json.dumps({"list": asc})},
        {"component_id": "role_talent", "data": json.dumps({"list": talents[::-1]})},
    ]}]}


def _hsr(path="虚无"):
    # 编码不同槽位和等级，避免均分合计或绑定首个技能也能通过。
    def skill(pos, label, end):
        levels = {}
        for i in range(2, end + 1):
            n = 2 if end == 10 and i == 2 else 4 if 2 <= pos <= 4 and i >= 8 else 3
            costs = dict(zip(("2", "3", "4", "5")[:n], (100 * pos + i, i, 1, 1)))
            levels[str(i)] = {"costItems": costs}
        return {str(1308000 + pos): {
            "id": 1308000 + pos, "pointPosition": f"Point{pos:02}", "maxLevel": end, "promote": levels,
            "pointType": "Skill",
            "skillList": {"1": {"type": label}, "2": {"type": label}},
        }}

    asc = [{"level": i, "maxLevel": 20 + i * 10,
            "costItems": {"2": (i + 1) * 500, "3": 5, **({"4": i} if i > 1 else {})}} for i in range(6)]
    main = {}
    for pos, label in enumerate(("普攻", "战技", "终结技", "天赋"), 1):
        main.update(skill(pos, label, 6 if pos == 1 else 10))
    sub = {}
    for pos in range(6, 19):
        size = {7: 4, 8: 4, 9: 2}.get(pos, 3)
        cost = dict(zip(("2", "3", "4", "5")[:size], (100, 1, 1, 1)))
        sub[str(1308000 + pos)] = {"id": 1308000 + pos, "pointPosition": f"Point{pos:02}", "maxLevel": 1,
                                    "pointType": "Special" if pos <= 8 else "Attribute",
                                    "promote": {"1": {"costItems": cost}}}
    traces = {"mainSkills": main, "subSkills": sub}
    if path == "记忆":
        traces["servantSkills"] = {"skills": skill(19, "忆灵技", 6), "talents": skill(20, "忆灵天赋", 6)}
    if path == "欢愉":
        main.update(skill(22, "欢愉技", 10))
    return {"name": "测试", "id": 1308, "rank": 5, "types": {"pathType": {"name": path}},
            "traces": traces, "upgrade": asc[::-1]}


def _items():
    return {str(i): {"id": i, "icon": str(i), "name": name}
            for i, name in enumerate(("信用点", "素材", "行迹素材", "额外物品"), 2)}


def _card(game, source, page=None, name="测试"):
    with patch("core.games.hoyo_api.yatta_items", return_value=_items()):
        materials = build_materials(game, source, page or {}, cache_dir=Path())
    return {"character": {"name": name, "path": source.get("types", {}).get("pathType", {}).get("name")},
            "meta": {"game_id": game}, "materials": materials}


def _plan(card, target):
    game = card["meta"]["game_id"]
    query = parse_query(target, (), game_id=game, fixed_names=(card["character"]["name"],))
    return build_plan(query, game, [card])


def _cost(card, target):
    return {r.name: r.need for r in _plan(card, target).items}


class GenshinMaterialsTest(unittest.TestCase):
    def test_both_sources_or_either_source_preserve_per_talent_rows_and_mora(self):
        source = _genshin()
        page = _official_gi(source)
        for src, official in ((source, page), ({}, page), (source, {})):
            card = _card("genshin", src, official)
            self.assertFalse(inspect_groups("genshin", card)[0])
            self.assertEqual(_cost(card, "突破")["摩拉"], 420000)
            self.assertEqual(_cost(card, "天赋")["摩拉"], 4957500)
            self.assertEqual(_cost(card, "技能 1-10")["智识之冕"], 3)
            self.assertEqual(_cost(card, "元素爆发 8-9"), {"书丙": 12, "素材": 9, "周本": 2, "摩拉": 450000})
            self.assertEqual(_cost(card, "普攻 1-2"), {"书甲": 3, "素材": 6, "摩拉": 12500})
            self.assertEqual(_cost(card, "天赋 元素战技 1-2")["书乙"], 3)
            first = card["materials"]["ascension_90"][0]
            self.assertEqual("icon_fallback_url" in first, bool(src and official))
            if "icon_fallback_url" in first:
                self.assertTrue(first["icon_fallback_url"].endswith("UI_ItemIcon_1.png"))

    def test_disagreement_or_missing_level_isolated_from_other_groups(self):
        source = _genshin()
        page = _official_gi(source)
        source["items"]["6"]["name"] = "另一种书"
        card = _card("genshin", source, page)
        self.assertEqual(inspect_groups("genshin", card)[0], {"skill_upgrade"})
        self.assertEqual(_cost(card, "突破 1-2")["摩拉"], 40000)
        self.assertTrue(all(m.partial and not m.can_register_need for m in _plan(card, "").items))
        component = page["modules"][0]["components"][1]
        component["data"] = component["data"].replace('"LV5"', '"LV4"')
        self.assertNotIn("skill_upgrade", _card("genshin", {}, page)["materials"])
        for invalid in (0, True, "6", 6.0):
            source["talent"]["1"]["promote"]["2"]["costItems"]["2"] = invalid
            self.assertNotIn("skill_upgrade", _card("genshin", source)["materials"])

    def test_fire_traveler_and_shared_ascension(self):
        source = _genshin()
        source.update(name="旅行者", id="10000007-pyro")
        for row in source["upgrade"]["promote"]:
            row["costItems"].pop("5", None)
        source["items"]["3"]["name"] = "星与火的基石"
        for k in ("0", "1", "3"):
            for level in ("9", "10"):
                source["talent"][k]["promote"][level]["costItems"]["3"] = 1
        card = _card("genshin", source, name="旅行者·火（女）")
        self.assertEqual(_cost(card, "元素爆发 8-10")["星与火的基石"], 2)
        other = _card("genshin", _genshin(), name="旅行者·风（女）")
        names = (card["character"]["name"], other["character"]["name"])
        with self.assertRaisesRegex(MaterialError, "共用突破"):
            build_plan(MaterialQuery("genshin", names, "突破"), "原神", [card, other])
        self.assertFalse(build_plan(MaterialQuery("genshin", names, "技能"), "原神", [card, other]).warnings)
        other["character"]["name"] = "旅行者·火（男）"
        with self.assertRaisesRegex(MaterialError, "同一形态"):
            build_plan(MaterialQuery("genshin", (names[0], "旅行者·火（男）"), "技能"), "原神", [card, other])


class StarRailMaterialsTest(unittest.TestCase):
    def test_talent_with_assist_descriptions_uses_only_its_own_cost_table(self):
        source = _hsr("智识")
        original = _card("hsr", source)
        main = source["traces"]["mainSkills"]
        talent = main["1308004"]
        talent["skillList"] = {"1": {"type": "天赋"}, "2": {"type": "助战技"}, "3": {"type": "助战技"}}
        card = _card("hsr", source)
        self.assertEqual(card["materials"], original["materials"])
        self.assertEqual(_cost(card, "天赋 9-10")["信用点"], 410)
        for other in ({"type": "战技"}, {"type": "助战技", "promote": {"2": {}}}):
            with patch.dict(talent["skillList"], {"2": other}):
                self.assertNotIn("skill_upgrade", _card("hsr", source)["materials"])
        with patch.dict(talent["skillList"], {"1": {"type": "助战技"}}):
            self.assertNotIn("skill_upgrade", _card("hsr", source)["materials"])
        with patch.dict(main["1308002"]["skillList"], {"2": {"type": "助战技"}}):
            self.assertNotIn("skill_upgrade", _card("hsr", source)["materials"])

    def test_trace_costs_intervals_and_progress(self):
        card = _card("hsr", _hsr())
        self.assertFalse(inspect_groups("hsr", card)[0])
        for goal, value in (("晋阶 0-2", 1500), ("突破 3-5", 4500), ("普攻 5-6", 106),
                            ("战技 6-7", 207), ("行迹 终结技 6-7", 307), ("天赋 1-2", 402),
                            ("技能 9-10", 930), ("额外能力", 300), ("属性加成", 1000), ("行迹节点", 1300)):
            self.assertEqual(_cost(card, goal)["信用点"], value, goal)
        self.assertEqual(_cost(card, "行迹")["信用点"] + 10500, _cost(card, "")["信用点"])
        self.assertNotIn("忆灵", _plan(card, "").note)
        self.assertNotIn("欢愉技", _plan(card, "行迹").note)
        for wrong in ("普攻 5-7", "行迹 5-6", "属性加成 1-2", "忆灵技", "欢愉技"):
            with self.assertRaises(MaterialError):
                _plan(card, wrong)
        first = _cost(card, "战技 6-7")
        plan = build_progress(_plan(card, "战技 6-8").query, "星铁", [card], first)
        self.assertEqual(plan.progress.members[0].reached, 7)
        self.assertEqual({r.name: r.missing for r in plan.items}, _cost(card, "战技 7-8"))

    def test_memosprite_and_elation_paths_have_distinct_costs(self):
        for path, key, goal, amount in (("记忆", "memosprite_upgrade", "忆灵天赋 4-5", 2005),
                                        ("欢愉", "elation_upgrade", "欢愉技 9-10", 2210)):
            card = _card("hsr", _hsr(path))
            self.assertFalse(inspect_groups("hsr", card)[0])
            self.assertEqual(_cost(card, goal)["信用点"], amount)
            self.assertEqual(_cost(card, "行迹 " + goal)["信用点"], amount)
            card["materials"].pop(key)
            self.assertEqual(inspect_groups("hsr", card)[0], {key})
            self.assertTrue(_plan(card, "行迹").warnings)
            self.assertFalse(_plan(card, "战技").warnings)

    def test_official_fallback_uses_six_stages_not_the_summary(self):
        tabs = [{"tabName": "1级属性/晋阶所需材料", "materials": []}]
        for step in _hsr()["upgrade"]:
            tabs.append({"tabName": f'{step["maxLevel"]}级晋阶', "materials": [
                {"id": k, "status": "ContentStatusOnline", "title": _items()[k]["name"], "amount": str(n)}
                for k, n in step["costItems"].items()]})
        component = {"componentId": "role_ascension", "data": json.dumps({"list": tabs})}
        page = {"rpg_new_tmp_content": {"modules": [{"components": [component]}]}}
        with patch("core.games.hoyo_api.yatta_items", side_effect=TimeoutError()):
            mats = build_materials("hsr", _hsr(), page, cache_dir=Path())
            self.assertEqual(set(mats["steps"]), {"ascension_80"})
            self.assertEqual(mats["steps"]["ascension_80"]["晋阶"][0]["信用点"], 500)
            tabs.append(tabs[1])
            component["data"] = json.dumps({"list": tabs})
            with self.assertRaisesRegex(ValueError, "词典"):
                build_materials("hsr", _hsr(), page, cache_dir=Path())

    def test_missing_item_dictionary_uses_only_matched_ids_not_official_aggregate_costs(self):
        source = _hsr()
        source["ascension"] = {k: 3 for k in _items()}
        amounts = Counter()
        for group in source["traces"].values():
            for node in group.values():
                for level in node["promote"].values():
                    amounts.update(level["costItems"])
        result = {
            "skill_consume": [{"item_id": k, "item_name": _items()[k]["name"], "num": n,
                               "item_url": f"https://act-webstatic.mihoyo.com/test/{k}.png"}
                              for k, n in amounts.items()],
            "avatar_consume": [{"item_id": "2", "item_name": "信用点", "num": 900000},
                               {"item_id": "213", "item_name": "漫游指南", "num": 290}],
        }
        with (tempfile.TemporaryDirectory() as tmp,
              patch("core.games.hoyo_api.yatta_items", side_effect=TimeoutError()),
              patch("core.games.hoyo_materials.request_data", return_value=result) as request):
            mats = build_materials("hsr", source, {}, cache_dir=Path(tmp))
            self.assertEqual(request.call_count, 1)
            self.assertEqual(set(request.call_args.kwargs["payload"]), {"game", "lang", "skill_list", "avatar"})
            self.assertEqual(mats["steps"]["ascension_80"]["晋阶"][0], {"信用点": 500, "素材": 5})
            self.assertEqual(mats["steps"]["skill_upgrade"]["终结技"][0]["信用点"], 302)
            self.assertTrue(mats["trace_nodes"][0]["icon_url"].startswith("https://act-webstatic.mihoyo.com/"))
            request.side_effect = TimeoutError()
            self.assertEqual(build_materials("hsr", source, {}, cache_dir=Path(tmp)), mats)
            request.side_effect = None
            result["skill_consume"][0]["num"] += 1
            with self.assertRaisesRegex(ValueError, "词典"):
                build_materials("hsr", source, {}, cache_dir=Path(tmp))

    def test_malformed_data_missing_nodes_or_edited_totals_do_not_pass(self):
        source = _hsr()
        source["traces"]["subSkills"].pop("1308018")
        source["traces"]["mainSkills"]["1308002"]["id"] = 1309002
        source["traces"]["mainSkills"]["1308001"]["promote"]["4"]["costItems"].pop("4")
        card = _card("hsr", source)
        self.assertEqual(inspect_groups("hsr", card)[0], {"basic_upgrade", "skill_upgrade", "trace_nodes"})
        icon = "assets/shared/mat_" + hashlib.md5("信用点".encode()).hexdigest()[:8] + ".png"
        mat = card["materials"]["ascension_80"][0]
        mat["icon_local"] = icon
        self.assertEqual(_plan(card, "晋阶").items[0].icon, icon)
        mat["count"] += 1
        self.assertTrue(_plan(card, "晋阶").warnings)
        with self.assertRaisesRegex(MaterialError, "不能拆分计算"):
            _plan(card, "晋阶 0-1")

    def test_combined_plans_distinguish_independent_characters_and_shared_promotions(self):
        paths = {"三月七": "存护", "仙舟三月七": "巡猎", "丹恒": "巡猎", "丹恒·饮月": "毁灭"}
        for first, second, shared in (("三月七", "仙舟三月七", True), ("丹恒", "丹恒·饮月", False)):
            cards = [_card("hsr", _hsr(paths[n]), name=n) for n in (first, second)]
            query = CombinedQuery((("甲", MaterialQuery("hsr", (first,), "晋阶")),
                                   ("乙", MaterialQuery("hsr", (second,), "晋阶"))))
            if shared:
                with self.assertRaisesRegex(MaterialError, "共用晋阶"):
                    build_plan(query, "星铁", cards)
            else:
                self.assertEqual(build_plan(query, "星铁", cards).items[0].need, 21000)
