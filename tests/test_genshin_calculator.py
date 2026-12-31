"""原神国服计算器的独立升阶请求与回包校验，离线运行。"""
from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

from core.games.genshin import calculator
from core.models import CatalogEntry


def _response(aid, *steps):
    data = {"has_user_info": False, "items": [], "single_role_result": []}
    for group, target, costs in steps:
        values = [{"id": key, "name": name, "num": n} for key, name, n in costs]
        field = "avatar_skill_consume" if group else "avatar_consume"
        item = {"avatar_consume": [], "avatar_skill_consume": [], "skills_consume": [],
                "weapon_consume": [], "reliquary_consume": [], field: values}
        if group:
            info = {"id": str(group), "level_current": str(target - 1), "level_target": str(target)}
            item["skills_consume"] = [{"skill_info": info, "consume_list": values}]
        data["items"].append(item)
        data["single_role_result"].append({
            "items": [item], "has_user_info": False,
            "overall_material_consume": {field: [{"avatars": [{"id": aid}]}]},
        })
    return data


def _differences(slot, steps, wrong, replacement):
    rows = []
    for group, target, costs in steps:
        yatta = {name: n for key, name, n in costs if key != 104003}
        if not group:
            yatta["摩拉"] = target * 20000
        wiki = dict(yatta)
        wiki[replacement] = wiki.pop(wrong)
        rows.append({"slot": slot, "target": target, "wiki": wiki, "yatta": yatta})
    return rows


def _items(steps):
    return {str(key): {"name": name} for _, _, costs in steps for key, name, _ in costs}


