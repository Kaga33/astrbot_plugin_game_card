"""原神和星铁的真实格式变体、跨源冲突、旧版单卡升级。"""
import json
import tempfile
import time
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from core import CatalogEntry, RuntimePaths, get_adapter
from core.dict_cache import card_regressions
from core.games import hoyo_card
from core.games.genshin import guide
from core.games.hoyo_materials import build_materials
from core.games.hoyo_profile import base_stats, plain
from core.games.hoyo_quality import guide_gaps, needs_team_review, quality_issues
from core.materials import MaterialError
from core.renderer import create_jinja_env
from tests.test_genshin_guide import RAIDEN, ROSTER, _teams_page
from tests.test_hoyo_cards import _module, _test_card
from tests.test_hoyo_materials import _genshin, _official_gi, _plan


def _base(*pairs):
    table = {"tab_name": "90级属性", "attr": [{"key": k, "value": [v]} for k, v in pairs]}
    return base_stats({"modules": [_module("", "role_ascension", {"list": [table]})]}, 90)


class ProfileRepairTests(unittest.TestCase):
    def test_links_gender_and_player_name(self):
        self.assertEqual(plain("以{LINK#S10127}冰雾剑{/LINK}触发{LINK#N10001}冻结{/LINK}"), "以冰雾剑触发冻结")
        for name, expected in (("开拓者·记忆（男）", "少年"), ("开拓者·欢愉（女）", "少女")):
            for raw in ("{F#少女}{M#少年}", "{M#少年}{F#少女}"):
                self.assertEqual(plain(raw + "登车", game="hsr", owner=name), expected + "登车")
        self.assertEqual(plain("与{NICKNAME}一起", game="hsr", owner="卡芙卡"), "与开拓者一起")
        for raw in ("{LINK#S12}半句", "多余{/LINK}", "{F#少女}", "{F#少女}{F#少年}", "{RUBY_X}", "{OTHER#1}"):
            self.assertEqual(plain(raw, game="hsr", owner="开拓者·记忆（女）"), "")
        self.assertFalse(plain("{F#少女}{M#少年}", game="hsr", owner="三月七"))

    def test_quality_and_offline_render_use_same_wiki_rules(self):
        for game, field in (("genshin", "constellations"), ("hsr", "eidolons")):
            card = _test_card(game)
            card["character"][field][0]["summary"] = "施放{LINK#T42}技能{/LINK}。"
            ad = get_adapter(game)
            self.assertTrue(any(x.startswith("dirty_wiki_markup:") for x in quality_issues(game, card)))
            self.assertTrue(ad.block_incomplete_push(card))
            self.assertTrue(ad.needs_profile_update(card))
            ctx = ad.prepare_render_context(deepcopy(card))
            html = create_jinja_env().get_template(ad.template_name).render(**ctx)
            self.assertIn("施放技能。", html)
            self.assertNotIn("{LINK", html)
            self.assertIn("{LINK", card["character"][field][0]["summary"])
            self.assertTrue(ctx["meta"]["guide_pending"])

    def test_percent_and_unarmed_variants(self):
        for attack in ("253（无武器230）", "<p>253 （ 230 无武器 ）</p>", "230（无武器）",
                       "无武器：230", "带武器 253 无武器 230", "230"):
            for label in ("生命值", "防御力", "攻击力"):
                pairs = [("生命值", "15185"), ("防御力", "729"), ("攻击力", attack), (label, "28.8%")]
                for values in (pairs, reversed(pairs)):
                    stats = _base(*values)
                    self.assertEqual({r["label"]: r["value"] for r in stats["items"]},
                                     {"生命值": "15185", "防御力": "729", "攻击力": "230", label + "加成": "28.8%"})
        for bad in ("带武器 230", "230（无武器210或220）", "100 + 130"):
            self.assertFalse(_base(("攻击力", bad))["items"])
        self.assertFalse(_base(("生命值", "123"), ("生命值", "456"))["items"])

    def test_legacy_base_labels_do_not_block_verified_corrections(self):
        card = _test_card("genshin")
        old = deepcopy(card)
        old["base_stats"] = {"level": 90, "items": [
            {"label": "突破后" + k, "value": v} for k, v in (("攻击力", "24%"), ("生命值", "12071"), ("防御力", "708"))
        ]}
        card["base_stats"] = _base(("突破后生命值", "12071"), ("突破后防御力", "708"),
                                   ("突破后攻击力", "278（无武器255）"), ("突破后攻击力", "24%"))
        self.assertNotIn("base_stats", guide_gaps("genshin", card))
        self.assertFalse(card_regressions(old, card, game_id="genshin"))
        self.assertTrue(card_regressions(card, old, game_id="genshin"))

    def test_old_percent_missing_core_and_link_repaired_once_with_both_template_versions(self):
        ad = get_adapter("genshin")
        fixed = _test_card("genshin")
        fixed["base_stats"] = _base(("生命值", "12907"), ("防御力", "789"), ("攻击力", "360（无武器337）"))
        name = fixed["character"]["name"]
        entry = CatalogEntry(fixed["meta"]["entry_id"], name, "rev1", is_preview=False)
        for template in ("old", fixed["meta"]["template_hash"]):
            for case in ("percent", "missing", "link"):
                with self.subTest(case=case, template=template), tempfile.TemporaryDirectory() as root:
                    gp = RuntimePaths.from_data_dir(root).for_game("genshin")
                    gp.ensure_dirs()
                    old = deepcopy(fixed)
                    old["meta"].update(template_hash=template, profile_checked_at=int(time.time()), guide_pending=True)
                    if case == "link":
                        old["character"]["constellations"][0]["summary"] = "{LINK#S123}技能{/LINK}"
                    elif case == "missing":
                        old["base_stats"]["items"].pop()
                    else:
                        old["base_stats"]["items"][0]["value"] = "28.8%"
                    doc = gp.chars_dir / (name + ".json")
                    png = gp.cards_dir / (name + ".png")
                    md = gp.kb_docs_dir / (name + ".md")
                    doc.write_text(json.dumps(old), encoding="utf8")
                    md.write_text("旧", encoding="utf8")
                    png.write_bytes(b"old")
                    self.assertTrue(ad.block_incomplete_push(old))
                    self.assertFalse(ad.can_skip_sync(doc, png, md, entry_id=entry.entry_id,
                                                     update_at="rev1", template_hash=template))
                    if case != "link":
                        self.assertFalse(ad.prepare_render_context(deepcopy(old))["base_stats"])
                        self.assertNotIn("级基础属性", hoyo_card.knowledge_base("genshin", old))

                    def update(**kwargs):
                        self.assertEqual(kwargs["chars"], [name])
                        doc.write_text(json.dumps(fixed), encoding="utf8")
                        png.write_bytes(b"repaired")
                        return {"updated": 1, "total": 1}

                    with patch.object(ad, "probe_catalog", return_value=[entry]) as probe, \
                            patch.object(ad, "sync_all", side_effect=update) as sync, \
                            patch("core.games.base.render_single_json") as draw:
                        for _ in range(2):
                            _, result = ad.ensure_character_card(name, data_dir=root)
                            self.assertEqual(result.read_bytes(), b"repaired")
                        probe.assert_called_once()
                        sync.assert_called_once()
                        draw.assert_not_called()

    def test_repaired_parsers_skip_only_the_legacy_cooldown_for_relevant_gaps(self):
        for game, key in (("genshin", "teams"), ("hsr", "relics"), ("hsr", "materials")):
            ad = get_adapter(game)
            card = _test_card(game)
            self.assertTrue(ad.profile_check_is_current(card))
            card[key] = {}
            self.assertFalse(ad.profile_check_is_current(card))
            card["meta"]["profile_check_revision"] = hoyo_card.PROFILE_CHECK_REVISION
            self.assertTrue(ad.profile_check_is_current(card))
            self.assertTrue(ad.needs_profile_update(card))

    def test_material_conflict_records_only_changed_rows_and_stays_isolated(self):
        source = _genshin()
        wiki = _official_gi(source)
        source["items"]["6"]["name"] = "另一种书"
        checks = {}
        card = _test_card("genshin")
        card["materials"] = build_materials("genshin", source, wiki, cache_dir=Path(), checks=checks)
        card["meta"]["material_checks"] = checks
        self.assertEqual(checks["ascension_90"], [])
        conflict = checks["skill_upgrade"][0]
        self.assertNotEqual(conflict["wiki"], conflict["yatta"])
        self.assertGreaterEqual(conflict["target"], 2)
        self.assertNotIn("skill_upgrade", card["materials"])
        self.assertIn("明细不一致", hoyo_card.knowledge_base("genshin", card))
        self.assertFalse(_plan(card, "突破").warnings)
        self.assertIn("材料来源不一致", _plan(card, "").warnings[0])
        self.assertTrue(all(m.partial for m in _plan(card, "").items))
        partial = deepcopy(card)
        partial["materials"]["skill_upgrade"] = [{"name": "摩拉", "count": 999}]
        partial["meta"].update(overrides_applied=["手填"], material_overrides=["skill_upgrade"])
        self.assertIn("明细不一致", hoyo_card.knowledge_base("genshin", partial))
        self.assertNotIn("×999", hoyo_card.knowledge_base("genshin", partial))
        self.assertEqual(_plan(partial, "").items, _plan(card, "").items)
        with self.assertRaisesRegex(MaterialError, "材料来源不一致"):
            _plan(partial, "技能")
        for goal in ("天赋", "元素战技 2-4"):
            with self.assertRaisesRegex(MaterialError, "材料来源不一致"):
                _plan(card, goal)
        single = deepcopy(card)
        single["meta"]["material_checks"] = {}
        single["materials"] = build_materials("genshin", source, {}, cache_dir=Path())
        self.assertIn("unresolved_material_conflict:skill_upgrade", card_regressions(card, single, game_id="genshin"))
        dual = deepcopy(single)
        dual["materials"] = build_materials("genshin", source, _official_gi(source), cache_dir=Path(),
                                            checks=dual["meta"]["material_checks"])
        self.assertFalse(card_regressions(card, dual, game_id="genshin"))

    def test_damaged_source_check_cannot_silently_reenable_totals(self):
        card = _test_card("genshin")
        source = _genshin()
        card["materials"] = build_materials("genshin", source, _official_gi(source), cache_dir=Path())
        for damaged in (False, "旧记录", {"skill_upgrade": None}, {"skill_upgrade": ["坏数据"]}):
            with self.subTest(damaged=damaged):
                old = deepcopy(card)
                old["meta"].update(material_checks=damaged, material_overrides=123, overrides_applied=True)
                self.assertIn("核对记录不完整", hoyo_card.knowledge_base("genshin", old))
                with self.assertRaises(MaterialError):
                    _plan(old, "天赋")
                self.assertIn("unresolved_material_conflict:skill_upgrade",
                              card_regressions(old, card, game_id="genshin"))

    def test_freeze_build_requires_matching_team_and_position(self):
        html = _teams_page(ROSTER).replace("<article>", '<article><h3 class="team">永冻队</h3>')
        roster = [replace(e, element=element) for e, element in zip(ROSTER, ("水", "冰", "冰", "风"))]
        hero = roster[0]
        self.assertFalse(guide._teams(hero, roster, html, build_role="冻结挂水"))
        support = html.replace("Main DPS", "Support")
        teams = guide._teams(hero, roster, support, build_role="冻结挂水")
        self.assertTrue(teams)
        self.assertFalse(guide._teams(hero, ROSTER, support, build_role="冻结挂水"))
        self.assertFalse(guide._teams(hero, roster, support.replace("永冻队", "蒸发队"), build_role="冻结挂水"))
        card = _test_card("genshin")
        card["meta"].update(team_source="Genshin-Builds", build_role="冻结挂水")
        card["character"]["element"] = hero.element
        card["teams"]["items"] = hoyo_card._teams("genshin", hero, roster, {"teams": teams})
        self.assertFalse(needs_team_review("genshin", card))
        del card["teams"]["items"][0]["theme"]
        self.assertTrue(needs_team_review("genshin", card))
        card["teams"]["items"][0]["tag"] = RAIDEN.name + " · 主输出"
        self.assertTrue(needs_team_review("genshin", card))

    def test_rotation_fallback_requires_complete_same_role_sequence(self):
        text = "===作为主C角色===\n*<b>【流程示例】</b>\n" + "".join(
            f":{i}. {{{{图标/攻略|{e.name}}}}}上场，施放技能。\n" for i, e in enumerate(ROSTER, 1))
        team, = guide._wiki_teams(RAIDEN, ROSTER, text, role="风伤主C")
        self.assertEqual(team["tag"], RAIDEN.name + " · 主输出")
        for bad in (text.replace("主C", "辅助"), text.replace(":4.", ":5."), text.replace("行秋", "香菱"),
                    text.replace("行秋", "未知"), text + ":5. 未核实\n"):
            self.assertFalse(guide._wiki_teams(RAIDEN, ROSTER, bad, role="风伤主C"))
