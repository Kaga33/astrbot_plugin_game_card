"""双源分歧复核、旧档升级和证据失效时的保护。"""
import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from core import CatalogEntry, get_adapter, get_runtime_paths
from core.dict_cache import card_regressions
from core.games import hoyo_card
from core.games.hoyo_materials import build_materials
from core.games.hsr import promotions
from core.material_steps import (GROUPS, confirmed_source, inspect_groups, material_conflicts,
                                 retain_material_checks, source_checks)
from core.materials import MaterialError
from core.renderer import render_and_commit_character
from tests.test_hoyo_cards import _test_card
from tests.test_hoyo_materials import _card, _genshin, _hsr, _official_gi, _plan


def _resolve_talents(answer):
    card = _test_card("genshin")
    meta = card["meta"]
    entry = CatalogEntry(meta["entry_id"], card["character"]["name"],
                         raw={"avatar_id": meta["avatar_id"]}, is_preview=False)
    profile = _genshin()
    wiki = _official_gi(profile)
    profile["items"]["6"]["name"] = "新书"
    with patch("core.games.genshin.calculator.verify_costs", side_effect=answer) as calc:
        card["materials"] = build_materials(
            "genshin", profile, wiki, cache_dir=Path(), entry=entry,
            checks=meta.setdefault("material_checks", {}), verification=meta.setdefault("material_verification", {}),
        )
    calc.assert_called_once()
    return json.loads(json.dumps(card))


