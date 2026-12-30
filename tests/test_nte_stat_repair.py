"""异环 Prydwen 毕业面板及历史卡片保护。"""
from __future__ import annotations

import json
import unittest
from copy import deepcopy

from core.dict_cache import card_regressions
from core.games.nte.adapter import NteAdapter
from core.games.nte.legacy import retired_stats
from core.games.nte.sources import (
    assemble_nte_character, build_nte_dictionaries, build_nte_kb_markdown,
    load_i18n_terms, parse_prydwen_nte_rsc,
)


def _source(raw, stats, slug="exe"):
    bundle = {
        "character": {"slug": slug, "is_upcoming": False, "endgame_stats": raw},
        "arcRecs": [{"arc": "Day Off"}], "setRecs": [], "statsRecs": stats,
    }
    payload = "84:" + json.dumps([0, 1, 2, bundle]) + "\n"
    return parse_prydwen_nte_rsc(f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>")


def _cards():
    old = {
        "meta": {"game_id": "nte", "entry_id": "prydwen:exe", "schema_version": 1,
                 "fetched_at": "2026-12-16 03:22:51"},
        "character": {"name": "Exe", "element": "暗", "rarity_grade": "S", "arc_compat": "等离子"},
        "cartridges": {"sets": [{"name": "迪亚波罗斯"}], "main_stats": ["暗系伤害%", "暴击率"],
                       "sub_stats": ["暴击伤害", "攻击力%"]},
        "arcs": {"items": [{"name": "虚线彼方"}]},
        "graduation_stats": {"items": [
            {"label": "攻击力", "sub": "毕业参考面板", "value": "2100+ 676 Base Attack + 570 Signature Arc"},
            {"label": "暴击率", "sub": "毕业参考面板", "value": "67% - 97%+ 5% Base Crit + 10% Cartridge Sub"},
        ]},
    }
    new = deepcopy(old)
    new["meta"].update(schema_version=2, prydwen_stats_empty=True, profile_name="Exe")
    new["cartridges"].update(main_stats=[], sub_stats=[])
    new["graduation_stats"]["items"] = [
        {"label": "攻击力", "value": "2100+"}, {"label": "暴击率", "value": "67% - 97%+"},
    ]
    return old, new


class NtePanelTests(unittest.TestCase):
    def test_numeric_thresholds_exclude_nested_calculations(self):
        raw = ("<ul><li><p>ATK: <strong>2100+</strong></p>"
               "<ul><li>676 Base Attack</li><li>28% Signature Arc</li></ul></li>"
               "<li><p>Crit Rate: <b>67%</b> - <b>97%+</b></p><ul><li>5% Base Crit</li></ul></li></ul>")
        result = _source(raw, [])
        self.assertEqual(result["endgameItems"], [
            {"label": "ATK", "value": "2100+"}, {"label": "Crit Rate", "value": "67% - 97%+"},
        ])
        self.assertTrue(result["statsRecsEmpty"])
        for value in (None, "$undefined", "$55", [None], [{"character": "zero"}]):
            with self.subTest(value=value):
                self.assertFalse(_source(raw, value)["statsRecsEmpty"])

    def test_ambiguous_builds_cannot_mix_or_rely_on_page_order(self):
        raw = ("<h6><b>The Rain That Shook the World:</b></h6><ul><li>ATK: 2000+</li></ul>"
               "<h6><b>Day Off:</b></h6><ul><li>ATK: 2600+</li></ul>")
        stats = [{"character": "zero", "name": "Day Off", "console_main": "Crit Rate > ATK %"},
                 {"character": "zero", "name": "The Rain That Shook the World", "console_main": "Cycle Intensity"}]
        source = _source(raw, stats, "zero")
        terms = load_i18n_terms()
        entry = {"entry_id": "7107", "name": "异能者·零", "prydwen_slug": "zero"}
        dictionaries = build_nte_dictionaries([entry], [], {}, terms=terms)
        card, md = assemble_nte_character(entry, {}, {}, source, dictionaries, terms)
        self.assertEqual(card["cartridges"]["main_stats"], ["暴击率", "攻击力%"])
        self.assertEqual(card["graduation_stats"]["items"], [
            {"label": "攻击力", "value": "2600+", "sub": "弧盘 · 休息日", "highlight": True},
        ])
        self.assertIn("2600+ 弧盘 · 休息日", md)
        self.assertNotIn("2000+", md)
        self.assertEqual(_source(raw * 2, stats, "zero")["endgameItems"], [])
        self.assertEqual(_source(raw, stats, "exe")["endgameItems"], [])
        self.assertEqual(_source("<li>ATK: 2000+</li><li>ATK: 2600+</li>", stats, "zero")["endgameItems"], [])

    def test_cache_hides_mixed_targets_and_requests_profile_review(self):
        _, data = _cards()
        data["graduation_stats"]["items"].append({"label": "攻击力", "value": "2600+"})
        adapter = NteAdapter()
        self.assertIn("mixed_graduation_stats", adapter.check_guide_readiness(data).missing_fields)
        self.assertTrue(adapter.needs_display_review(data))
        self.assertFalse(adapter.needs_recommendation_review(data))
        self.assertFalse(adapter.prepare_render_context(data)["graduation_stats"])
        data["meta"]["overrides_applied"] = True
        self.assertFalse(adapter.needs_display_review(data))
        self.assertEqual(len(adapter.prepare_render_context(data)["graduation_stats"]["items"]), 3)

    def test_offline_cleans_only_recognized_legacy_rows_and_preserves_source(self):
        old, _ = _cards()
        original = deepcopy(old)
        adapter = NteAdapter()
        view = adapter.prepare_render_context(old)
        self.assertEqual([r["value"] for r in view["graduation_stats"]["items"]], ["2100+", "67% - 97%+"])
        self.assertNotIn("main_stats", view["cartridges"])
        self.assertTrue(view["cartridges"]["sets"])
        self.assertFalse(adapter.evaluate_quality(view))
        self.assertEqual(old, original)
        self.assertTrue(adapter.block_incomplete_push(old))
        old["graduation_stats"]["items"][0]["value"] = "2100+ conditional effect"
        self.assertIn("english_leak:graduation_value", adapter.evaluate_quality(adapter.prepare_render_context(old)))

    def test_migration_requires_exact_archive_and_protects_other_content(self):
        old, new = _cards()
        reason = "coverage_lost:cartridges:main_stats"
        self.assertIn(reason, card_regressions(old, new, game_id="nte"))
        archived = new["cartridges"]["legacy_stats"] = retired_stats(old, new)
        self.assertEqual(archived["main_stats"], old["cartridges"]["main_stats"])
        self.assertEqual(archived["sub_stats"], old["cartridges"]["sub_stats"])
        self.assertEqual(archived["fetched_at"], old["meta"]["fetched_at"])
        self.assertFalse(card_regressions(old, new, game_id="nte"))
        self.assertNotIn("空幕主词条", build_nte_kb_markdown(new))
        for key, value in (("prydwen_stats_empty", False), ("entry_id", "prydwen:zero"),
                           ("overrides_applied", True), ("guide_pending", True)):
            other = deepcopy(new)
            other["meta"][key] = value
            self.assertIn(reason, card_regressions(old, other, game_id="nte"))
        refreshed = deepcopy(new)
        refreshed["cartridges"]["main_stats"] = ["暴击率"]
        self.assertIn(reason, card_regressions(refreshed, new, game_id="nte"))
        self.assertEqual(retired_stats(new, refreshed), archived)
        new["arcs"] = {}
        self.assertIn("coverage_lost:arcs:items", card_regressions(old, new, game_id="nte"))
        old["cartridges"]["sub_stats"].append("暴击率")
        self.assertIn(reason, card_regressions(old, new, game_id="nte"))

    def test_clean_or_manually_corrected_old_card_cannot_retire_its_stats(self):
        old, new = _cards()
        old["meta"]["overrides_applied"] = True
        self.assertFalse(retired_stats(old, new))
        old["meta"].pop("overrides_applied")
        old["graduation_stats"] = new["graduation_stats"]
        self.assertFalse(retired_stats(old, new))
