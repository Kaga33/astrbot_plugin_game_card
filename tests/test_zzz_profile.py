"""绝区零资料补全与旧卡迁移。所有响应均由本地小样本构造。"""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from copy import deepcopy
from pathlib import Path
from unittest import mock

from core.dict_cache import AssetLocalizer, card_regressions, first_asset_url, should_preserve_existing_card
from core.games.zzz import sources
from core.games.zzz.adapter import ZzzAdapter, is_zzz_char_missing_data
from core.paths import RuntimePaths, TEMPLATES_DIR
from core.renderer import create_jinja_env


def _module(name, component, rows, **extra):
    return {"name": name, "components": [{"component_id": component, "data": {"list": rows, **extra}}]}


def _page(name, *modules, **extra):
    page = {"name": name, "id": "1229", "menu_id": "8", "modules": list(modules), **extra}
    return {"retcode": 0, "data": {"page": page}}


class TestZzzProfile(unittest.TestCase):
    def setUp(self):
        self.terms = sources.load_i18n_terms()
        self.agent = {"name": "知更鸟", "rarity_grade": "S", "element": "以太", "specialty": "防护"}

    def test_numbered_agent_identity_and_ambiguous_english_fallback(self):
        soldier = {"name": "「11号」"}
        zero = {"name": "零号·安比"}
        obc = {"agents": [soldier, zero]}
        agents = {"en": [{"entry_page_id": "113", "name": "Soldier 0 - Anby"}], "zh": []}
        for zh in ([], [{"entry_page_id": "113", "name": "零号·安比"}]):
            agents["zh"] = zh
            d = sources.build_en_zh_dictionaries({"agents": agents}, obc, self.terms)
            self.assertEqual(d["agents_zh_to_ep"]["零号·安比"], "113")
            self.assertNotIn("「11号」", d["agents_zh_to_ep"])
            self.assertNotIn("11号", d["agents_zh_to_ep"])
        agents["en"].append({"entry_page_id": "114", "name": "Soldier 11"})
        d = sources.build_en_zh_dictionaries({"agents": agents}, obc, self.terms)
        self.assertEqual(d["agents_zh_to_ep"]["「11号」"], "114")
        d["agents_zh_to_ep"]["「11号」"] = "113"
        with self.assertRaises(ValueError):
            sources.assemble_zzz_character(soldier, {"name": "零号·安比"}, {}, {}, d, self.terms)
        agents["en"].append({"entry_page_id": "115", "name": "Soldier 11"})
        ambiguous = sources.build_en_zh_dictionaries({"agents": agents}, obc, self.terms)
        self.assertNotIn("「11号」", ambiguous["agents_zh_to_ep"])
        agents["zh"] = [{"entry_page_id": "113", "name": "「11号」"}]
        conflict = sources.build_en_zh_dictionaries({"agents": agents}, obc, self.terms)
        self.assertNotIn("113", conflict["agents_zh_to_ep"].values())
        self.assertFalse(sources._agent_words_match("anby", "Soldier 0 - Anby"))
        self.assertFalse(sources._agent_words_match("soldier-11", "Soldier 110"))
        self.assertFalse(sources._agent_words_match("rina", "Irina"))

    def test_independent_page_ids_and_verified_title_variants(self):
        for title in ("星徽·比利", "星徽·比利·奇德"):
            d = {"agents_zh_to_ep": {"星徽·比利·奇德": "1073"}, "agent_titles_by_ep": {"1073": title}}
            char = {"name": "星徽·比利·奇德"}
            card, _ = sources.assemble_zzz_character(char, {"name": title}, {}, {}, d, self.terms)
            self.assertEqual(card["meta"]["hoyowiki_id"], "1073")
            with self.assertRaises(ValueError):
                sources.assemble_zzz_character(char, {"name": title, "entry_page_id": "114"}, {}, {}, d, self.terms)
        self.assertTrue(sources._same_agent_title("挽昼", "艾尔妲·挽昼"))
        with mock.patch.object(sources, "http_get_json", return_value=_page("知更鸟", entry_page_id="1230")):
            with self.assertRaises(ValueError):
                sources.fetch_hoyowiki_agent_detail("1229")

    def test_partial_material_rows_recover_without_double_counting(self):
        # 所有图标与三组消耗都存在，此时仍要因组内不可用的个别材料查英文页。
        skills = [{"title": name, "icon_url": "icon.png"} for name in
                  ("普通攻击", "闪避", "支援技", "特殊技", "连携技", "核心技")]
        skills[0]["materials"] = [{"name": "丁尼", "amount": 500000}, {"name": "データ", "amount": 5}]
        skills[-1]["materials"] = [{"name": "丁尼", "amount": 405000}, {"name": "未录入", "amount": "?"}]
        ascension = [{"name": "丁尼", "amount": 800000}, "broken"]
        zh = _page(
            "知更鸟", _module("代理人技能", "agent_talent", skills),
            _module("意象影画", "summaryList", [{"name": f"乐章{i}", "icon_url": "node.png"} for i in range(6)],
                    img_list=[{"icon_url": "banner.png"}]),
            _module("晋升", "ascension", [{"materials": ascension}]),
            header_img_url="stand.png",
            filter_values={key: {"value_types": [{"icon": "icon.png"}]} for key in ("agent_stats", "agent_specialties")},
        )
        en = _page(
            "Robin",
            _module("Skills", "agent_talent", [
                {"title": "Basic Attack", "materials": [{"ep_id": 32, "amount": 500000}, {"ep_id": 41, "amount": 5}]},
                {"title": "Core Skill", "materials": [{"ep_id": 32, "amount": 405000}, {"ep_id": 42, "amount": 60}]},
            ]),
            _module("Ascension", "ascension", [{"materials": [{"ep_id": 32, "amount": 800000}, {"ep_id": 43, "amount": 4}]}]),
        )
        mats = {str(i): {"name": name, "icon_url": "icon.png"} for i, name in
                [(32, "丁尼"), (41, "基础以太芯片"), (42, "高维数据"), (43, "初阶防护认证章")]}
        with mock.patch.object(sources, "http_get_json", side_effect=[zh, en]) as get:
            detail = sources.fetch_hoyowiki_agent_detail("1229", materials_by_ep_id=mats)
        self.assertEqual(get.call_count, 2)
        self.assertEqual({m["name"]: m["count"] for m in detail["skill_materials"]},
                         {"丁尼": 1905000, "基础以太芯片": 15, "高维数据": 60})
        self.assertEqual({m["name"]: m["count"] for m in detail["ascension_materials"]},
                         {"丁尼": 800000, "初阶防护认证章": 4})
        self.assertTrue(all(m.get("icon_url") for m in detail["ascension_materials"] + detail["skill_materials"]))
        card, md = sources.assemble_zzz_character(self.agent, detail, {}, {}, {}, self.terms)
        self.assertNotIn("hoyowiki_materials_partial", card["meta"])
        self.assertIn("高维数据 × 60", md)
        # 材料已完备，但无加点和配队依据，仍是待补攻略。
        self.assertTrue(card["meta"]["guide_pending"])
        self.assertTrue(ZzzAdapter().needs_profile_update(card))
        with mock.patch.object(sources, "http_get_json", side_effect=[zh, ValueError("unavailable")]):
            incomplete = sources.fetch_hoyowiki_agent_detail("1229", materials_by_ep_id=mats)
        partial, md = sources.assemble_zzz_character(self.agent, incomplete, {}, {}, {}, self.terms)
        self.assertEqual(partial["meta"]["hoyowiki_materials_partial"], ["ascension_60", "skill_upgrade"])
        self.assertNotIn("hoyowiki_materials_pending", partial["meta"])
        self.assertIn("仅含已核实部分", md)
        self.assertTrue(ZzzAdapter().needs_profile_update(partial))
        self.assertTrue(should_preserve_existing_card(card, partial, game_id="zzz"))
        template = create_jinja_env(TEMPLATES_DIR).get_template("card_zzz.html")
        rendered = template.render(**partial)
        self.assertNotIn("晋升突破全部消耗", rendered)
        self.assertNotIn("核心 F + 3 项满级参考", rendered)
        self.assertIn("仅含已核实部分", rendered)
        skills[-1]["materials"].append({"name": "もう一つ", "amount": 9})
        with mock.patch.object(sources, "http_get_json", side_effect=[zh, en]):
            incomplete = sources.fetch_hoyowiki_agent_detail("1229", materials_by_ep_id=mats)
        partial, _ = sources.assemble_zzz_character(self.agent, incomplete, {}, {}, {}, self.terms)
        self.assertEqual(partial["meta"]["hoyowiki_materials_partial"], ["skill_upgrade"])
        self.assertIn("高维数据", {m["name"] for m in partial["materials"]["skill_upgrade"]})
        # 三组中文记录已齐，重复的主动技不应再叠加，也不应多查英文页。
        ascension[-1] = {"ep_id": 43, "amount": 4}
        skills[0]["materials"][-1] = {"ep_id": 41, "amount": 5}
        skills[1]["materials"] = skills[0]["materials"]
        skills[-1]["materials"][1:] = [{"ep_id": 42, "amount": 60}]
        with mock.patch.object(sources, "http_get_json", return_value=zh) as get:
            complete = sources.fetch_hoyowiki_agent_detail("1229", materials_by_ep_id=mats)
        self.assertEqual(get.call_count, 1)
        self.assertEqual({m["name"]: m["count"] for m in complete["skill_materials"]},
                         {"丁尼": 1905000, "基础以太芯片": 15, "高维数据": 60})

    def test_conflicting_costs_and_unrelated_rows_cannot_clear_partial_status(self):
        def parse(skills):
            page = _page("知更鸟", _module("代理人技能", "agent_talent", skills))
            return sources.parse_hoyowiki_agent_detail(page)

        zh = parse([
            {"title": "普通攻击", "materials": [{"name": "丁尼", "amount": 10}, "broken"]},
            {"title": "闪避", "materials": [{"name": "丁尼", "amount": 10}]},
        ])
        self.assertIn("active", zh["incomplete_material_groups"])
        for en_rows in (
            [{"name": "丁尼", "amount": 20}, {"name": "芯片", "amount": 5}],
            [{"name": "芯片", "amount": 5}],
        ):
            merged = deepcopy(zh)
            en = parse([{"title": "普通攻击", "materials": en_rows}])
            sources._merge_bilingual_materials(merged, en)
            self.assertIn("active", merged["incomplete_material_groups"])
            self.assertEqual(merged["skill_material_groups"]["active"]["丁尼"]["count"], 30)

    def test_bwiki_checks_response_identity_before_using_fallback(self):
        with mock.patch.object(sources, "wait_bwiki_slot"):
            for title, expected in (("知更鸟", "阵营名"), ("星见雅", ""), ("", "")):
                fake = {"parse": {"wikitext": {"*": "|阵营=阵营名"}, "title": title}}
                with mock.patch.object(sources, "http_get_json", return_value=fake):
                    self.assertEqual(sources.fetch_bwiki_agent_fallback("知更鸟").get("faction", ""), expected)

    def test_core_skill_enhancement_is_not_another_active_attack(self):
        zh = _page("狛野真斗", _module("代理人技能", "agent_talent", [
            {"title": "普通攻击", "materials": [{"ep_id": 32, "amount": 500000}]},
        ]))
        en = _page("Komano Manato", _module("Agent Skills", "agent_talent", [
            {"title": "Core Skill Enhancement", "icon_url": "core.png", "materials": [
                {"ep_id": 32, "amount": 405000}, {"ep_id": 930, "amount": 9}, {"ep_id": 931, "amount": 60},
            ]},
        ]))
        materials = {str(i): {"name": name} for i, name in [(32, "丁尼"), (930, "秽红晶刺"), (931, "高维数据：蚀梦残铁")]}
        with mock.patch.object(sources, "http_get_json", side_effect=[zh, en]) as get:
            detail = sources.fetch_hoyowiki_agent_detail("1229", materials_by_ep_id=materials)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(detail["skills_info"]["核心技"]["icon_url"], "core.png")
        self.assertEqual({m["name"]: m["count"] for m in detail["skill_materials"]},
                         {"丁尼": 1905000, "秽红晶刺": 9, "高维数据：蚀梦残铁": 60})

    def test_core_cost_recovery_requires_all_six_stages_and_simplified_item_ids(self):
        zh = _page("凯撒·金", _module("代理人技能", "agent_talent", [
            {"title": "普通攻击", "materials": [{"ep_id": 32, "amount": 500000}]},
        ]))
        en = _page("Caesar King")
        stages = [[{"ep_id": ep, "amount": n, "name": "不可采信"} for ep, n in zip((32, 393, 394), entry)]
                  for entry in [(5000,), (12000, 2), (28000, 4), (60000, 9, 2), (100000, 15, 3), (200000, 30, 4)]]
        tw = _page("凱撒·金", _module("代理人技能", "agent_talent", [
            {"title": "核心技", "materials": stages},
        ]), menu_id="8", desc="此處不應拼入簡中資料")
        materials = {str(i): {"name": name} for i, name in [(32, "丁尼"), (393, "高维数据"), (394, "猩红引擎")]}

        def fetch(last):
            with mock.patch.object(sources, "http_get_json", side_effect=[zh, en, last]) as get:
                result = sources.fetch_hoyowiki_agent_detail("1229", materials_by_ep_id=materials)
                self.assertEqual(get.call_args.kwargs["headers"]["x-rpc-language"], "zh-tw")
                return result

        result = fetch(tw)
        self.assertNotIn("此處", str(result))
        self.assertEqual({m["name"]: m["count"] for m in result["skill_materials"]},
                         {"丁尼": 1905000, "高维数据": 60, "猩红引擎": 9})
        unavailable = urllib.error.HTTPError("url", 404, "not found", {}, None)
        self.addCleanup(unavailable.close)
        for bad in (unavailable, _page("他人"), _page("凯撒·金", id="1230")):
            self.assertFalse(fetch(bad)["skill_material_groups"]["core"])
        tw["data"]["page"]["name"] = "其他人"
        self.assertFalse(fetch(tw)["skill_material_groups"]["core"])
        tw["data"]["page"]["name"] = "凱撒·金"
        stages[-1][-1]["ep_id"] = 9999
        self.assertFalse(fetch(tw)["skill_material_groups"]["core"])
        stages.pop()
        self.assertFalse(fetch(tw)["skill_material_groups"]["core"])

    def test_partial_icons_and_bilingual_material_groups(self):
        zh_nodes = [
            {"name": f"乐章{i}", "desc": "效果<br><br>剧情", "icon_url": "" if i == 5 else f"zh-{i}"}
            for i in range(1, 7)
        ]
        en_nodes = [{"name": f"Mindscape {i}", "icon_url": f"en-{i}"} for i in range(1, 7)]
        zh = _page(
            "知更鸟",
            _module("画廊", "gallery_character", [], pic="poster.png"),
            _module("角色设定", "story", [{"title": "详情", "desc": "代理人简介。\n后文"}]),
            _module("意象影画", "summaryList", zh_nodes),
            _module("代理人技能", "agent_talent", [
                {"title": "普通攻击", "icon_url": "zh-basic", "materials": [None]},
                {"title": "特殊技", "materials": [{"name": "丁尼", "amount": 500000}]},
                {"title": "核心技", "children": [
                    {"title": "额外能力：合奏", "desc": "队伍中存在[锋御]或[击破]角色时触发：\n增益"}
                ]},
            ]),
            header_img_url="stand.png",
            filter_values={"agent_attack_type": {"values": ["打击", "穿透"]}},
        )
        en = _page(
            "Robin",
            _module("Mindscape Cinema", "summaryList", en_nodes, img_list=[{"icon_url": "banner.png"}]),
            _module("Agent Skills", "agent_talent", [
                {"title": "Basic Attack", "icon_url": "en-basic", "materials": [{"name": "丁尼", "amount": 1}]},
                {"title": "Core Skill", "icon_url": "en-core", "materials": [
                    None, ['$[{"ep_id":32,"amount":405000,"name":"Denny"}]$'],
                    [{"ep_id": 1239, "amount": 60, "name": "Datos de alta dimensionalidad"}],
                ]},
            ]),
            desc="English biography",
            filter_values={"agent_specialties": {"value_types": [{"icon": "\tdefense.png"}]}},
        )
        with mock.patch.object(sources, "http_get_json", side_effect=[zh, en]):
            detail = sources.fetch_hoyowiki_agent_detail(
                "1229", terms=self.terms, materials_by_ep_id={"32": {"name": "丁尼"}, "1239": {"name": "高维数据"}},
            )
        self.assertEqual(detail["portrait_stand_url"], "stand.png")
        self.assertEqual(detail["mindscape_banner_url"], "banner.png")
        self.assertEqual(detail["specialty_icon_url"], "defense.png")
        self.assertEqual(detail["quote"], "代理人简介。")
        self.assertEqual(detail["team_condition"], "队伍中存在[锋御]或[击破]角色时触发额外能力。")
        self.assertEqual(detail["mindscapes"][0]["icon_url"], "zh-1")
        self.assertEqual(detail["mindscapes"][4]["icon_url"], "en-5")
        self.assertEqual(detail["mindscapes"][4]["title"], "乐章5")
        self.assertEqual(detail["mindscapes"][4]["summary"], "效果")
        self.assertEqual(detail["skills_info"]["核心技"]["icon_url"], "en-core")
        self.assertEqual(detail["skills_info"]["普通攻击"]["icon_url"], "zh-basic")
        self.assertEqual({m["name"]: m["count"] for m in detail["skill_materials"]}, {"高维数据": 60, "丁尼": 1905000})
        self.assertNotIn("English biography", str(detail))

    def test_no_false_pending_or_cross_character_merge(self):
        zh = _page("知更鸟", _module("晋升", "ascension", []))
        en = _page("Robin", _module("Skills", "agent_talent", [
            {"title": "Core Skill", "materials": [{"ep_id": 1, "amount": 9, "name": "Unmapped Material"}]},
        ]))
        for other in (en, _page("Wrong", id="1230", header_img_url="wrong.png"),
                      _page("Wrong", menu_id="9", header_img_url="wrong.png")):
            with mock.patch.object(sources, "http_get_json", side_effect=[zh, other]):
                detail = sources.fetch_hoyowiki_agent_detail("1229")
            self.assertFalse(detail.get("materials_pending_upstream"))
            self.assertFalse(detail["portrait_url"])
            self.assertEqual(detail["skill_materials"], [])
        with self.assertRaises(ValueError):
            sources.assemble_zzz_character(self.agent, {"name": "卡芙卡"}, {}, None, {}, self.terms)
        with self.assertRaises(ValueError):
            sources.assemble_zzz_character(self.agent, {}, {"character": {"slug": "kafka"}}, None, {}, self.terms)

    def test_recommendations_preserve_priority_and_simulation_basis(self):
        stats = "HP% (until 26000 Initial HP) > Flat HP (Until 26000 Initial HP) > Crit Rate = Crit DMG"
        calcs = {"calcs_type": "Full Team", **{f"dps_e{i}": n for i, n in enumerate([100, 120, 132, 132, 133, 134, 136])}}
        prydwen = {
            "character": {"slug": "robin", "data": {"calcs_data": calcs}},
            "tierRatings": [{"category": "Support"}],
            "statBuilds": [{"Substats": stats}],
            "endgameItems": [{"label": "HP", "value": "26000+"}, {"label": "CRIT Damage", "value": "50%+"}],
            "engineBuilds": [{"Engine": "样本音擎", "Dupes": n} for n in [5, 1]],
            "global_engines": [{"name": "样本音擎", "stats": {"stat": "HP", "max_special": 30}}],
        }
        card, md = sources.assemble_zzz_character(
            self.agent, {"attack_types": ["打击", "穿透"]}, prydwen, {}, {}, self.terms,
        )
        self.assertEqual(card["character"]["role_tags"], ["支援辅助", "打击", "穿透"])
        self.assertEqual(card["drive_discs"]["sub_stat_separators"], [">", ">", "="])
        self.assertIn("小生命值 (初始生命值达26000) > 暴击率 = 暴击伤害", md)
        self.assertEqual([s["label"] for s in card["graduation_stats"]["items"]], ["生命值", "暴击伤害"])
        self.assertEqual(card["w_engines"]["items"][0]["phase"], "P1")
        self.assertEqual(card["w_engines"]["items"][0]["main_stat"], "生命值% 30%")
        self.assertIn("全队", card["character"]["mindscape_summary"])
        self.assertEqual(card["character"]["mindscapes"][1]["gain_text"], "+10.0%")
        for bad_value in [0, "nan", None, "$undefined"]:
            calcs["dps_e2"] = bad_value
            degraded, _ = sources.assemble_zzz_character(self.agent, {}, prydwen, {}, {}, self.terms)
            self.assertFalse(any(x["gain_text"] or x["recommended"] for x in degraded["character"]["mindscapes"]))

    def test_profile_refresh_distinguishes_data_from_style(self):
        adapter = ZzzAdapter()
        nodes = [{"title": f"乐章{i}", "icon_local": "icon.png"} for i in range(6)]
        data = {"meta": {"schema_version": 2, "template_hash": "old"},
                "character": {"name": "知更鸟", "mindscapes": nodes, "portrait_stand_local": "stand.png"},
                "w_engines": {"items": [{"name": "样本音擎"}]}, "teams": {"items": [{"name": "样本配队"}]},
                "drive_discs": {"main_stats": [{"stat": "生命值%"}]},
                "materials": {"ascension_60": [{"name": "丁尼", "icon_local": "mat.png"}]}}
        self.assertFalse(adapter.needs_profile_update(data))
        for section in [
            {"drive_discs": {"sub_stats": ["生命值% (达26000 Initial 生命值)"]}},
            {"graduation_stats": {"items": [{"label": "CRIT Damage"}]}},
        ]:
            self.assertTrue(adapter.needs_profile_update({**data, **section}))
        nodes[4]["title"] = "意象影画 5"
        self.assertTrue(adapter.needs_profile_update(data))
        nodes[4].update(title="第五乐章", icon_local="")
        self.assertTrue(adapter.needs_profile_update(data))
        data["meta"]["schema_version"] = sources.SCHEMA_VERSION
        self.assertFalse(adapter.needs_profile_update(data))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "知更鸟.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertTrue(is_zzz_char_missing_data(path, "old"))
            nodes[4]["icon_local"] = "icon.png"
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertFalse(is_zzz_char_missing_data(path, "old"))

    def test_offline_translation_keeps_legacy_source_available_for_repair(self):
        adapter = ZzzAdapter()
        data = {
            "meta": {"schema_version": 2},
            "character": {"name": "知更鸟"},
            "graduation_stats": {"items": [{"label": "CRIT Damage", "value": "50%+"}]},
            "drive_discs": {"sub_stats": ["Flat 生命值 (达26000 Initial 生命值)", "暴击率"]},
        }
        context = adapter.prepare_render_context(data)
        self.assertEqual(context["graduation_stats"]["items"][0]["label"], "暴击伤害")
        self.assertEqual(context["drive_discs"]["sub_stats"], ["小生命值 (初始生命值达26000)", "暴击率"])
        self.assertEqual(data["graduation_stats"]["items"][0]["label"], "CRIT Damage")
        self.assertTrue(adapter.needs_profile_update(data))
        self.assertFalse(adapter.needs_profile_update(context))

    def test_nested_benchmark_explanations_are_not_values_and_alternatives_stay_distinct(self):
        body = (
            '<ul><li><p>CRIT RATE: <b>max. 50%</b> (in stat screen)</p>'
            '<ul><li><p>Notes: always prioritize 3000 ATK.</p></li></ul></li>'
            '<li><p>CRIT DMG: <b>160% - 200%+</b></p><p>Extra English paragraph.</p></li>'
            '<li>Option 1 (Anomaly teams):<ul><li>Anomaly Proficiency: 250 - 300+</li></ul></li>'
            '<li>Option 2 (Crit teams):<ul><li>CRIT RATE: 50 - 60%+</li></ul></li></ul>'
        )
        stats = sources._endgame_stats(body)
        card, _ = sources.assemble_zzz_character(self.agent, {}, {"endgameItems": stats}, {}, {}, self.terms)
        rows = card["graduation_stats"]["items"]
        self.assertEqual([x["value"] for x in rows], ["最高 50%", "160% - 200%+", "250 - 300+", "50 - 60%+"])
        self.assertEqual([x["sub"] for x in rows[-2:]], ["异常队", "暴击队"])
        self.assertEqual(rows[2]["label"], "异常精通")
        self.assertFalse(any("english_leak" in i for i in card["meta"]["quality_issues"]))
        rows[1]["value"] = "English explanation"
        self.assertIn("english_leak:graduation_value", ZzzAdapter().evaluate_quality(card))

    def test_preview_ignores_rsc_placeholders_and_does_not_invent_recommendations(self):
        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("zzz")
            gp.ensure_dirs()
            invalid = [None, "$undefined", "$NaN", "http://[", "/image.png", "file:///image.png",
                       "https://img.test:none/avatar.png", "https://bad host/image", 5]
            local = AssetLocalizer(gp, download_fn=mock.Mock())
            for value in invalid:
                target = {}
                local.bind(target, "icon", value, "assets/bad.png")
                self.assertEqual(target["icon"], "")
            local.flush()
            local.download_fn.assert_not_called()
            self.assertEqual(first_asset_url(*invalid, "https://example.test/ok.png"), "https://example.test/ok.png")
            agent = {**self.agent, "icon_url": "https://example.test/portrait.png"}
            data = {"character": {"fullImage": "$undefined", "upcoming": True}}

            def download(url, dest, **_):
                self.assertEqual(url, agent["icon_url"])
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"avatar")
                return True

            with mock.patch.object(sources, "_download_image_png", side_effect=download):
                card, kb = sources.assemble_zzz_character(agent, {}, data, {}, {}, self.terms, game_paths=gp)
            ch = card["character"]
            self.assertTrue(ch["avatar_local"])
            self.assertEqual(ch["portrait_stand_local"], ch["avatar_local"])
            self.assertFalse(ch["show_bg_splash"])
            self.assertTrue(ZzzAdapter().needs_profile_update(card))
            self.assertFalse(ZzzAdapter().check_guide_readiness(card).ready)
            self.assertTrue(card["meta"]["guide_pending"])
            self.assertNotIn("优先级", kb)
            self.assertNotIn("意象影画 1", kb)
            html = create_jinja_env(TEMPLATES_DIR).get_template("card_zzz.html").render(**card)
            self.assertIn("攻略待补充", html)
            self.assertIn("AGENT PROFILE", html)
            for text in ("攻略收集中", "技能加点推荐", "关键影画简评", "暂无", "$undefined"):
                self.assertNotIn(text, html)

            stand = "assets/chars/知更鸟/stand.png"
            (gp.data_dir / stand).write_bytes(b"existing stand")
            agent["content_id"] = "120"
            previous = {"character": {"name": "知更鸟", "portrait_stand_local": stand}, "meta": {"entry_id": "120"}}
            for identity, expected in (("120", stand), ("121", ch["avatar_local"])):
                previous["meta"]["entry_id"] = identity
                with mock.patch.object(sources, "_download_image_png", side_effect=download):
                    upgraded, _ = sources.assemble_zzz_character(
                        agent, {}, data, {}, {}, self.terms, game_paths=gp, previous_card=previous,
                    )
                self.assertEqual(upgraded["character"]["portrait_stand_local"], expected)
                self.assertEqual((gp.data_dir / stand).read_bytes(), b"existing stand")

    def test_pending_agent_uses_only_tracked_badges_with_the_same_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("zzz")
            gp.ensure_dirs()
            urls = {"element_icon_url": "https://example.test/element.png",
                    "specialty_icon_url": "https://example.test/spec.png"}
            manifest = {}

            def download(url, dest, **_):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"badge")
                return True

            def build(agent, detail):
                return sources.assemble_zzz_character(
                    agent, detail, {}, {}, {}, self.terms, game_paths=gp, url_manifest=manifest,
                )[0]["character"]

            with mock.patch.object(sources, "_download_image_png", side_effect=download) as fetch:
                known = build(self.agent, urls)
                reused = build({**self.agent, "name": "新代理人", "element": "冰"}, {})
                self.assertTrue(known["specialty_icon_local"])
                self.assertEqual(reused["specialty_icon_local"], known["specialty_icon_local"])
                self.assertFalse(reused["element_icon_local"])
                manifest.clear()
                self.assertFalse(build(self.agent, {})["specialty_icon_local"])
                self.assertEqual(fetch.call_count, 2)

    def test_old_guide_without_pending_flag_checks_entire_groups(self):
        complete = {
            "meta": {"schema_version": 2, "entry_id": "120"}, "character": {
                "name": "知更鸟", "mindscapes": [{"title": f"乐章{i}"} for i in range(6)]},
            "materials": {"ascension_60": [{}], "skill_upgrade": [{}]}, "skills": {"priority": [{}]},
            "drive_discs": {"four_pc": [{}]}, "w_engines": {"items": [{}]}, "teams": {"items": [{}]},
        }
        adapter = ZzzAdapter()
        self.assertFalse(adapter.needs_profile_update(complete))
        old = deepcopy(complete)
        old["character"]["mindscape_summary"] = "推荐关键影画：6画（A级推荐逐步补高影画）。"
        self.assertTrue(adapter.needs_profile_update(old))
        for key in ("skills", "w_engines", "teams", "drive_discs", "materials"):
            self.assertTrue(adapter.needs_profile_update({**complete, key: {}}))
        complete["materials"].pop("skill_upgrade")
        self.assertTrue(adapter.needs_profile_update(complete))

    def test_domestic_details_require_id_and_name_and_only_fill_verified_nodes(self):
        agent = {**self.agent, "content_id": "222"}
        table = {"header": ["影画名称", "效果展示"],
                 "row": [[f"LEVEL{i}<br>乐章{i}", f"生效{i}秒"] for i in reversed(range(1, 7))]}
        page = {"id": 222, "name": self.agent["name"], "modules": [{"name": "角色印象", "components": [
            {"component_id": "collapse_panel", "data": json.dumps({"rich_text": "「这是一句引语。」"})},
            {"component_id": "double_col_table", "data": json.dumps({"tables": [table]})},
        ]}]}
        with mock.patch.object(sources, "http_get_json", return_value={"retcode": 0, "data": {"page": page}}) as get:
            extra = sources.fetch_obc_profile(agent)
            self.assertEqual(get.call_args.kwargs["headers"]["x-rpc-wiki_app"], "zzz")
        self.assertEqual(extra["quote"], "「这是一句引语。」")
        base = {"mindscapes": [{"node_num": 1, "icon_url": "1.png", "title": "意象影画 1"},
                              {"node_num": 2, "title": "原文", "summary": "原效果"}]}
        result = sources.merge_obc_profile(base, extra)
        self.assertEqual(result["mindscapes"][0]["icon_url"], "1.png")
        self.assertEqual(result["mindscapes"][0]["title"], "乐章1")
        self.assertEqual(result["mindscapes"][1]["title"], "原文")
        self.assertEqual(result["mindscapes"][5]["summary"], "生效6秒")
        for diff in ({"id": 223}, {"name": "其他游戏条目"}, {"beta": True}):
            self.assertEqual(sources._obc_profile({**page, **diff}, agent), {})
        table["row"][0] = table["row"][1]
        page["modules"][0]["components"][1]["data"] = json.dumps({"tables": [table]})
        self.assertNotIn("mindscapes", sources._obc_profile(page, agent))

    def test_legacy_partial_marker_accepts_only_verifiably_identical_materials(self):
        old = {"meta": {"schema_version": 2, "game_id": "zzz"}, "character": {"name": "卡芙卡"},
               "materials": {"skill_upgrade": [{"name": "丁尼", "count": 100, "icon_local": "m.png"},
                                                {"name": "芯片", "count": 5, "icon_local": "s.png"}]}}
        new = deepcopy(old)
        new["meta"].update(schema_version=3, hoyowiki_materials_partial=["skill_upgrade"])
        new["materials"]["skill_upgrade"].reverse()
        self.assertEqual(card_regressions(old, new, game_id="zzz"), [])
        self.assertTrue(ZzzAdapter().needs_profile_update(new))
        for diff in ({"count": 0}, {"count": 4}, {"name": "其他芯片"}, {"icon_local": ""}):
            bad = deepcopy(new)
            bad["materials"]["skill_upgrade"][0].update(diff)
            self.assertIn("coverage_lost:materials_complete:skill_upgrade", card_regressions(old, bad))
        bad = deepcopy(new)
        bad["materials"]["skill_upgrade"].pop()
        self.assertTrue(should_preserve_existing_card(old, bad, game_id="zzz"))
        old["meta"]["schema_version"] = 3
        self.assertTrue(should_preserve_existing_card(old, new, game_id="zzz"))

    def test_transient_image_failure_retries_once(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sources, "build_opener") as build, \
                mock.patch.object(sources.time, "sleep"):
            opener = build.return_value
            for code, attempts in [(503, 2), (404, 1)]:
                opener.open.reset_mock()
                with urllib.error.HTTPError("https://example.com", code, "", {}, None) as error:
                    opener.open.side_effect = error
                    self.assertFalse(sources._download_image_png("https://example.com/m5", Path(tmp) / "m5.png"))
                self.assertEqual(opener.open.call_count, attempts)