class MaterialConfirmationTests(unittest.TestCase):
    def test_no_extra_request_for_one_source_equal_sources_or_preview(self):
        profile = _genshin()
        wiki = _official_gi(profile)
        entry = CatalogEntry("1", "测试", is_preview=False)
        with patch("core.games.genshin.calculator.verify_costs") as api:
            for p, w in ((profile, {}), ({}, wiki), (profile, wiki)):
                mats = build_materials("genshin", p, w, cache_dir=Path(), entry=entry, checks={}, verification={})
                self.assertIn("skill_upgrade", mats)
            profile["items"]["6"]["name"] = "新书"
            for preview in (True, None):
                mats = build_materials("genshin", profile, wiki, cache_dir=Path(), entry=replace(entry, is_preview=preview),
                                       checks={}, verification={})
                self.assertNotIn("skill_upgrade", mats)
            api.assert_not_called()

    def test_either_whole_table_may_win_and_verified_old_card_survives_outage(self):
        for key, book, label in (("wiki", "书丙", "国服图鉴"), ("yatta", "新书", "Yatta")):
            card = _resolve_talents(lambda e, p, diffs, **kw: [d[key] for d in diffs])
            self.assertFalse(inspect_groups("genshin", card)[0])
            self.assertEqual(_plan(card, "元素爆发 1-2").warnings, ())
            self.assertIn(book, {row.name for row in _plan(card, "元素爆发 1-2").items})
            self.assertIn(f"整组采用{label}明细", hoyo_card.knowledge_base("genshin", card))
            self.assertTrue(card["meta"]["material_checks"]["skill_upgrade"])
            outage = _resolve_talents(TimeoutError())
            self.assertIn("coverage_lost:material_steps:skill_upgrade",
                          card_regressions(card, outage, game_id="genshin"))
            self.assertFalse(_plan(outage, "突破").warnings)
            with self.assertRaisesRegex(MaterialError, "来源不一致"):
                _plan(outage, "天赋")

    def test_inconsistent_incomplete_or_modified_answers_cannot_unlock_the_group(self):
        for answer in (lambda e, p, d, **kw: [d[0]["wiki"]] + [r["yatta"] for r in d[1:]],
                       lambda e, p, d, **kw: [d[0]["yatta"]],
                       lambda e, p, d, **kw: [r["yatta"] | {"摩拉": True} for r in d]):
            card = _resolve_talents(answer)
            self.assertNotIn("skill_upgrade", card["materials"])
            self.assertFalse(card["meta"]["material_verification"])
        card = _resolve_talents(lambda e, p, d, **kw: [r["yatta"] for r in d])
        for bad in (None, {}, {"skill_upgrade": []}):
            edited = deepcopy(card)
            if bad is None:
                del edited["meta"]["material_checks"]
            else:
                edited["meta"]["material_checks"] = bad
            self.assertEqual(material_conflicts("genshin", edited), {"skill_upgrade"})
            self.assertIn("unresolved_material_conflict:skill_upgrade",
                          card_regressions(card, edited, game_id="genshin"))
        for key, value in (("avatar_id", "10000999"), ("entry_id", "999"), ("method", "StarRailRes"),
                           ("costs", []), ("costs", "错误")):
            edited = deepcopy(card)
            edited["meta"]["material_verification"]["skill_upgrade"][key] = value
            self.assertEqual(material_conflicts("genshin", edited), {"skill_upgrade"})
            self.assertNotIn("新书", hoyo_card.knowledge_base("genshin", edited))
        # 汇总数不变，交换两个等级消耗仍不能沿用核验结果。
        steps = card["materials"]["steps"]["skill_upgrade"]["元素爆发"]
        steps[0], steps[1] = steps[1], steps[0]
        self.assertEqual(material_conflicts("genshin", card), {"skill_upgrade"})

    def test_proof_binds_undisputed_levels_and_both_original_reports(self):
        card = _resolve_talents(lambda e, p, d, **kw: [r["yatta"] for r in d])
        display = deepcopy(card)
        display["materials"]["skill_upgrade"].reverse()
        display["materials"]["skill_upgrade"][0]["icon_local"] = "新图"
        self.assertFalse(material_conflicts("genshin", json.loads(json.dumps(display, sort_keys=True))))
        for edit in ("other_slot", "losing_source", "different_issue", "missing_fingerprint"):
            changed = deepcopy(card)
            diff = changed["meta"]["material_checks"]["skill_upgrade"][0]
            if edit == "other_slot":
                rows = changed["materials"]["steps"]["skill_upgrade"]["普通攻击"]
                rows[0], rows[1] = rows[1], rows[0]
            elif edit == "losing_source":
                diff["wiki"]["书丙"] += 1
            elif edit == "different_issue":
                changed["meta"]["material_checks"]["skill_upgrade"].pop()
                changed["meta"]["material_verification"]["skill_upgrade"]["costs"].pop()
            else:
                del changed["meta"]["material_verification"]["skill_upgrade"]["fingerprint"]
            self.assertEqual(material_conflicts("genshin", changed), {"skill_upgrade"}, edit)
            with self.assertRaisesRegex(MaterialError, "来源不一致"):
                _plan(changed, "普通攻击 1-2")
            self.assertFalse(_plan(changed, "突破").warnings)

    def test_single_source_cannot_change_previously_agreed_levels_even_after_repeated_refresh(self):
        source = _genshin()
        old = _test_card("genshin")
        old["materials"] = build_materials("genshin", source, _official_gi(source), cache_dir=Path(),
                                            checks=old["meta"].setdefault("material_checks", {}))
        single = deepcopy(old)
        single["meta"].pop("material_checks")
        single["materials"] = build_materials("genshin", source, {}, cache_dir=Path())
        for card in (old, single):
            for key in card["materials"]["steps"]:
                for item in card["materials"][key]:
                    item["icon_local"] = "图"
        single["materials"]["skill_upgrade"].reverse()
        single["character"]["description"] = "补齐的说明"
        for _ in range(2):
            fresh = deepcopy(single)
            retain_material_checks("genshin", old, fresh)
            self.assertEqual(set(fresh["meta"]["material_checks_retained"]), {"ascension_90", "skill_upgrade"})
            self.assertFalse(source_checks("genshin", fresh))
            self.assertFalse(card_regressions(old, fresh, game_id="genshin"))
            old = json.loads(json.dumps(fresh))
        source["items"]["6"]["name"] = "另一种书"
        wrong = deepcopy(old)
        wrong["materials"] = build_materials("genshin", source, {}, cache_dir=Path())
        retain_material_checks("genshin", old, wrong)
        self.assertEqual(wrong["meta"]["material_checks_retained"], ["ascension_90"])
        reason = "coverage_lost:material_check:skill_upgrade"
        self.assertIn(reason, card_regressions(old, wrong, game_id="genshin"))
        dual = deepcopy(wrong)
        dual["materials"] = build_materials("genshin", source, _official_gi(source), cache_dir=Path(),
                                             checks=dual["meta"].setdefault("material_checks", {}))
        retain_material_checks("genshin", old, dual)
        self.assertNotIn("material_checks_retained", dual["meta"])
        self.assertNotIn(reason, card_regressions(old, dual, game_id="genshin"))
        wrong["meta"].update(material_overrides=["skill_upgrade"], overrides_applied=["手工表"])
        self.assertNotIn(reason, card_regressions(old, wrong, game_id="genshin"))

    def test_recheck_agreement_at_commit_if_another_writer_updated_during_render(self):
        old = _test_card("genshin")
        old["meta"]["material_checks"] = {"skill_upgrade": []}
        old["materials"]["steps"]["skill_upgrade"]["普通攻击"][:2] = [{"测试材料": 2}, {"测试材料": 3}]
        old["materials"]["skill_upgrade"][0]["count"] += 3
        staged = deepcopy(old)
        del staged["meta"]["material_checks"]
        retain_material_checks("genshin", old, staged)
        self.assertFalse(card_regressions(old, staged, game_id="genshin"))
        latest = deepcopy(old)
        # 总数和抓取时间均不变，仅调整同一技能的两级分配。
        steps = latest["materials"]["steps"]["skill_upgrade"]["普通攻击"]
        steps[0], steps[1] = steps[1], steps[0]
        with tempfile.TemporaryDirectory() as td:
            gp = get_runtime_paths(td).for_game("genshin")
            gp.ensure_dirs()
            name = old["character"]["name"]
            jp, md, png = (folder / (name + ext) for folder, ext in (
                (gp.chars_dir, ".json"), (gp.kb_docs_dir, ".md"), (gp.cards_dir, ".png")))
            jp.write_text(json.dumps(old), encoding="utf8")

            def concurrent_update(_page, _env, _card, temp, **kwargs):
                temp.write_bytes(b"staged")
                png.write_bytes(b"latest")
                md.write_text("latest", encoding="utf8")
                jp.write_text(json.dumps(latest), encoding="utf8")
                return 1800, 3000

            with (patch("core.renderer.render_card_png", side_effect=concurrent_update),
                  self.assertRaisesRegex(ValueError, "取消覆盖")):
                render_and_commit_character(None, None, staged, "staged", jp, md, png,
                                            runtime_paths=gp, game_id="genshin")
            self.assertEqual(json.loads(jp.read_text(encoding="utf8")), latest)
            self.assertEqual(md.read_text(encoding="utf8"), "latest")
            self.assertEqual(png.read_bytes(), b"latest")
            self.assertEqual(list(gp.cards_dir.glob("*.png")), [png])

    def test_star_rail_single_source_cannot_change_a_confirmed_ascension(self):
        old = _test_card("hsr")
        old["meta"]["material_checks"] = {"ascension_80": []}
        new = deepcopy(old)
        new["meta"].pop("material_checks")
        new["materials"]["steps"]["ascension_80"]["晋阶"][0] = {"测试材料": 10}
        new["materials"]["ascension_80"][0]["count"] += 9
        retain_material_checks("hsr", old, new)
        self.assertNotIn("material_checks_retained", new["meta"])
        self.assertIn("coverage_lost:material_check:ascension_80", card_regressions(old, new, game_id="hsr"))

    def test_single_source_with_icon_change_or_unrelated_slot_is_not_a_manual_resolution(self):
        old = _resolve_talents(lambda e, p, d, **kw: [r["yatta"] for r in d])
        ad, ch = get_adapter("genshin"), old["character"]
        ch["en_name"] = ""
        entry = CatalogEntry(ch["entry_id"], ch["name"], element=ch["element"], is_preview=False,
                             raw={"avatar_id": ch["avatar_id"], "weapon_type": ch["weapon_type"]})
        source = _genshin()
        original = build_materials("genshin", source, {}, cache_dir=Path())
        steps = original["steps"]["skill_upgrade"]
        changed = deepcopy(original["skill_upgrade"])
        changed[0]["icon_url"] = "https://example.invalid/item.png"
        other = deepcopy(steps["普通攻击"])
        other[0], other[1] = other[1], other[0]
        with (tempfile.TemporaryDirectory() as td,
              patch.object(hoyo_card, "load_sources", return_value=({}, source)),
              patch.object(ad, "parse_profile", side_effect=lambda *_: deepcopy(old)),
              patch.object(hoyo_card, "localize"), patch.object(ad, "fetch_guide", return_value={})):
            gp = get_runtime_paths(td).for_game("genshin")
            gp.ensure_dirs()
            target = gp.overrides_dir / f"{entry.name}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            for edited, complete in (({"skill_upgrade": changed}, False),
                                     ({"steps": {"skill_upgrade": {"普通攻击": other}}}, False),
                                     ({"steps": {"skill_upgrade": steps}}, True)):
                target.write_text(json.dumps({"materials": edited}), encoding="utf8")
                card = hoyo_card.assemble(ad, entry, [entry], gp, "hash", proxy=None, failed_urls=set())
                self.assertEqual("skill_upgrade" in card["meta"]["material_overrides"], complete)
                reasons = card_regressions(old, card, game_id="genshin")
                self.assertEqual("unresolved_material_conflict:skill_upgrade" in reasons, not complete)
                self.assertEqual("采用手工提供" in hoyo_card.knowledge_base("genshin", card), complete)

    def test_servant_attack_description_reuses_exactly_one_talent_table(self):
        profile = _hsr("记忆")
        original = _card("hsr", profile)["materials"]["steps"]["memosprite_upgrade"]
        node, = profile["traces"]["servantSkills"]["talents"].values()
        node["pointType"] = "Servant"
        node["skillList"]["1"].update(name="灼掠幽墟的晦翼", icon="Servant04")
        extra = {"type": "忆灵技", "attackType": "Servant", "name": "灼掠幽墟的晦翼", "icon": "Servant04"}
        node["skillList"]["3"] = extra
        self.assertEqual(_card("hsr", profile)["materials"]["steps"]["memosprite_upgrade"], original)
        for change in ({"name": "不同名称"}, {"icon": "Other"}, {"promote": {"1": {}}}, {"attackType": None}):
            with patch.dict(extra, change):
                self.assertNotIn("memosprite_upgrade", _card("hsr", profile)["materials"])

    def test_experience_currency_never_decides_a_stage(self):
        group = GROUPS["hsr"][0]
        diff = {"slot": "晋阶", "target": 3, "wiki": {"信用点": 16000, "材料": 2},
                "yatta": {"信用点": 12800, "材料": 2}}
        self.assertEqual(confirmed_source(group, [diff], "calculator", [{"材料": 2}]), "")
        self.assertEqual(confirmed_source(group, [diff], "StarRailRes", [{"信用点": 12800}]), "yatta")
        diff["wiki"]["材料"] = 3
        self.assertEqual(confirmed_source(group, [diff], "StarRailRes", [{"信用点": 12800}]), "")
        diff["wiki"]["信用点"] = 12800
        self.assertEqual(confirmed_source(group, [diff], "calculator", [{"材料": 2}]), "yatta")
        self.assertEqual(confirmed_source(group, [diff], "calculator", [diff["yatta"]]), "")

    def test_recheck_only_relevant_old_gaps_once(self):
        adapter = get_adapter("genshin")
        card = _resolve_talents(TimeoutError())
        card["meta"]["profile_check_revision"] = 2
        self.assertFalse(adapter.profile_check_is_current(card))
        card["meta"]["profile_check_revision"] = hoyo_card.PROFILE_CHECK_REVISION
        self.assertTrue(adapter.profile_check_is_current(card))
        traveler = _test_card("genshin")
        traveler["skills"].pop("priority_text", None)
        traveler["meta"]["profile_check_revision"] = 2
        self.assertTrue(adapter.profile_check_is_current(traveler))
        traveler["character"]["name"] = "旅行者·冰（女）"
        self.assertFalse(adapter.profile_check_is_current(traveler))
        traveler["meta"].pop("profile_check_revision")
        self.assertFalse(adapter.profile_check_is_current(traveler))
        hsr = get_adapter("hsr")
        hero = _test_card("hsr")
        hero["meta"]["profile_check_revision"] = 2
        hero["character"]["path"] = "记忆"
        hero["skills"].pop("priority_text", None)
        self.assertFalse(hsr.profile_check_is_current(hero))
        hero["meta"]["profile_check_revision"] = hoyo_card.PROFILE_CHECK_REVISION
        self.assertTrue(hsr.profile_check_is_current(hero))


class PromotionSourcesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        self.entry = CatalogEntry("2300", "黄泉", rarity=5, element="雷", is_preview=False,
                                  raw={"avatar_id": "1308", "path": "虚无"})
        self.profile = _hsr()
        self.profile.update(name="黄泉", types={"pathType": {"id": "Warlock", "name": "虚无"},
                                              "combatType": {"id": "Thunder", "name": "雷"}})
        mats = [[{"id": k, "num": n} for k, n in step["costItems"].items()]
                for step in reversed(self.profile["upgrade"])]
        self.people = {"1308": {"id": "1308", "name": "黄泉", "rarity": 5, "path": "Warlock", "element": "Thunder"}}
        self.costs = {"1308": {"id": "1308", "materials": mats + [[]]}}
        self.diff = [{"slot": "晋阶", "target": 3, "wiki": {"信用点": 15000, "素材": 5, "行迹素材": 2},
                      "yatta": {"信用点": 1500, "素材": 5, "行迹素材": 2}}]

    def verify(self):
        return promotions.verify_credits(self.entry, self.profile, self.diff, cache_dir=self.cache)

    def test_matching_all_six_stages_and_reuse_of_verified_cache(self):
        with patch.object(promotions, "http_get_json", side_effect=[TimeoutError(), self.people, self.costs]) as get:
            self.assertEqual(self.verify(), [{"信用点": 1500}])
            self.assertEqual(self.verify(), [{"信用点": 1500}])
            self.assertEqual(get.call_count, 3)
        self.entry = replace(self.entry, is_preview=True)
        self.assertEqual(self.verify(), [])

    def test_reject_wrong_character_moved_row_and_unrelated_disagreement(self):
        for change in ("name", "path", "shift", "duplicate", "other"):
            people, tables = deepcopy(self.people), deepcopy(self.costs)
            items = tables["1308"]["materials"]
            if change in ("name", "path"):
                people["1308"][change] = "错误"
            elif change == "shift":
                items[2], items[3] = items[3], items[2]
            elif change == "duplicate":
                items[2][1]["id"] = "2"
            else:
                items[5][0]["num"] += 1
            with patch.object(promotions, "http_get_json", side_effect=[people, tables]):
                self.assertFalse(self.verify(), change)
        self.assertFalse(list(self.cache.iterdir()))


