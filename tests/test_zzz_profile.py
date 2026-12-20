"""绝区零资料补全与旧卡迁移。所有响应均由本地小样本构造。"""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from core.dict_cache import should_preserve_existing_card
from core.games.zzz import sources
from core.games.zzz.adapter import ZzzAdapter, is_zzz_char_missing_data
from core.paths import TEMPLATES_DIR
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
        self.assertFalse(ZzzAdapter().needs_profile_update(card))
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
            path = Path(tmp) / "card.json"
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

    def test_transient_image_failure_retries_once(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sources, "build_opener") as build, \
                mock.patch.object(sources.time, "sleep"):
            opener = build.return_value
            for code, attempts in [(503, 2), (404, 1)]:
                opener.open.reset_mock()
                opener.open.side_effect = urllib.error.HTTPError("https://example.com", code, "", {}, None)
                self.assertFalse(sources._download_image_png("https://example.com/m5", Path(tmp) / "m5.png"))
                self.assertEqual(opener.open.call_count, attempts)
