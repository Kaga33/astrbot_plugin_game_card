"""终末地和异环配队的角色归属、历史卡复核与推送保护。"""

import json
import tempfile
import unittest
from copy import deepcopy
from unittest.mock import patch

from core.dict_cache import card_regressions
from core.games.endfield import sources as endfield
from core.games.endfield.adapter import EndfieldAdapter
from core.games.nte import sources as nte
from core.games.nte.adapter import NteAdapter
from core.models import CatalogEntry
from core.paths import RuntimePaths
from core.quality import nte_guide_gaps
from core.renderer import get_template_hash
from core.scheduler import UpdateScheduler


def _card(game, name, mate):
    def nodes(*numbers):
        return [{"node_num": i, "title": f"节点{i}", "summary": "已核实的效果"} for i in numbers]

    card = {
        "meta": {"game_id": game.game_id, "profile_name": name, "schema_version": game.schema_version},
        "character": {"name": name},
        "skills": {"priority": [{"slot": f"槽位{i}", "name": f"招式{i}"} for i in range(4)],
                   "priority_text": "槽位一 > 槽位二"},
        "teams": {"items": [{"members": [{"name": name}, {"name": mate}]}]},
    }
    if game.game_id == "endfield":
        card["character"].update(role_comment="干员简介", faction="阵营", main_stat="力量", sub_stat="敏捷",
                                 potentials=nodes(1, 2, 3, 4, 5))
        card.update(weapons={"items": [{"name": "武器"}]}, gear={"sets": [{"name": "套装"}]})
        groups = ("elite_materials", "skill_materials", "mastery_materials")
    else:
        card["character"].update(awakenings=nodes(1, 2, 3, 4, 5, 6), resonances=nodes(3, 6))
        card.update(arcs={"items": [{"name": "弧盘"}]}, cartridges={"sets": [{"name": "卡带"}]})
        groups = ("ascension", "skill_upgrade")
    card["materials"] = {key: [{"name": "材料", "count": 1}] for key in groups}
    return card