class GenshinCalculatorTest(unittest.TestCase):
    def setUp(self):
        mock = patch.object(calculator, "request_data")
        self.api = mock.start()
        self.addCleanup(mock.stop)
        skill = {"id": 10088, "group_id": 639, "name": "扬水制流", "pos_name": "元素爆发",
                 "max_level": 10, "is_proud": False}
        self.entry = CatalogEntry("505500", "旅行者·水（男）", element="水", is_preview=False, raw={
            "avatar_id": "10000005-hydro", "weapon_type": "单手剑", "skill_list": [skill]})
        self.steps = [
            (639, 7, [(104346, "「秩序」的哲学", 4), (112082, "异色结晶石", 4),
                      (113046, "生长天地之蕨草", 1), (202, "摩拉", 120000)]),
            (639, 8, [(104340, "「公平」的哲学", 6), (112082, "异色结晶石", 6),
                      (113046, "生长天地之蕨草", 1), (202, "摩拉", 260000)]),
        ]
        self.profile = {"name": "旅行者", "id": "10000005-hydro", "element": "Water",
                        "bodyType": "BOY", "weaponType": "WEAPON_SWORD_ONE_HAND", "rank": 5,
                        "talent": {"3": {"name": "扬水制流", "skillId": 10088}}, "items": _items(self.steps)}
        self.rows = _differences("元素爆发", self.steps, "异色结晶石", "异海之块")
        self.api.return_value = _response(10000005, *self.steps)

    def test_each_level_gets_its_own_item_using_group_id_and_element(self):
        got = calculator.verify_costs(self.entry, self.profile, self.rows, proxy="test")
        self.assertEqual(got, [row["yatta"] for row in self.rows])
        self.api.assert_called_once()
        args, opts = self.api.call_args
        self.assertEqual(args, ("https://api-takumi.mihoyo.com/event/e20200928calculate/v3/batch_compute",))
        self.assertEqual(opts["headers"], {"Referer": "https://act.mihoyo.com/"})
        self.assertEqual(opts["proxy"], "test")
        self.assertLessEqual(opts["timeout"], 10)
        self.assertEqual(opts["payload"], {"lang": "zh-cn", "items": [
            {"avatar_id": 10000005, "element_attr_id": 6, "from_user_sync": False,
             "avatar_level_current": 90, "avatar_level_target": 90,
             "skill_list": [{"id": 639, "level_current": n - 1, "level_target": n}]} for n in (7, 8)]})

    def test_no_request_without_valid_identity_unique_skill_and_small_disagreement(self):
        for entry in (replace(self.entry, is_preview=True), replace(self.entry, entry_id="505505"),
                      replace(self.entry, element="风"), replace(self.entry, name="旅行者·水（女）"),
                      replace(self.entry, raw={**self.entry.raw, "content_id": "505505"})):
            self.assertEqual(calculator.verify_costs(entry, self.profile, self.rows), [])
        skill, = self.entry.raw["skill_list"]
        for skills in ([dict(skill, id=10087)], [dict(skill, name="水纹剑")], [dict(skill, is_proud=True)],
                       [skill, dict(skill, pos_name="普通攻击")], [skill, dict(skill, group_id=640)]):
            entry = replace(self.entry, raw={**self.entry.raw, "skill_list": skills})
            self.assertEqual(calculator.verify_costs(entry, self.profile, self.rows), [])
        row = self.rows[0]
        for rows in ([], [row, row], [dict(row, wiki=row["yatta"])], [dict(row, target=True)],
                     [dict(row, wiki={**row["wiki"], "摩拉": 12000})],
                     [dict(row, target=11)], [dict(row, target=n) for n in range(2, 9)],
                     [dict(row, slot="突破", target=1), row]):
            self.assertEqual(calculator.verify_costs(self.entry, self.profile, rows), [])
        self.api.assert_not_called()

    def test_wrong_owner_skill_level_and_partial_batches_are_rejected(self):
        for mutation in (
            lambda d: d.update(has_user_info=True),
            lambda d: d["single_role_result"][0].update(has_user_info=True),
            lambda d: d["single_role_result"][0]["overall_material_consume"]["avatar_skill_consume"][0].update(
                avatars=[{"id": 10000007}]),
            lambda d: d["items"][0]["skills_consume"][0]["skill_info"].update(id="632"),
            lambda d: d["items"][0]["skills_consume"][0]["skill_info"].update(level_current="1"),
            lambda d: d["items"][0].update(weapon_consume=[{}]),
            lambda d: d["items"][0].update(avatar_consume=[{}]),
            lambda d: d["items"][1]["skills_consume"].clear(),
            lambda d: d["single_role_result"].pop(),
            lambda d: d["items"].pop(),
            lambda d: d["items"].reverse(),
            lambda d: d["items"][0].update(avatar_skill_consume=d["items"][1]["avatar_skill_consume"]),
            lambda d: d["items"][0].update(avatar_skill_consume=d["items"][1]["avatar_skill_consume"],
                                          skills_consume=[{**d["items"][0]["skills_consume"][0],
                                                           "consume_list": d["items"][1]["avatar_skill_consume"]}]),
        ):
            self.api.return_value = _response(10000005, *self.steps)
            mutation(self.api.return_value)
            self.assertEqual(calculator.verify_costs(self.entry, self.profile, self.rows), [])

    def test_unknown_duplicate_or_invalid_material_fails_the_whole_group(self):
        for changes in ({"id": 123}, {"id": 104340}, {"name": "异色结晶石"}, {"num": True},
                        {"num": 4.0}, {"num": "4"}, {"num": 9}, {"num": 0}):
            self.api.return_value = _response(10000005, *self.steps)
            self.api.return_value["items"][0]["avatar_skill_consume"][0].update(changes)
            self.assertEqual(calculator.verify_costs(self.entry, self.profile, self.rows), [])

    def test_material_name_and_number_are_checked_even_when_quantity_matches(self):
        self.profile["items"]["104346"]["id"] = 104340
        self.assertEqual(calculator.verify_costs(self.entry, self.profile, self.rows), [])

    def test_ascensions_only_read_materials_and_check_order(self):
        entry = CatalogEntry("501212", "赛索斯", rarity=4, element="雷", is_preview=False,
                             raw={"avatar_id": "10000097", "weapon_type": "弓"})
        steps = [
            (None, 3, [(104003, "大英雄的经验", 4), (104142, "最胜紫晶断片", 6), (112066, "镶边红绸", 12),
                       (113058, "凝云鳞甲", 4), (101224, "万相石", 20), (202, "摩拉", 74095)]),
            (None, 4, [(104003, "大英雄的经验", 6), (104143, "最胜紫晶块", 3), (112066, "镶边红绸", 18),
                       (113058, "凝云鳞甲", 8), (101224, "万相石", 30), (202, "摩拉", 100175)]),
        ]
        profile = {"id": 10000097, "rank": 4, "name": "赛索斯", "element": "Electric",
                   "weaponType": "WEAPON_BOW", "items": _items(steps)}
        rows = _differences("突破", steps, "镶边红绸", "织金红绸")
        self.api.return_value = _response(10000097, *steps)
        self.assertEqual(calculator.verify_costs(entry, profile, rows), [
            {"最胜紫晶断片": 6, "镶边红绸": 12, "凝云鳞甲": 4, "万相石": 20},
            {"最胜紫晶块": 3, "镶边红绸": 18, "凝云鳞甲": 8, "万相石": 30}])
        self.assertEqual(self.api.call_args.kwargs["payload"]["items"], [
            {"avatar_id": 10000097, "element_attr_id": 5, "from_user_sync": False,
             "avatar_level_current": level, "avatar_level_target": level + 1, "skill_list": []}
            for level in (50, 60)])
        self.api.return_value = _response(10000097, *reversed(steps))
        self.assertEqual(calculator.verify_costs(entry, profile, rows), [])
        self.api.return_value = _response(10000097, *steps)
        self.api.return_value["items"][0]["avatar_consume"][-1]["num"] = 1
        self.assertEqual(calculator.verify_costs(entry, profile, rows), [])
        self.api.return_value = _response(10000097, *steps)
        self.api.return_value["items"][1]["avatar_consume"].pop(0)
        self.assertEqual(calculator.verify_costs(entry, profile, rows), [])
