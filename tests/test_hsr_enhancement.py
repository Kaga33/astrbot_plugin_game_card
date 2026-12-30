"""行迹与星魂使用同一官方强化版本，旧版和无版次资料不能降级已核实的卡片。"""

import unittest
from copy import deepcopy

from core import get_adapter
from core.dict_cache import card_regressions
from core.games.hsr import profile
from tests.test_hoyo_cards import _module, _test_card


def _page(flags, text):
    trace = {"points": [{"tag": "战技", "name": "试验", "subList": [{"subDesc": "旧战技"}]}], **flags}
    html = ("<tr>【1】基础</tr><tr>未改动</tr><tr>【2】分版</tr><tr>" + text + "</tr>"
            "<tr>【奇缘星魂】额外</tr><tr>" + text + "</tr>")
    return {"modules": [_module("", "trace_graph", trace),
                        _module("角色星魂", "character_rich", {"richText": html})]}


_DUAL = "<p><strong>【加强前】：</strong>旧效果</p><p><strong>【加强后】：</strong>新效果</p>"
_ENHANCED = [{"tag": "战技", "name": "试验", "subList": [{"subDesc": "新战技"}]}]
_COMMUNITY = {"eidolons": {"2": {"rank": 2, "name": "分版", "description": "旧资料"},
                           "3": {"rank": 3, "name": "第三阶", "description": "旧资料"}}}


class EnhancementTests(unittest.TestCase):
    def test_version_controls_skills_eidolons_and_special_node(self):
        for enabled, skill, effect in ((True, "新战技", "新效果"), (False, "旧战技", "旧效果")):
            with self.subTest(enabled=enabled):
                page = _page({"isEnhanced": enabled, "pointsEnhanced": _ENHANCED}, _DUAL)
                self.assertEqual(profile._skills(page, {})["priority"][0]["summary"], skill)
                nodes, special = profile._nodes(page, _COMMUNITY)
                self.assertEqual(nodes[0]["summary"], "未改动")
                self.assertEqual(nodes[1]["summary"], effect)
                self.assertEqual(special["summary"], effect)
                self.assertEqual(len(nodes), 2 if enabled else 3)

    def test_unavailable_or_duplicate_effect_never_uses_another_version(self):
        for enabled, text in ((True, "【加强前】旧效果"), (True, "【加强后】："),
                              (False, "【加强后】新效果"), (True, "【加强后】甲【加强后】乙")):
            with self.subTest(enabled=enabled, text=text):
                page = _page({"isEnhanced": enabled}, text)
                nodes, special = profile._nodes(page, _COMMUNITY)
                self.assertFalse(nodes[1].get("summary"))
                self.assertFalse(special.get("summary"))
        page = {"modules": [_module("", "trace_graph", {"isEnhanced": True})]}
        self.assertFalse(profile._nodes(page, _COMMUNITY)[0])

    def test_legacy_unmarked_pages_and_unknown_version_are_distinct(self):
        ordinary = _page({}, "普适效果")
        self.assertEqual(profile._skills(ordinary, {})["priority"][0]["summary"], "旧战技")
        self.assertEqual(profile._nodes(ordinary, _COMMUNITY)[0][1]["summary"], "普适效果")
        for flags in ({"pointsEnhanced": _ENHANCED}, {"isEnhanced": "false"}):
            page = _page(flags, _DUAL)
            self.assertFalse(profile._skills(page, {})["priority"])
            nodes, special = profile._nodes(page, _COMMUNITY)
            self.assertEqual(len(nodes), 2)
            self.assertFalse(nodes[1].get("summary"))
            self.assertFalse(special.get("summary"))

    def test_versioned_skill_does_not_borrow_the_wrong_text(self):
        absent = {"tag": "战技", "name": "试验", "subList": [{"subDesc": "【加强后】不同版本"}]}
        secondary = {"type": "战技", "name": "试验", "descriptionSimple": "社区说明"}
        source = {"traces": {"mainSkills": {"2": {"skillList": {"1": secondary}}}}}
        page = _page({"isEnhanced": False, "points": [absent]}, "普通")
        self.assertFalse(profile._skills(page, source)["priority"][0]["summary"])
        absent["subList"][0]["subDesc"] = _DUAL
        page = _page({"isEnhanced": True, "pointsEnhanced": [absent]}, "普通")
        self.assertEqual(profile._skills(page, source)["priority"][0]["summary"], "新效果")

    def test_downloading_older_data_cannot_overwrite_enhanced_card(self):
        old = _test_card("hsr")
        new = deepcopy(old)
        old["skills"]["enhanced"] = True
        new["meta"]["catalog_update_at"] = "rev2"
        self.assertIn("coverage_lost:skills:enhanced", card_regressions(old, new, game_id="hsr"))
        self.assertFalse(card_regressions(new, old, game_id="hsr"))

    def test_residual_version_tags_or_missing_special_text_block_delivery(self):
        adapter = get_adapter("hsr")
        for location in ("ordinary", "special", "skill"):
            data = _test_card("hsr")
            if location == "ordinary":
                data["character"]["eidolons"][1]["summary"] = "【加强前】旧效果"
            elif location == "special":
                data["character"]["special_eidolon"]["summary"] = ""
            else:
                data["skills"]["priority"][0]["summary"] = "【强化前】甲【强化后】乙"
            self.assertTrue(adapter.block_incomplete_push(data), location)
            self.assertTrue(adapter.needs_profile_update(data), location)
