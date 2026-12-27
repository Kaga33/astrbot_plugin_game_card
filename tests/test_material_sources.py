"""逐阶明细与原攻略总量核对。各游戏只使用小型离线来源。"""
from __future__ import annotations

import unittest
from copy import deepcopy

from core import discover_adapters, get_adapter
from core.dict_cache import card_regressions
from core.games.endfield.profile import parse_cep_profile
from core.games.nte.profile import parse_profile
from core.games.nte.station import parse_station_profile
from core.games.wuthering_waves import parser as ww
from core.games.zzz import sources as zzz
from core.material_steps import WW_SKILLS, attach_steps, verified_groups
from core.materials import MaterialError, build_plan, parse_query
from tests.test_endfield_profile import CID, _costs, _page as cep_page
from tests.test_nte_domestic import _station
from tests.test_nte_profile import _fixture
from tests.test_zzz_profile import _module, _page


def _card(gid, name, materials):
    return {"meta": {"game_id": gid}, "character": {"name": name}, "materials": materials}


def _costs_for(card, conditions):
    gid = card["meta"]["game_id"]
    name = card["character"]["name"]
    query = parse_query(f"{name} {conditions}", discover_adapters(), game_id=gid)
    result = build_plan(query, get_adapter(gid).display_name, [card])
    return {row.name: row.need for row in result.items}


def _icon(n):
    return f'<img src="gold.png">贝币×{n}'


def _tabs():
    levels = [20, 40, 50, 60, 70, 80, 90]
    asc = [
        {"title": title + "阶突破",
         "content": f"所需等级{levels[i]} 等级上限{levels[i + 1]} 突破素材 {_icon(2 ** i)}"}
        for i, title in enumerate("一二三四五六")
    ]
    header = "".join(f"<td>Lv.{i}</td>" for i in range(2, 11))
    skills = []
    for i, slot in enumerate(WW_SKILLS, 1):
        cells = "".join(f"<td>{_icon(i * j)}</td>" for j in range(2, 11))
        skills.append({"title": slot, "content": (
            "<table><tr><td>分支强化材料消耗</td></tr>"
            f"<tr><td>{_icon(7)}</td></tr><tr><td>等级</td></tr><tr>{header}</tr><tr>{cells}</tr></table>"
        )})
    return asc, skills


