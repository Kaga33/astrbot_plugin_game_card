"""星铁国服计算器只核对单阶的晋阶材料。所有网络响应为合成数据。"""
from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

from core.games.hsr import calculator
from core.models import CatalogEntry


def _item(key, name, count, group, purpose):
    return {"item_id": key, "item_name": name, "num": count, "item_group": group, "item_purpose": purpose}


def _compute(*rows):
    return {"coin_id": "2", "avatar_consume": [
        _item("2", "信用点", 178000, "0", "通用货币"),
        _item("213", "漫游指南", 9, "1010", "角色经验材料"), *rows,
    ], "skill_consume": [], "equipment_consume": [], "user_owns_materials": {}}


class StarRailCalculatorTest(unittest.TestCase):
    def setUp(self):
        self.entry = CatalogEntry("1646", "符玄", rarity=5, element="量子", is_preview=False,
                                  raw={"avatar_id": "1208", "content_id": "1646", "path": "存护"})
        self.profile = {"id": 1208, "name": "符玄", "rank": 5, "types": {
            "pathType": {"name": "存护"}, "combatType": {"name": "量子"}},
            "upgrade": [{"level": 5, "maxLevel": 70, "costItems": {"2": 160000, "110416": 35, "113013": 9}}]}
        self.diff = {"slot": "晋阶", "target": 6,
                     "wiki": {"苍猿之钉": 35, "工造浑心": 6, "信用点": 160000},
                     "yatta": {"苍猿之钉": 35, "工造浑心": 9, "信用点": 160000}}
        self.avatar = {"item_id": "1208", "item_name": "符玄", "damage_type": "32", "avatar_base_type": "6",
                       "rarity": "5", "max_level": 80, "is_forward": False}
        self.detail = {"avatar": self.avatar, "is_login": False}
        self.items = {key: {"id": int(key), "name": name} for key, name in (
            ("110416", "苍猿之钉"), ("113013", "工造浑心"), ("113011", "工造机杼"))}
        self.data = _compute(_item("110416", "苍猿之钉", 35, "1100", "角色晋阶材料"),
                             _item("113013", "工造浑心", 9, "1406", "行迹材料\xa0\\n角色晋阶材料"))
        fetch = patch.object(calculator, "request_data")
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        sleep = patch.object(calculator.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def verify(self, *responses):
        self.fetch.side_effect = [self.detail, *responses]
        return calculator.verify_costs(self.entry, self.profile, [self.diff], items=self.items, proxy="http://proxy")

    def test_upgrade_is_one_level_across_the_threshold_and_never_returns_mixed_credits(self):
        self.assertEqual(self.verify(self.data), [{"苍猿之钉": 35, "工造浑心": 9}])
        detail, compute = self.fetch.call_args_list
        self.assertTrue(detail.args[0].endswith("/avatar/detail?item_id=1208&change_target_level=0&lang=zh-cn"))
        self.assertIsNone(detail.kwargs["payload"])
        self.assertTrue(compute.args[0].endswith("/compute?game=hkrpg"))
        self.assertEqual(compute.kwargs["payload"], {"game": "hkrpg", "lang": "zh-cn", "skill_list": [],
            "avatar": {"item_id": "1208", "cur_level": 70, "target_level": 71}})
        self.assertTrue(all(c.kwargs["proxy"] == "http://proxy" and 0 < c.kwargs["timeout"] <= 6
                            for c in self.fetch.call_args_list))
        # 实测数量也可能支持图鉴，不能直接复用社区数字。
        self.data["avatar_consume"][-1]["num"] = 6
        self.assertEqual(self.verify(self.data), [{"苍猿之钉": 35, "工造浑心": 6}])

    def test_reversed_targets_preserve_order_and_fail_as_one_group(self):
        self.profile["upgrade"].append({"level": 0, "maxLevel": 20, "costItems": {"2": 4000, "113011": 5}})
        first = {"slot": "晋阶", "target": 1, "wiki": {"工造机杼": 10, "信用点": 4000},
                 "yatta": {"工造机杼": 5, "信用点": 4000}}
        step = _compute(_item("113011", "工造机杼", 5, "1406", "行迹材料\n角色晋阶材料"))
        self.fetch.side_effect = [self.detail, self.data, step]
        expected = [{"苍猿之钉": 35, "工造浑心": 9}, {"工造机杼": 5}]
        self.assertEqual(calculator.verify_costs(self.entry, self.profile, [self.diff, first], items=self.items), expected)
        self.assertEqual(self.fetch.call_args.kwargs["payload"]["avatar"],
                         {"item_id": "1208", "cur_level": 20, "target_level": 21})
        step["avatar_consume"].pop()
        self.fetch.side_effect = [self.detail, self.data, step]
        self.assertEqual(calculator.verify_costs(self.entry, self.profile, [self.diff, first], items=self.items), [])

    def test_no_request_for_preview_mismatch_bad_target_or_disputed_credits(self):
        for changes in ({"is_preview": True}, {"is_preview": None}, {"name": "白露"}, {"element": "火"},
                        {"rarity": 4}, {"entry_id": "564"}, {"raw": {"avatar_id": "1208", "path": "虚无"}}):
            self.assertEqual(calculator.verify_costs(replace(self.entry, **changes), self.profile, [self.diff],
                                                     items=self.items), [])
        for differences in ([], [self.diff] * 2, [self.diff] * 7, [dict(self.diff, slot="晋升")],
                            [dict(self.diff, wiki={**self.diff["wiki"], "信用点": 1600000})],
                            [dict(self.diff, yatta=self.diff["wiki"])],
                            *([dict(self.diff, target=value)] for value in (0, 7, True, 6.0, "6"))):
            self.assertEqual(calculator.verify_costs(self.entry, self.profile, differences, items=self.items), [])
        self.fetch.assert_not_called()

    def test_detail_requires_a_public_matching_avatar(self):
        for changes in ({"item_id": "1209"}, {"item_name": "青雀"}, {"avatar_base_type": "5"}, {"damage_type": "8"},
                        {"rarity": "4"}, {"is_forward": True}, {"is_forward": None}, {"max_level": 70}):
            with patch.dict(self.avatar, changes):
                self.assertEqual(self.verify(), [])
        with patch.dict(self.detail, is_login=True):
            self.assertEqual(self.verify(), [])

    def test_ambiguous_missing_or_foreign_materials_are_not_evidence(self):
        rows = self.data["avatar_consume"]
        for changes in ({"item_id": "113012"}, {"item_id": "110416"}, {"item_name": "工造迴轮"},
                        {"item_name": "苍猿之钉"}, {"item_group": "1010"}, {"item_purpose": "行迹材料"},
                        {"num": 0}, {"num": -1}, {"num": True}, {"num": 9.0}, {"num": "9"}):
            with self.subTest(changes=changes), patch.dict(rows[-1], changes):
                self.assertEqual(self.verify(self.data), [])
        for partial in (rows[1:], rows[:1] + rows[2:], rows[:-1], rows + [rows[-1]]):
            self.assertEqual(self.verify(dict(self.data, avatar_consume=partial)), [])
        for changes in ({"item_id": "999"}, {"item_name": "未知经验"}, {"item_group": "1401"}):
            with patch.dict(rows[1], changes):
                self.assertEqual(self.verify(self.data), [])
        for changes in ({"coin_id": "3"}, {"skill_consume": [rows[-1]]}, {"equipment_consume": [rows[-1]]},
                        {"user_owns_materials": {"2": 100}}):
            self.assertEqual(self.verify(dict(self.data, **changes)), [])

    def test_total_below_the_undisputed_ascension_fee_is_invalid(self):
        self.data["avatar_consume"][0]["num"] = 1
        self.assertEqual(self.verify(self.data), [])

    def test_matching_totals_do_not_prove_item_identity_or_category(self):
        boss, common = self.data["avatar_consume"][-2:]
        with patch.dict(boss, item_group="1406"), patch.dict(common, item_group="1100"):
            self.assertEqual(self.verify(self.data), [])
        self.profile["upgrade"][0]["costItems"]["113013"] = 35
        self.diff["yatta"]["工造浑心"] = 35
        self.diff["wiki"]["工造浑心"] = 9
        self.assertEqual(self.verify(self.data), [{"苍猿之钉": 35, "工造浑心": 9}])
        with patch.dict(boss, item_id="113013"), patch.dict(common, item_id="110416"):
            self.assertEqual(self.verify(self.data), [])
        for changes in ({"id": 113013}, {"name": "工造浑心"}, {"tags": ["Material", "CommonMonsterDrop"]}):
            with patch.dict(self.items["110416"], changes):
                self.assertEqual(self.verify(self.data), [])

    def test_timeout_does_not_use_an_unconfirmed_candidate(self):
        with patch.object(calculator.time, "monotonic", side_effect=[0, 1, 20]), self.assertRaises(TimeoutError):
            self.verify()
        self.fetch.assert_called_once()