class TeamUpgradeTests(unittest.TestCase):
    def test_only_other_positions_can_be_dropped_when_a_pending_build_becomes_complete(self):
        new = _test_card("genshin")
        new["meta"].update(team_source="原神 BWIKI", build_role="星烁辅助")
        team = new["teams"]["items"][0]
        team.update(tag="雷电将军 · 辅助", note="示例命座　行秋 2 命")
        old = deepcopy(new)
        old["meta"].update(guide_pending=True, team_source="Genshin-Builds", build_role="")
        old.update(weapons={}, artifacts={})
        old["skills"]["priority_text"] = ""
        other = deepcopy(team)
        other.update(tag="雷电将军 · 主输出", note="")
        other["members"][1]["name"] = "钟离"
        old["teams"]["items"].append(other)
        self.assertFalse(card_regressions(old, new, game_id="genshin"))
        for flag in ("overrides_applied", "build_role"):
            guarded = deepcopy(old)
            guarded["meta"][flag] = "已有依据"
            self.assertIn("coverage_lost:team:icons", card_regressions(guarded, new, game_id="genshin"))
        other["tag"] = team["tag"]
        self.assertIn("coverage_lost:team:icons", card_regressions(old, new, game_id="genshin"))
        other["tag"] = "雷电将军 · 主输出"
        team["note"] = ""
        self.assertIn("coverage_lost:team_context", card_regressions(old, new, game_id="genshin"))