class MaterialSources(unittest.TestCase):
    def test_ww_stages_follow_labels_and_skills_exclude_branches(self):
        asc, skills = _tabs()
        mats = {"ascension_90": [{"name": "贝币", "count": 63}],
                "skill_upgrade": [{"name": "贝币", "count": 845}]}
        attach_steps("wuthering_waves", mats, {
            "ascension_90": ww._ascension_steps(asc[::-1]), "skill_upgrade": ww._skill_steps(skills[::-1]),
        })
        card = _card("wuthering_waves", "长离", mats)
        for conditions, value in (
            ("突破 2-4", 12), ("技能 6-8", 225), ("普攻 1-3", 5), ("共鸣回路", 162),
            ("分支", 35), ("技能 1-10", 810), ("技能", 845), ("", 908),
        ):
            with self.subTest(conditions=conditions):
                self.assertEqual(_costs_for(card, conditions), {"贝币": value})

    def test_ww_wrong_threshold_duplicate_label_or_incomplete_level(self):
        asc, skills = _tabs()
        self.assertFalse(ww._ascension_steps(asc + asc[:1]))
        asc[3]["content"] = asc[4]["content"]
        self.assertFalse(ww._ascension_steps(asc))
        self.assertFalse(ww._skill_steps(skills + skills[:1]))
        skills[2]["content"] = skills[2]["content"].replace("Lv.4", "Lv.5")
        self.assertFalse(ww._skill_steps(skills))
        _, skills = _tabs()
        skills[0]["content"] = skills[0]["content"].replace("×2", "×?")
        self.assertFalse(ww._skill_steps(skills))

    def test_ww_rejects_truncated_amounts_and_short_tables(self):
        asc, skills = _tabs()
        self.assertEqual(len(ww._material_tables(asc, skill=False)[0]), 6)
        self.assertEqual(len(ww._material_tables(skills, skill=True)[0]), 50)
        self.assertFalse(ww._material_tables(asc[:5], skill=False)[0])
        self.assertFalse(ww._material_tables(skills[1:], skill=True)[0])
        for invalid in ("1.2k", "3万", "1,000", "1.0", "0", "-2", "9" * 100):
            self.assertFalse(ww.parse_materials_from_html(_icon(invalid)))
            self.assertFalse(ww._material_tables([{"content": _icon(500) + _icon(invalid)}], skill=False)[0])

    def test_nte_skill_slot_not_display_order_or_average(self):
        locale, _, info = _fixture()
        info["growth"]["breakthroughs"].reverse()
        for skill in info["skills"]:
            skill["levelCosts"].reverse()
        mats = parse_profile(info, locale, name="残虹", cid="1036")["materials"]
        card = _card("nte", "残虹", mats)
        self.assertEqual(_costs_for(card, "突破 1到3"), {"甲硬币": 5})
        self.assertEqual(_costs_for(card, "技能 6-8"), {"甲硬币": 20})
        self.assertEqual(_costs_for(card, "援护技 6-8"), {"甲硬币": 8})
        self.assertEqual(_costs_for(card, "普攻 6-8"), {"甲硬币": 2})
        info["skills"][0]["levelCosts"].pop()
        broken = parse_profile(info, locale, name="残虹", cid="1036")["materials"]
        self.assertEqual(set(broken["steps"]), {"ascension"})

    def test_nte_station_single_table_accounts_for_all_four_skills(self):
        card = _card("nte", "妮夏", parse_station_profile(_station(), "妮夏")["materials"])
        self.assertEqual(_costs_for(card, "突破 0-2"), {"甲硬币": 75000, "悬想幻妄": 4, "护巢残片": 3})
        self.assertEqual(_costs_for(card, "技能 6-8"),
                         {"甲硬币": 16000, "材料甲": 16, "材料乙": 8, "花籽": 24})
        self.assertEqual(_costs_for(card, "极轨终结 5-7")["花籽"], 3)
        self.assertEqual(_costs_for(card, "技能"), _costs_for(card, "技能 1-10"))

    def test_endfield_promotions_upgrades_and_masteries_independent(self):
        profile = parse_cep_profile(cep_page(), "小刻", CID)
        mats = {k: [{"name": n, "count": c} for n, c in amounts.items()]
                for k, amounts in profile["material_counts"].items()}
        attach_steps("endfield", mats, profile["material_steps"])
        card = _card("endfield", "小刻", mats)
        self.assertEqual(_costs_for(card, "精英化 2-4"), {"协议圆盘": 7, "折金票": 3200})
        self.assertEqual(_costs_for(card, "突破 2-4"), _costs_for(card, "精英化 2-4"))
        self.assertEqual(_costs_for(card, "战技 7-9"), {"折金票": 17})
        self.assertEqual(_costs_for(card, "专精 战技 1-3"), {"折金票": 23})
        self.assertEqual(_costs_for(card, "专精 0-3"), {"折金票": 132})
        self.assertEqual(_costs_for(card, ""), {"协议圆盘": 10, "折金票": 6708})
        broken = _costs()
        broken[6]["levels"]["materials"][-1] = []
        detail = parse_cep_profile(cep_page(broken), "小刻", CID)
        self.assertEqual(set(detail["material_steps"]), {"elite_materials", "skill_materials"})

    def _zzz(self, rows):
        talents = [
            {"title": title, "materials": [{"name": "丁尼", "amount": value}]}
            for title, value in (("普通攻击", 500000), ("闪避", 500000), ("核心技", 405000))
        ]
        return zzz.parse_hoyowiki_agent_detail(_page(
            "知更鸟", _module("晋升", "ascension", rows), _module("代理人技能", "agent_talent", talents),
        ))

    def test_zzz_uses_promotion_keys_and_counts_active_only_once(self):
        rows = [{"key": str(i * 10), "materials": [
            {"name": "丁尼", "amount": i * 1000}, {"name": "认证章", "amount": i},
        ]} for i in range(1, 6)]
        data = self._zzz(rows[::-1] + [{"key": "60", "materials": []}])
        card, _ = zzz.assemble_zzz_character(
            {"name": "知更鸟", "rarity_grade": "S", "element": "以太", "specialty": "防护"},
            data, {}, {}, {}, zzz.load_i18n_terms(),
        )
        self.assertEqual(_costs_for(card, "晋升 2-4"), {"丁尼": 7000, "认证章": 7})
        self.assertEqual(_costs_for(card, "核心技"), {"丁尼": 405000})
        self.assertEqual(_costs_for(card, "主动技能"), {"丁尼": 1500000})
        self.assertEqual(_costs_for(card, "技能"), {"丁尼": 1905000})
        repeated = self._zzz(rows + rows[:1])
        self.assertFalse(repeated["ascension_steps"])
        self.assertIn("ascension", repeated["incomplete_material_groups"])
        self.assertEqual(repeated["ascension_materials"], data["ascension_materials"])
        self.assertFalse(self._zzz(rows[1:])["ascension_steps"])
        en = self._zzz(rows)
        en["ascension_steps"].reverse()
        zzz._merge_bilingual_materials(data, en)
        self.assertFalse(data["ascension_steps"])

    def test_single_level_zzz_summary_can_be_displayed_but_not_confirmed_ready(self):
        data = self._zzz([{"key": "50", "materials": [{"name": "丁尼", "amount": 400000}]}])
        card, _ = zzz.assemble_zzz_character(
            {"name": "知更鸟", "rarity_grade": "S", "element": "以太", "specialty": "防护"},
            data, {}, {}, {}, zzz.load_i18n_terms(),
        )
        self.assertNotIn("hoyowiki_materials_partial", card["meta"])
        self.assertTrue(card["meta"]["hoyowiki_ascension_unverified"])
        q = parse_query("zzz 知更鸟 晋升", discover_adapters())
        result = build_plan(q, "绝区零", [card], {"丁尼": 900000})
        self.assertEqual(result.items[0].balance, "待核")
        self.assertEqual(result.ready, 0)
        self.assertEqual(_costs_for(card, "主动技能"), {"丁尼": 1500000})

    def test_manual_override_or_malformed_detail_blocks_only_affected_group(self):
        card = _card("nte", "妮夏", parse_station_profile(_station(), "妮夏")["materials"])
        for value in [True, 1.0, "1", -1, 0, 999, 10 ** 13]:
            edited = deepcopy(card)
            edited["materials"]["steps"]["ascension"]["突破"][0]["甲硬币"] = value
            self.assertEqual(set(verified_groups("nte", edited)), {"skill_upgrade"})
            with self.assertRaisesRegex(MaterialError, "整组"):
                _costs_for(edited, "突破 2-3")
            self.assertEqual(_costs_for(edited, "突破")["甲硬币"], 525000)
            self.assertIn("coverage_lost:material_steps:ascension", card_regressions(card, edited))
        old = deepcopy(card)
        old["materials"].pop("steps")
        self.assertNotIn("coverage_lost:material_steps:ascension", card_regressions(old, card))
        self.assertEqual(_costs_for(old, ""), _costs_for(card, ""))