class TeamIdentityTests(unittest.TestCase):
    def test_endfield_rejects_wrong_team_before_binding_and_accepts_team_setup(self):
        terms = endfield.load_i18n_terms()
        roster = [{"name": "安塔尔", "icon_url": "https://example.org/antal.png"}]
        dictionaries = endfield.build_endfield_dictionaries(roster, [], {}, terms)
        p = {
            "teams": [
                {"Member_1_Name": "antal", "Member_2_Name": "perlica"},
                {"Member_1_Name": "kay", "Member_2_Name": "antal", "Member_3_Name": "安塔尔"},
                {"Member_1_Name": "kay", "Member_2_Name": "antal", "Member_3_Name": "   "},
            ],
            "teamSetup": {"Member_1_Name": "perlica", "Member_2_Name": "kay"},
        }
        with patch.object(endfield, "AssetLocalizer") as localizer:
            card, _ = endfield.assemble_endfield_character(
                {"name": "小刻"}, {}, p, dictionaries, terms, game_paths=object(),
            )
        self.assertEqual([t["name"] for t in card["teams"]["items"]], ["小刻 · 佩丽卡"])
        self.assertFalse(any("安塔尔" in c.args[3] for c in localizer.return_value.bind.call_args_list))

    def test_nte_rejects_duplicate_members_and_keeps_real_synergy(self):
        terms = nte.load_i18n_terms()
        dictionaries = nte.build_nte_dictionaries([], [], {}, terms=terms)
        p = {
            "character": {"slug": "zankou"},
            "teams": [
                {"slot_1": "haniel", "slot_2": "iroi"},
                {"slot_1": "zankou", "slot_2": "haniel", "slot_3": "哈尼娅"},
                {"slot_1": "zankou", "slot_2": "haniel", "slot_3": "   "},
            ],
            "synergies": [{"synergy": "sakiri"}],
        }
        with patch.object(nte, "AssetLocalizer") as localizer:
            card, _ = nte.assemble_nte_character(
                {"name": "残虹"}, {}, {}, p, dictionaries, terms, game_paths=object(),
            )
        self.assertEqual([t["tag"] for t in card["teams"]["items"]], ["协同角色"])
        self.assertEqual(len(card["teams"]["items"][0]["members"]), 2)
        self.assertFalse(any("哈尼娅" in c.args[3] for c in localizer.return_value.bind.call_args_list))

    def test_nte_substitute_must_be_outside_the_selected_team(self):
        terms = nte.load_i18n_terms()
        p = {"character": {"slug": "zankou"}, "teams": [{
            "slot_1": "zankou", "slot_2": "haniel, iroi, 哈尼娅, adler, 阿德勒",
            "slot_3": "iroi", "slot_4": "sakiri",
        }]}
        card, _ = nte.assemble_nte_character(
            {"name": "残虹"}, {}, {}, p, nte.build_nte_dictionaries([], [], {}, terms=terms), terms,
        )
        self.assertEqual(card["teams"]["items"][0]["note"], "哈尼娅可换阿德勒")

    def test_bad_member_list_cannot_hide_behind_another_team_or_overwrite_a_good_card(self):
        for game, name, mate in ((EndfieldAdapter(), "小刻", "佩丽卡"), (NteAdapter(), "残虹", "异能者·零")):
            good = _card(game, name, mate)
            self.assertTrue(game.check_guide_readiness(good).ready)
            self.assertFalse(game.needs_profile_update(good))
            self.assertFalse(game.block_incomplete_push(good))
            for members in ([], [{"name": mate}, {"name": "其他人"}], [{"name": name}, {"name": "  "}],
                            [{"name": name}, {"name": mate}, {"name": mate.replace("·", "")}],
                            [{"name": name}, {"name": f" {name} "}], [{"name": name}, {}]):
                with self.subTest(game=game.game_id, members=members):
                    bad = deepcopy(good)
                    bad["teams"]["items"].append({"members": members})
                    self.assertIn("invalid_team_members", game.check_guide_readiness(bad).missing_fields)
                    self.assertTrue(game.needs_profile_update(bad))
                    self.assertTrue(game.block_incomplete_push(bad))
                    view = game.prepare_render_context(bad)
                    self.assertEqual(view["teams"], good["teams"])
                    self.assertEqual(len(bad["teams"]["items"]), 2)
                    self.assertIn("invalid_team_members", card_regressions(good, bad, game_id=game.game_id))
                    self.assertFalse(card_regressions(bad, good, game_id=game.game_id))
            good["teams"]["items"] = [{"name": "旧配队"}]
            self.assertTrue(game.check_guide_readiness(good).ready)
            self.assertFalse(game.needs_profile_update(good))

    def test_nte_domestic_guide_needs_four_distinct_normalized_names(self):
        card = _card(NteAdapter(), "残虹", "异能者·零")
        self.assertIn("full_team", nte_guide_gaps(card))
        members = card["teams"]["items"][0]["members"]
        members.extend([{"name": "哈尼娅"}, {"name": "异能者零"}])
        self.assertIn("full_team", nte_guide_gaps(card))
        members[-1] = {"name": "娜娜莉"}
        self.assertNotIn("full_team", nte_guide_gaps(card))


class LegacyGuideTests(unittest.TestCase):
    examples = (
        (EndfieldAdapter(), "小刻", 3, ("终结技", "战技", "连携技", "普通攻击"),
         ("专精三", "Lv.9 / 专精", "Lv.8", "Lv.7"), "potentials", "potential_summary"),
        (NteAdapter(), "曳尔沐", 1, ("变轨技能", "极轨终结", "普通攻击", "援护技"),
         ("Lv.10", "Lv.9", "Lv.8", "Lv.7"), "awakenings", "awakening_summary"),
    )

    def test_old_recommendations_hidden_offline_and_rechecked_after_restart(self):
        for game, name, version, slots, levels, nodes, summary in self.examples:
            with self.subTest(game=game.game_id), tempfile.TemporaryDirectory() as tmp:
                root = RuntimePaths.from_data_dir(tmp)
                gp = root.for_game(game.game_id)
                gp.ensure_dirs()
                old = _card(game, name, "队友")
                old["meta"].update(schema_version=version, template_hash=get_template_hash(game.get_template_path()))
                old["character"][summary] = "旧推荐"
                old["character"][nodes][0].update(recommended=True, gain_badge="+5%")
                old["skills"]["priority_text"] = " > ".join(slots)
                for i, row in enumerate(old["skills"]["priority"]):
                    row.update(slot=slots[i], level_target=levels[i], rank=i + 1)
                before = deepcopy(old)
                view = game.prepare_render_context(old)
                self.assertEqual(before, old)
                self.assertTrue(view["meta"]["guide_pending"])
                self.assertFalse(view["skills"]["priority_text"])
                self.assertFalse(any(row.get("level_target") or row.get("rank") for row in view["skills"]["priority"]))
                self.assertFalse(view["character"][summary])
                self.assertFalse(view["character"][nodes][0]["recommended"])
                self.assertEqual(view["character"][nodes][0]["summary"], "已核实的效果")
                entry = CatalogEntry("17", name)
                scheduler = UpdateScheduler(runtime_paths=root, adapters=[game])
                (gp.chars_dir / f"{name}.json").write_text(json.dumps(old), encoding="utf-8")
                png = gp.cards_dir / f"{name}.png"
                png.write_bytes(b"old")
                state = game.cached_card_state(gp, png)
                self.assertFalse(state.needs_render)
                self.assertTrue(state.repair_on_query)
                self.assertIn("unverified_recommendations", game.check_guide_readiness(old).missing_fields)
                for strict in (True, False):
                    scheduler.push_state.record_sync_outcome(game.game_id, entry, ready=True)
                    self.assertTrue(scheduler.push_state.get_pending_ready_items(game.game_id))
                    self.assertFalse(scheduler._collect_pending_ready(game, require_ready=strict, entries=[entry]))
                    self.assertFalse(scheduler.push_state.get_pending_ready_items(game.game_id))
                old["meta"]["overrides_applied"] = True
                self.assertEqual(game.prepare_render_context(old)["skills"], old["skills"])

    def test_only_exact_synthetic_order_can_be_replaced_by_four_named_skills(self):
        for game, name, version, slots, levels, _, _ in self.examples:
            old = _card(game, name, "队友")
            old["meta"]["schema_version"] = version
            old["skills"]["priority_text"] = " > ".join(slots)
            for i, row in enumerate(old["skills"]["priority"]):
                row.update(slot=slots[i], level_target=levels[i], rank=i + 1)
            new = deepcopy(old)
            new["meta"]["schema_version"] = game.schema_version
            new["skills"] = {"priority": [{"slot": s, "name": f"实际技能{i}"} for i, s in enumerate(slots)]}
            self.assertFalse(card_regressions(old, new))
            for change in ("manual", "order", "missing", "degraded"):
                with self.subTest(game=game.game_id, change=change):
                    src, dst = deepcopy(old), deepcopy(new)
                    if change == "manual":
                        src["meta"]["overrides_applied"] = True
                    elif change == "order":
                        src["skills"]["priority_text"] = " > ".join(reversed(slots))
                    elif change == "missing":
                        dst["skills"]["priority"][0]["name"] = ""
                    else:
                        dst["meta"]["degraded"] = True
                    self.assertIn("coverage_lost:skills:priority_text", card_regressions(src, dst))

    def test_profile_with_missing_equipment_recommendations_rechecks(self):
        for game, name, section in ((EndfieldAdapter(), "小刻", "weapons"), (NteAdapter(), "曳尔沐", "arcs")):
            data = _card(game, name, "队友")
            self.assertFalse(game.needs_profile_update(data))
            data[section]["items"].clear()
            self.assertTrue(game.needs_profile_update(data))
            self.assertTrue(game.block_incomplete_push(data))

    def test_nte_legacy_node_fallbacks_never_replace_real_effects(self):
        game = NteAdapter()
        data = _card(game, "曳尔沐", "队友")
        data["meta"]["schema_version"] = 1
        texts = ["团队增益 +12.0%", "单人增益 +30.0%", "团队 +2.0% · 单人 +8.0%",
                 "解锁后可在配队中按需自选切换该觉醒效果。", "队友伤害提高10%。", "团队增益 +2.0% 持续5秒。"]
        for node, text in zip(data["character"]["awakenings"], texts):
            node["summary"] = text
        view = game.prepare_render_context(data)
        self.assertEqual([n["summary"] for n in view["character"]["awakenings"]], texts[-2:])
        self.assertEqual(len(data["character"]["awakenings"]), 6)
