"""Phase 2 《绝区零》(`zzz`) 适配器与零 Token 管线离线单元测试（不依赖 AstrBot、不撞网）。"""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
import urllib.error
from copy import deepcopy
from pathlib import Path
from unittest import mock

from cli import build_parser
from core import (
    MultiGameAliasResolver,
    apply_char_overrides,
    create_jinja_env,
    discover_adapters,
    get_adapter,
    get_template_hash,
    resolve_game_id,
)
from core.games.zzz import sources
from core.games.zzz.adapter import _refresh_override_status, is_zzz_char_missing_data
from core.games.zzz.sources import (
    _format_engine_substat,
    _resolve_prydwen_slug,
    assemble_zzz_character,
    build_en_zh_dictionaries,
    fetch_hoyowiki_agent_detail,
    fetch_hoyowiki_dictionaries,
    fetch_prydwen_character,
    load_i18n_terms,
    parse_hoyowiki_agent_detail,
    parse_obc_catalog,
    parse_prydwen_catalog_slugs,
    parse_prydwen_rsc,
    translate_stat_expr,
)
from core.dict_cache import card_regressions, compute_url_hash, load_cached_dict, should_preserve_existing_card
from core.quality import evaluate_card_quality
from core.paths import TEMPLATES_DIR, RuntimePaths


def _localize_one(url, rel_path, gp, *, url_manifest=None, failed_urls=None):
    target = {}
    localizer = sources._asset_localizer(gp, url_manifest=url_manifest, failed_urls=failed_urls)
    localizer.bind(target, "local", url, rel_path)
    localizer.flush(save_manifest=url_manifest is None)
    return target["local"]


def _obc_fixture() -> dict:
    return {
        "data": {
            "list": [
                {
                    "children": [
                        {
                            "id": 43,
                            "name": "代理人",
                            "list": [
                                {
                                    "content_id": "996",
                                    "title": "星见 雅",
                                    "article_time": "2024-12-18",
                                    "icon": "https://example.com/miyabi.png",
                                    "summary": "星见雅,1.4,对空六课",
                                    "ext": json.dumps(
                                        {
                                            "c_43": {
                                                "filter": {
                                                    "text": json.dumps(
                                                        ["稀有度/S", "属性/烈霜", "特性/异常", "阵营/对空六课"],
                                                        ensure_ascii=False,
                                                    )
                                                }
                                            }
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                                {
                                    "content_id": "101",
                                    "title": "月城 柳",
                                    "article_time": "2024-11-06",
                                    "icon": "https://example.com/yanagi.png",
                                    "summary": "月城柳,1.3",
                                    "ext": json.dumps(
                                        {
                                            "c_43": {
                                                "filter": {
                                                    "text": json.dumps(
                                                        ["稀有度/S", "属性/电", "特性/异常", "阵营/对空六课"],
                                                        ensure_ascii=False,
                                                    )
                                                }
                                            }
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                                {
                                    "content_id": "102",
                                    "title": "苍角",
                                    "article_time": "2024-07-04",
                                    "icon": "https://example.com/soukaku.png",
                                    "summary": "苍角,1.0",
                                    "ext": json.dumps(
                                        {
                                            "c_43": {
                                                "filter": {
                                                    "text": json.dumps(
                                                        ["稀有度/A", "属性/冰", "特性/支援", "阵营/对空六课"],
                                                        ensure_ascii=False,
                                                    )
                                                }
                                            }
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                            ],
                        },
                        {
                            "id": 44,
                            "name": "邦布",
                            "list": [
                                {
                                    "content_id": "4401",
                                    "title": "格列佛探员",
                                    "icon": "https://example.com/gulliver.png",
                                    "ext": json.dumps({"c_44": {"filter": {"text": '["稀有度/S"]'}}}),
                                }
                            ],
                        },
                        {
                            "id": 45,
                            "name": "音擎",
                            "list": [
                                {
                                    "content_id": "4501",
                                    "title": "霰落星殿",
                                    "icon": "https://example.com/hailstorm.png",
                                    "ext": json.dumps({"c_45": {"filter": {"text": '["稀有度/S","特性/异常"]'}}}),
                                },
                                {
                                    "content_id": "4502",
                                    "title": "双生泣星",
                                    "icon": "https://example.com/weeping.png",
                                    "ext": json.dumps({"c_45": {"filter": {"text": '["稀有度/A","特性/异常"]'}}}),
                                },
                            ],
                        },
                        {
                            "id": 46,
                            "name": "驱动盘",
                            "list": [
                                {
                                    "content_id": "4601",
                                    "title": "折枝剑歌",
                                    "icon": "https://example.com/branch.png",
                                    "ext": json.dumps(
                                        {
                                            "c_46": {
                                                "table": {
                                                    "list": [
                                                        {"key": "2", "value": "暴击伤害+16%。"},
                                                        {"key": "4", "value": "异常掌控大于等于115点时，暴击伤害提升30%。"},
                                                    ]
                                                }
                                            }
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                                {
                                    "content_id": "4602",
                                    "title": "啄木鸟电音",
                                    "icon": "https://example.com/woodpecker.png",
                                    "ext": json.dumps(
                                        {
                                            "c_46": {
                                                "table": {
                                                    "list": [
                                                        {"key": "2", "value": "暴击率+8%。"},
                                                        {"key": "4", "value": "触发暴击时攻击力提升。"},
                                                    ]
                                                }
                                            }
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                            ],
                        },
                        {
                            "id": 47,
                            "name": "材料",
                            "list": [
                                {
                                    "content_id": "4701",
                                    "title": "丁尼",
                                    "icon": "https://example.com/denny.png",
                                    "ext": json.dumps({"c_47": {"filter": {"text": '["稀有度/B"]'}}}),
                                },
                                {
                                    "content_id": "4702",
                                    "title": "高维数据：闪耀雷光",
                                    "icon": "https://example.com/hd.png",
                                    "ext": json.dumps({"c_47": {"filter": {"text": '["稀有度/S"]'}}}),
                                },
                            ],
                        },
                    ]
                }
            ]
        }
    }


def _hoyo_lists_fixture() -> dict:
    return {
        "agents": {
            "en": [
                {"entry_page_id": "537", "name": "Hoshimi Miyabi", "icon_url": ""},
                {"entry_page_id": "501", "name": "Tsukishiro Yanagi", "icon_url": ""},
                {"entry_page_id": "502", "name": "Soukaku", "icon_url": ""},
            ],
            "zh": [
                {"entry_page_id": "537", "name": "星见 雅", "icon_url": ""},
                {"entry_page_id": "501", "name": "月城柳", "icon_url": ""},
                {"entry_page_id": "502", "name": "苍角", "icon_url": ""},
            ],
        },
        "w_engines": {
            "en": [
                {"entry_page_id": "601", "name": "Hailstorm Shrine", "icon_url": ""},
                {"entry_page_id": "602", "name": "Weeping Gemini", "icon_url": ""},
            ],
            "zh": [
                {"entry_page_id": "601", "name": "霰落星殿", "icon_url": ""},
                {"entry_page_id": "602", "name": "双生泣星", "icon_url": ""},
            ],
        },
        "drive_discs": {
            "en": [
                {"entry_page_id": "701", "name": "Branch & Blade Song", "icon_url": ""},
                {"entry_page_id": "702", "name": "Woodpecker Electro", "icon_url": ""},
            ],
            "zh": [
                {"entry_page_id": "701", "name": "折枝剑歌", "icon_url": ""},
                {"entry_page_id": "702", "name": "啄木鸟电音", "icon_url": ""},
            ],
        },
        "bangboos": {
            "en": [{"entry_page_id": "801", "name": "Agent Gulliver", "icon_url": ""}],
            "zh": [{"entry_page_id": "801", "name": "格列佛探员", "icon_url": ""}],
        },
        "materials": {
            "en": [
                {"entry_page_id": "32", "name": "Denny", "icon_url": ""},
                {"entry_page_id": "545", "name": "Higher Dimensional Data: Crimson Awe", "icon_url": ""},
            ],
            "zh": [
                {"entry_page_id": "32", "name": "丁尼", "icon_url": ""},
                {"entry_page_id": "545", "name": "高维数据：闪耀雷光", "icon_url": ""},
            ],
        },
    }


def _hoyo_detail_fixture() -> dict:
    return {
        "data": {
            "page": {
                "name": "星见 雅",
                "desc": "<p>「刀刃如常，心亦如是。」</p><p>——星见雅</p>",
                "header_img_url": "https://example.com/header.png",
                "icon_url": "https://example.com/icon.png",
                "filter_values": {
                    "agent_stats": {"values": ["烈霜属性"], "value_types": [{"icon": "https://example.com/frost.png"}]},
                    "agent_specialties": {"values": ["异常"], "value_types": [{"icon": "https://example.com/anom.png"}]},
                    "agent_faction": {"values": ["对空六课"], "value_types": [{"icon": ""}]},
                },
                "modules": [
                    {
                        "name": "画廊",
                        "components": [
                            {
                                "component_id": "gallery_character",
                                "data": json.dumps(
                                    {
                                        "pic": "https://example.com/splash.png",
                                        "list": [{"key": "立绘", "img": "https://example.com/stand.png"}],
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    },
                    {
                        "name": "意象影画",
                        "components": [
                            {
                                "component_id": "summaryList",
                                "data": json.dumps(
                                    {
                                        "list": [
                                            {"name": f"影画节点{i}", "desc": f"第{i}画效果说明", "icon_url": ""}
                                            for i in range(1, 7)
                                        ]
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    },
                    {
                        "name": "职级晋升",
                        "components": [
                            {
                                "component_id": "ascension",
                                "data": json.dumps(
                                    {
                                        "list": [
                                            {
                                                "key": "50",
                                                "combatList": [],
                                                "materials": [
                                                    json.dumps([{"ep_id": 32, "amount": 400000, "nickname": "丁尼"}]),
                                                ],
                                            },
                                            {
                                                "key": "60",
                                                "combatList": [
                                                    {"key": "生命值", "values": ["-", "7673"]},
                                                    {"key": "攻击力", "values": ["-", "805"]},
                                                    {"key": "防御力", "values": ["-", "606"]},
                                                ],
                                                "materials": [],
                                            },
                                        ]
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    },
                    {
                        "name": "代理人技能",
                        "components": [
                            {
                                "component_id": "agent_talent",
                                "data": json.dumps(
                                    {
                                        "list": [
                                            {
                                                "title": "核心技",
                                                "icon_url": "",
                                                # 刻意模拟 HoYoWiki zh-cn 中的日文残留，验证通过 ep_id 清洗回中文
                                                "materials": [
                                                    ['$[{"ep_id":32,"amount":5000,"name":"ディニー"}]$'],
                                                    ['$[{"ep_id":545,"amount":2,"name":"高次元データ：閃く雷光"}]$'],
                                                ],
                                            },
                                            {"title": "普通攻击", "icon_url": "", "materials": []},
                                        ]
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    },
                ],
            }
        }
    }


def _prydwen_html_fixture() -> str:
    global_obj = {
        "characters": [
            {"slug": "miyabi", "name": "Miyabi", "smallImage": ""},
            {"slug": "yanagi", "name": "Yanagi", "smallImage": ""},
            {"slug": "soukaku", "name": "Soukaku", "smallImage": ""},
        ],
        "engines": [
            {
                "engineId": "62",
                "name": "Hailstorm Shrine",
                "rarity": "S",
                "stats": {"stat": "Crit Rate", "base_atk": 743, "max_atk": 743, "base_special": 24, "max_special": 24},
            },
            {
                "engineId": "15",
                "name": "Weeping Gemini",
                "rarity": "A",
                "stats": {"stat": "ATK%", "base_atk": 594, "max_atk": 594, "base_special": 25, "max_special": 25},
            },
        ],
        "driveSets": [
            {"name": "Branch & Blade Song", "piece_2": "CRIT DMG +16%", "piece_4": "CRIT DMG +30%"},
        ],
    }
    char_bundle = {
        "character": {
            "slug": "miyabi",
            "name": "Miyabi",
            "rarity": "S",
            "element": "Ice",
            "style": "Anomaly",
            "endgameStats": "$8b",
        },
        "tierRatings": [{"category": "AnoDPS", "rating": 10}],
        "statBuilds": [
            {
                "Disk_4": "CRIT Rate% >= ATK%",
                "Disk_5": "Ice DMG% = ATK%",
                "Disk_6": "ATK%",
                "Substats": "CRIT RATE (Until 80%) >= CRIT DMG = ATK% > Anomaly Proficiency = PEN",
            }
        ],
        "diskBuilds": [
            {
                "Set": "Branch & Blade Song",
                "Percentage": "100.00%",
                "Set_small_1": "Woodpecker Electro",
                "Set_small_2": "",
                "Set_small_3": "",
            }
        ],
        "engineBuilds": [
            {"Engine": "Hailstorm Shrine", "Dupes": 1, "Percentage_top": "100.00%", "Percentage_bottom": ""},
            {"Engine": "Weeping Gemini", "Dupes": 5, "Percentage_top": "81.20%", "Percentage_bottom": ""},
        ],
        "bangboos": [{"slug": "agent-gulliver", "name": "Agent Gulliver", "rarity": "S", "thumbnailUrl": ""}],
        "synergies": [],
        "teams": [],
        "skillOrder": {"Order": "Basic Attack, Chain Attack, Special Attack, Assist, Dodge"},
        "analytics": {
            "builds": {"app_0": 45.0, "app_1": 12.0, "app_2": 26.0, "app_4": 2.0, "app_6": 10.0},
            "shiyuTeamsAll": [
                {
                    "char_one": "miyabi",
                    "char_two": "yanagi",
                    "char_three": "soukaku",
                    "bangboo": "agent-gulliver",
                    "app_rate": 18.5,
                }
            ],
            "deadlyTeamsAll": [],
        },
    }
    rsc_payload = (
        "8b:<ul><li><p>ATK:<b> 2500 - 3600+ </b></p></li>"
        "<li><p>CRIT RATE: <b>75-95%</b></p></li>"
        "<li><p>CRIT DMG: <b>150-190%</b></p></li>"
        "<li><p>Anomaly Proficiency: <b>240+</b></p></li></ul>\n"
        f"1e:{json.dumps(global_obj, ensure_ascii=False)}\n"
        f"86:{json.dumps(char_bundle, ensure_ascii=False)}\n"
    )
    return (
        '<html><body><a href="/zenless/characters/miyabi">Miyabi</a>'
        f"<script>self.__next_f.push([1,{json.dumps(rsc_payload)}])</script>"
        "</body></html>"
    )


class TestZzzSourceReliability(unittest.TestCase):
    def setUp(self):
        self.game = get_adapter("zzz")
        self.terms = load_i18n_terms()
        obc = parse_obc_catalog(_obc_fixture())
        self.agent = obc["agents"][0]
        self.dicts = build_en_zh_dictionaries(_hoyo_lists_fixture(), obc, self.terms)
        self.detail = parse_hoyowiki_agent_detail(
            _hoyo_detail_fixture(), materials_by_ep_id=self.dicts["materials_by_ep_id"],
            obc_mats_by_norm=self.dicts["obc_mats_by_norm"],
        )
        self.prydwen = parse_prydwen_rsc(_prydwen_html_fixture())
        self.template = create_jinja_env(TEMPLATES_DIR).get_template("card_zzz.html")

    def assemble(self, **kwargs):
        return assemble_zzz_character(self.agent, self.detail, self.prydwen, {}, self.dicts, self.terms, **kwargs)

    def test_missing_skill_order_never_invokes_a_default_ranking(self):
        old, _ = self.assemble()
        self.assertTrue(self.game.check_guide_readiness(old).ready)
        self.assertFalse(self.game.block_incomplete_push(old))
        self.assertFalse(any(s["level_target"] for s in old["skills"]["priority"]))
        self.assertTrue(old["skills"]["priority_text"].startswith("普通攻击 > 连携技"))
        self.prydwen.pop("skillOrder")
        for data in (self.prydwen, {}, {**self.prydwen, "character": {"upcoming": True}}):
            self.prydwen = data
            card, kb = self.assemble()
            self.assertTrue(card["meta"]["guide_pending"])
            self.assertTrue(self.game.block_incomplete_push(card))
            self.assertFalse(self.game.check_guide_readiness(card).ready)
            self.assertTrue(self.game.needs_profile_update(card))
            self.assertNotIn("技能加点", kb)
            self.assertNotIn("技能加点推荐", self.template.render(**card))
            self.assertFalse(any(s["rank"] or s["level_target"] for s in card["skills"]["priority"]))
            self.assertIn("coverage_lost:skills:priority_text", card_regressions(old, card))

    def test_only_legacy_default_priority_can_be_removed(self):
        old, _ = self.assemble()
        old["meta"].pop("zzz_guide_version")
        self.prydwen.pop("skillOrder")
        current, _ = self.assemble()
        self.assertIn("coverage_lost:skills:priority_text", card_regressions(old, current))
        old["skills"]["priority_text"] = "核心技 > 普通攻击 > 特殊技 > 连携技"
        self.assertFalse(card_regressions(old, current))
        old["meta"]["overrides_applied"] = True
        self.assertIn("coverage_lost:skills:priority_text", card_regressions(old, current))

    def test_legacy_view_hides_unsourced_numbers_and_does_not_mutate_json(self):
        card, _ = self.assemble()
        card["meta"].pop("zzz_guide_version")
        card["skills"]["priority"][0]["level_target"] = "核心 F"
        card["meta"]["template_hash"] = get_template_hash(self.game.get_template_path())
        context = self.game.prepare_render_context(card)
        self.assertTrue(self.game.needs_profile_update(card))
        self.assertFalse(context["skills"]["priority_text"])
        self.assertTrue(card["skills"]["priority_text"])
        self.assertTrue(card["w_engines"]["items"][0]["rarity"])
        self.assertEqual(context["w_engines"]["items"][0]["rarity"], 0)
        self.assertNotIn("技能加点推荐", self.template.render(**context))
        with tempfile.TemporaryDirectory() as tmp:
            wrong = Path(tmp) / "其他人.json"
            wrong.write_text(json.dumps(card), encoding="utf-8")
            self.assertTrue(is_zzz_char_missing_data(wrong, card["meta"]["template_hash"]))

    def test_current_guide_style_and_real_gaps_are_independent(self):
        # 从具有核心技和主动技两组材料的源构建，保留真实的六个影画标题。
        self.detail["skill_material_groups"]["active"] = {"基础芯片": {"name": "基础芯片", "count": 3}}
        self.detail["skill_materials"].append({"name": "基础芯片", "count": 3})
        card, _ = self.assemble()
        self.assertFalse(self.game.needs_recommendation_review(card))
        self.assertFalse(self.game.needs_profile_update(card))
        card["meta"]["template_hash"] = get_template_hash(self.game.get_template_path())
        card["skills"]["priority_text"] = ""
        self.assertTrue(self.game.needs_profile_update(card))
        self.assertTrue(self.game.block_incomplete_push(card))

    def test_missing_local_material_icon_rechecks_after_cooldown_even_on_current_template(self):
        self.detail["skill_material_groups"]["active"] = {"基础芯片": {"name": "基础芯片", "count": 3}}
        self.detail["skill_materials"].append({"name": "基础芯片", "count": 3})
        card, _ = self.assemble(template_hash=get_template_hash(self.game.get_template_path()))
        for key in ("ascension_60", "skill_upgrade"):
            for mat in card["materials"][key]:
                mat["icon_local"] = "mat.png"
        self.assertFalse(self.game.needs_profile_update(card))
        card["materials"]["skill_upgrade"][0]["icon_local"] = ""
        _refresh_override_status(card)
        self.assertIn("missing_material_icon", self.game.evaluate_quality(card))
        self.assertTrue(self.game.needs_profile_update(card))
        self.assertTrue(self.game.block_incomplete_push(card))
        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("zzz")
            gp.ensure_dirs()
            png = gp.cards_dir / "星见雅.png"
            for age in (60, 4 * 3600 + 1):
                card["meta"]["profile_checked_at"] = int(time.time()) - age
                (gp.chars_dir / "星见雅.json").write_text(json.dumps(card), encoding="utf-8")
                state = self.game.cached_card_state(gp, png)
                self.assertFalse(state.needs_render)
                self.assertEqual(state.repair_on_query, age > 4 * 3600)

    def test_partial_or_misnumbered_mindscapes_need_repair_and_block_both_push_modes(self):
        self.detail["skill_material_groups"]["active"] = {"基础芯片": {"name": "基础芯片", "count": 3}}
        self.detail["skill_materials"].append({"name": "基础芯片", "count": 3})
        complete, _ = self.assemble(template_hash=get_template_hash(self.game.get_template_path()))
        self.assertFalse(self.game.needs_profile_update(complete))
        for diff in ({"node_num": 2}, {"node_num": 7}, {"node_num": True}, {"summary": "  "}, {"title": "3画"}):
            with self.subTest(diff=diff):
                card = deepcopy(complete)
                card["character"]["mindscapes"][2].update(diff)
                self.assertTrue(self.game.needs_profile_update(card))
                self.assertIn("mindscapes", self.game.check_guide_readiness(card).missing_fields)
                self.assertTrue(self.game.block_incomplete_push(card))
                if "node_num" in diff:
                    self.assertIn("coverage_lost:text:mindscapes:3", card_regressions(complete, card))
                _refresh_override_status(card)
                self.assertTrue(card["meta"]["guide_pending"])
                self.assertIn("coverage_lost:guide", card_regressions(complete, card))
        legacy = deepcopy(complete)
        for node in legacy["character"]["mindscapes"]:
            node.pop("node_num")
        self.assertTrue(self.game.check_guide_readiness(legacy).ready)
        self.assertFalse(self.game.needs_profile_update(legacy))

    def test_old_partial_mindscapes_accept_repairs_without_trading_away_another_stage(self):
        old, _ = self.assemble()
        old["meta"].pop("guide_pending", None)
        for i in (0, 1):
            old["character"]["mindscapes"][i]["summary"] = ""
        improved = deepcopy(old)
        improved["character"]["mindscapes"][0]["summary"] = "补充说明"
        _refresh_override_status(improved)
        self.assertTrue(improved["meta"]["guide_pending"])
        self.assertFalse(card_regressions(old, improved))
        improved["character"]["mindscapes"][2]["summary"] = " "
        self.assertIn("coverage_lost:text:mindscapes:3", card_regressions(old, improved))

    def test_hoyowiki_missing_middle_row_cannot_shift_icons_or_text(self):
        payload = _hoyo_detail_fixture()
        component = payload["data"]["page"]["modules"][1]["components"][0]
        rows = json.loads(component["data"])["list"]
        for i, row in enumerate(rows, 1):
            row["icon_url"] = f"https://example.org/{i}.png"
        rows.pop(2)
        component["data"] = json.dumps({"list": rows})
        self.detail = parse_hoyowiki_agent_detail(
            payload, materials_by_ep_id=self.dicts["materials_by_ep_id"],
            obc_mats_by_norm=self.dicts["obc_mats_by_norm"],
        )
        partial, _ = self.assemble()
        self.assertTrue(self.game.block_incomplete_push(partial))
        extra = {"mindscapes": [{"node_num": i, "title": f"影画节点{i}", "summary": f"已核实{i}"}
                                 for i in range(1, 7)]}
        self.detail = sources.merge_obc_profile(self.detail, extra)
        nodes = self.detail["mindscapes"]
        self.assertFalse(nodes[2].get("icon_url"))
        self.assertEqual(nodes[3]["icon_url"], "https://example.org/4.png")
        complete, _ = self.assemble()
        self.assertEqual([n["title"] for n in complete["character"]["mindscapes"]],
                         [f"影画节点{i}" for i in range(1, 7)])
        self.assertTrue(self.game.check_guide_readiness(complete).ready)

    def test_correct_shifted_legacy_mindscapes_only_when_the_same_nodes_are_preserved(self):
        complete, _ = self.assemble()
        old = deepcopy(complete)
        old_nodes = old["character"]["mindscapes"]
        nodes = complete["character"]["mindscapes"]
        # 旧版把缺第三行的五条资料按顺序存进 m1 至 m5，再用纯编号补第六行。
        for i in range(6):
            icon = f"assets/chars/星见雅/m{i + 1}.png"
            nodes[i]["icon_local"] = icon if i != 2 else ""
            if i == 5:
                old_nodes[i].update(title="意象影画 6", summary="", icon_local="")
            else:
                row = nodes[i if i < 2 else i + 1]
                old_nodes[i].update(title=row["title"], summary=row["summary"], icon_local=icon)
        before = deepcopy(old)
        self.assertFalse(card_regressions(old, complete))
        self.assertEqual(old, before)

        # 第五行实际是第六画。即使第三画补到了新图，也不能抵消第六画丢图。
        missing = deepcopy(complete)
        missing["character"]["mindscapes"][2]["icon_local"] = "assets/chars/星见雅/m3.png"
        missing["character"]["mindscapes"][5]["icon_local"] = ""
        self.assertIn("coverage_lost:icons:mindscapes:6", card_regressions(old, missing))
        missing["character"]["mindscapes"][5].update(icon_local="assets/chars/星见雅/m6.png", summary="")
        self.assertIn("coverage_lost:text:mindscapes:6", card_regressions(old, missing))
        for change in ("old_override", "new_override", "id", "duplicate", "reordered", "tail", "effect"):
            with self.subTest(change=change):
                src, dst = deepcopy(old), deepcopy(complete)
                previous = src["character"]["mindscapes"]
                if change == "old_override":
                    src["meta"]["overrides_applied"] = True
                elif change == "new_override":
                    dst["meta"]["overrides_applied"] = True
                elif change == "id":
                    dst["meta"]["entry_id"] = "other"
                elif change == "duplicate":
                    previous[3]["title"] = previous[2]["title"]
                elif change == "reordered":
                    previous[2]["title"], previous[3]["title"] = previous[3]["title"], previous[2]["title"]
                elif change == "tail":
                    previous[5]["summary"] = "已核实的正文"
                else:
                    dst["character"]["mindscapes"][5]["summary"] = " "
                self.assertIn("coverage_lost:icons:mindscapes:3", card_regressions(src, dst))

    def test_partial_mindscapes_merge_by_number_without_mixing_titles_or_icons(self):
        extra = {"mindscapes": [{"node_num": i, "title": f"影画节点{i}", "summary": f"补充{i}"}
                                 for i in range(1, 7)]}
        nodes = self.detail["mindscapes"]
        nodes[2]["summary"] = " "
        nodes[3].update(title="另一个节点", summary="")
        nodes.reverse()
        card, _ = self.assemble()
        self.assertTrue(card["meta"]["guide_pending"])
        self.assertEqual(card["character"]["mindscapes"][0]["title"], "影画节点1")
        merged = sources.merge_obc_profile(self.detail, extra)["mindscapes"]
        self.assertEqual(merged[2]["summary"], "补充3")
        self.assertEqual(merged[2]["icon_url"], nodes[3]["icon_url"])
        self.assertEqual(merged[3]["summary"], "")
        self.assertEqual(merged[0]["summary"], "第1画效果说明")
        self.assertEqual(nodes[3]["summary"], " ")
        nodes[1]["node_num"] = 6
        merged = sources.merge_obc_profile(self.detail, extra)["mindscapes"]
        self.assertFalse(merged[5].get("icon_url"))
        self.assertEqual(merged[5]["summary"], "补充6")

    def test_overrides_revalidate_both_degradation_and_guide_readiness(self):
        old, _ = self.assemble()
        self.prydwen["endgameItems"] = [{"label": "Untranslated Label", "value": "500"}]
        card, _ = self.assemble()
        self.assertTrue(card["meta"]["degraded"])
        self.assertTrue(self.game.block_incomplete_push(card))
        with mock.patch("core.models._load_json_dict", return_value={"graduation_stats": old["graduation_stats"]}):
            fixed = apply_char_overrides(card, "zzz", self.agent["name"])
        _refresh_override_status(fixed)
        self.assertFalse(fixed["meta"]["degraded"])
        self.assertEqual(fixed["meta"]["quality_issues"], [])
        self.assertTrue(self.game.check_guide_readiness(fixed).ready)
        self.assertFalse(card_regressions(old, fixed))
        fixed["teams"]["items"].clear()
        _refresh_override_status(fixed)
        self.assertIn("teams", self.game.check_guide_readiness(fixed).missing_fields)
        self.assertTrue(self.game.block_incomplete_push(fixed))

    def test_teammates_keep_numbers_and_require_an_unambiguous_identity(self):
        agents = {"agents_en_norm": {
            "soldier0anby": {"en_name": "Soldier 0 - Anby", "zh_name": "零号·安比"},
            "irina": {"en_name": "Irina", "zh_name": "伊丽娜"},
            "anbydemara": {"en_name": "Anby Demara", "zh_name": "安比·德玛拉"},
        }}
        for key, expected in (("soldier-11", ""), ("rina", ""), ("anby", "安比·德玛拉")):
            self.assertEqual(sources._resolve_agent_display_info(key, agents, {})["name"], expected)
        agents["agents_en_norm"]["anbyother"] = {"en_name": "Other Anby", "zh_name": "另一个安比"}
        self.assertFalse(sources._resolve_agent_display_info("anby", agents, {})["name"])
        self.assertEqual(sources._resolve_agent_display_info("星见雅", self.dicts, {})["avatar_url"],
                         self.agent["icon_url"])
        self.prydwen["analytics"] = {}
        self.prydwen["synergies"] = [{"Synergy": "yanagi"}, {"Synergy": "yanagi"}]
        bad, _ = self.assemble()
        self.assertEqual(bad["teams"]["items"], [])
        self.assertTrue(bad["teams"]["general_note"])
        self.assertFalse(self.game.check_guide_readiness(bad).ready)
        self.prydwen["synergies"][1]["Synergy"] = "soukaku"
        good, _ = self.assemble()
        self.assertEqual(good["teams"]["items"][0]["members"][0]["name"], "星见雅")
        self.assertTrue(self.game.check_guide_readiness(good).ready)
        self.prydwen.update(synergies=[], teams=[{
            "Member_1": "miyabi,unknown-character", "Member_2": "yanagi", "Member_3": "soukaku"}])
        _, kb = self.assemble()
        self.assertNotIn("unknown-character", kb)

    def test_empty_items_unknown_rarity_and_malformed_optional_numbers(self):
        self.prydwen["analytics"]["shiyuTeamsAll"][0]["app_rate"] = "$undefined"
        self.prydwen["engineBuilds"][0]["Dupes"] = "$undefined"
        self.prydwen["global_engines"] = []
        self.dicts["engines_en_norm"]["hailstormshrine"].pop("obc", None)
        self.agent["rarity_grade"] = ""
        self.prydwen["character"].pop("rarity")
        card, kb = self.assemble()
        self.assertEqual(card["character"]["rarity"], 0)
        top = card["w_engines"]["items"][0]
        self.assertEqual((top["rarity"], top["phase"]), (0, ""))
        self.assertNotIn("稀有度", kb)
        self.assertIn("weapon-primary r0", self.template.render(**card))
        for section in ("w_engines", "graduation_stats", "teams", "bangboos", "drive_discs"):
            card[section] = {}
        html = self.template.render(**card)
        for name in ("推荐邦布", "音擎推荐", "毕业参考面板", "驱动盘配置"):
            self.assertNotIn(name, html)

    def test_paginated_error_never_replaces_a_complete_dictionary(self):
        rows = [{"entry_page_id": str(i)} for i in range(80)]
        saved = {"materials": {"en": rows, "zh": rows}}

        def post(url, params, **kw):
            if params["menu_id"] != "14":
                return {"data": {"list": rows[:1]}}
            if params["page_num"] == 1:
                return {"data": {"list": rows[:50], "total": "80"}}
            return {"retcode": -1, "data": None}

        with (mock.patch.object(sources, "http_post_json", side_effect=post),
              mock.patch.object(sources, "load_cached_dict", return_value=saved),
              mock.patch.object(sources, "save_cached_dict") as save,
              mock.patch.object(sources.time, "sleep") as sleep):
            result = fetch_hoyowiki_dictionaries(cache_path=Path("cached.json"))
        self.assertEqual(sleep.call_count, 4)
        self.assertEqual(result["materials"], saved["materials"])
        self.assertEqual(save.call_args.args[1]["materials"], saved["materials"])

    def test_large_menu_and_short_rsc_with_escaped_delimiter(self):
        rows = [{"entry_page_id": str(i)} for i in range(725)]
        pages = [{"data": {"total": len(rows), "list": rows[i:i + 50]}} for i in range(0, len(rows), 50)]
        with mock.patch.object(sources, "http_post_json", side_effect=pages):
            self.assertEqual(sources.fetch_hoyowiki_menu("14", "zh-cn"), rows)
        bundle = {"character": {"slug": "miyabi", "data": {"t": "$undefined"}},
                  "engineBuilds": [], "diskBuilds": []}
        payload = '1:raw text "])\n2:' + json.dumps(bundle)
        parsed = parse_prydwen_rsc("self.__next_f.push([1," + json.dumps(payload) + "])")
        self.assertIsNone(parsed["character"]["data"]["t"])
        self.assertEqual(translate_stat_expr("ATK% if using Sample > Defence%", self.terms), "攻击力% > 防御力%")

    def test_shifted_mindscape_icon_never_reused_after_download_failure(self):
        primary = "https://example.org/4.png"
        self.detail["mindscapes"][3]["icon_url"] = primary
        path = "assets/chars/星见雅/m4.png"
        for records in ({}, {path: compute_url_hash("https://example.org/5.png")}):
            with self.subTest(records=records), tempfile.TemporaryDirectory() as tmp:
                gp = RuntimePaths.from_data_dir(tmp).for_game("zzz")
                old = gp.data_dir / path
                old.parent.mkdir(parents=True)
                old.write_bytes(b"fifth")
                manifest = records.copy()
                calls = []

                def download(url, dest, **_):
                    if url != primary:
                        return False
                    calls.append(url)
                    if len(calls) == 1:
                        return False
                    dest.write_bytes(b"fourth")
                    return True

                with mock.patch.object(sources, "_download_image_png", side_effect=download):
                    for attempt in range(3):
                        card, _ = self.assemble(game_paths=gp, url_manifest=manifest)
                        icon = card["character"]["mindscapes"][3]["icon_local"]
                        if attempt == 0:
                            self.assertFalse(icon)
                        else:
                            self.assertEqual((gp.data_dir / icon).read_bytes(), b"fourth")
                            self.assertEqual(manifest[icon], compute_url_hash(primary))
                        self.assertEqual(old.read_bytes(), b"fifth")
                        self.assertEqual(manifest.get(path), records.get(path))
                self.assertEqual(calls, [primary, primary])

    def test_stand_failure_uses_actual_fallback_fingerprint(self):
        primary = "https://example.org/stand.png"
        alternate = "https://example.org/other.png"
        self.detail["portrait_stand_url"] = primary
        self.prydwen["character"]["fullImage"] = alternate

        def download(url, dest, **kwargs):
            if url == primary:
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"image")
            return True

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sources, "_download_image_png", side_effect=download):
            gp = RuntimePaths.from_data_dir(tmp).for_game("zzz")
            gp.ensure_dirs()
            manifest = {}
            card, _ = self.assemble(game_paths=gp, url_manifest=manifest)
            self.assertEqual(manifest[card["character"]["portrait_stand_local"]], compute_url_hash(alternate))


class TestPhase2Zzz(unittest.TestCase):
    def test_adapter_discovery_and_aliases(self) -> None:
        adapters = discover_adapters(refresh=True)
        gids = [a.game_id for a in adapters]
        self.assertIn("wuthering_waves", gids)
        self.assertIn("zzz", gids)

        for tok in ("绝区零", "zzz", "ZZZ", "绝"):
            self.assertEqual(resolve_game_id(tok, adapters=adapters), "zzz")

        zzz = get_adapter("绝区零")
        self.assertEqual(zzz.template_name, "card_zzz.html")

        multi_resolver = MultiGameAliasResolver.from_adapters(adapters)
        self.assertEqual(multi_resolver.resolve_name("zzz", "雅"), "星见雅")
        self.assertEqual(multi_resolver.resolve_name("zzz", "星见 雅"), "星见雅")
        self.assertEqual(multi_resolver.resolve_name("zzz", "鲨鱼妹"), "艾莲·乔")
        self.assertEqual(multi_resolver.resolve_name("zzz", "露西"), "露西亚娜·德·蒙特夫")
        self.assertEqual(multi_resolver.resolve_name("zzz", "11号"), "「11号」")
        self.assertEqual(multi_resolver.resolve_name("zzz", "大安比"), "零号·安比")

    def test_obc_catalog_and_hoyowiki_japanese_material_cleanup(self) -> None:
        terms = load_i18n_terms()
        obc = parse_obc_catalog(_obc_fixture())
        self.assertEqual(obc["agents"][0]["name"], "星见雅")
        self.assertEqual(obc["agents"][0]["element"], "烈霜")
        self.assertEqual(obc["agents"][0]["version"], "v1.4")
        self.assertEqual(obc["drive_discs"][0]["two_pc"], "暴击伤害+16%。")

        dicts = build_en_zh_dictionaries(_hoyo_lists_fixture(), obc, terms)
        detail = parse_hoyowiki_agent_detail(
            _hoyo_detail_fixture(),
            materials_by_ep_id=dicts["materials_by_ep_id"],
            obc_mats_by_norm=dicts["obc_mats_by_norm"],
        )
        mat_names = [m["name"] for m in detail["skill_materials"]]
        self.assertIn("丁尼", mat_names)
        self.assertIn("高维数据：闪耀雷光", mat_names)
        self.assertFalse(any("ディニー" in n or "データ" in n for n in mat_names))

    def test_prydwen_rsc_stat_translation_and_assembly(self) -> None:
        terms = load_i18n_terms()
        html = _prydwen_html_fixture()
        self.assertEqual(parse_prydwen_catalog_slugs(html), ["miyabi"])

        prydwen_data = parse_prydwen_rsc(html)
        self.assertEqual(len(prydwen_data["engineBuilds"]), 2)
        self.assertEqual(prydwen_data["diskBuilds"][0]["Set"], "Branch & Blade Song")
        self.assertEqual(len(prydwen_data["endgameItems"]), 4)

        self.assertEqual(translate_stat_expr("CRIT Rate% >= ATK%", terms), "暴击率% ≥ 攻击力%")
        self.assertEqual(translate_stat_expr("Ice DMG% = ATK%", terms), "冰属性伤害% = 攻击力%")
        self.assertEqual(
            translate_stat_expr("CRIT RATE (Until 80%) >= CRIT DMG = ATK% > Anomaly Proficiency = PEN", terms),
            "暴击率 (达80%) ≥ 暴击伤害 = 攻击力% > 异常精通 = 穿透值",
        )

        obc = parse_obc_catalog(_obc_fixture())
        dicts = build_en_zh_dictionaries(_hoyo_lists_fixture(), obc, terms)
        detail = parse_hoyowiki_agent_detail(
            _hoyo_detail_fixture(),
            materials_by_ep_id=dicts["materials_by_ep_id"],
            obc_mats_by_norm=dicts["obc_mats_by_norm"],
        )
        card_json, kb_md = assemble_zzz_character(
            obc["agents"][0],
            detail,
            prydwen_data,
            None,
            dicts,
            terms,
            template_hash="hash123",
        )

        zzz = get_adapter("zzz")
        self.assertTrue(zzz.check_guide_readiness(card_json).ready)
        self.assertEqual(card_json["character"]["name"], "星见雅")
        self.assertEqual(card_json["w_engines"]["items"][0]["name"], "霰落星殿")
        self.assertEqual(card_json["w_engines"]["items"][0]["atk_60"], "743")
        self.assertEqual(card_json["drive_discs"]["four_pc"][0]["name"], "折枝剑歌")
        self.assertEqual(card_json["drive_discs"]["two_pc"][0]["name"], "啄木鸟电音")
        self.assertEqual(card_json["bangboos"]["items"][0]["name"], "格列佛探员")
        self.assertEqual(card_json["teams"]["items"][0]["members"][0]["name"], "星见雅")
        self.assertIn("霰落星殿", kb_md)
        self.assertIn("折枝剑歌", kb_md)

        # 未就绪场景校验
        incomplete = {"w_engines": {"items": []}, "drive_discs": {}, "teams": {}}
        res = zzz.check_guide_readiness(incomplete)
        self.assertFalse(res.ready)
        self.assertEqual(res.missing_fields, ["skill_priority", "w_engines", "drive_discs", "teams"])

        # Layer C overrides 合并校验
        with tempfile.TemporaryDirectory() as tmp:
            ov = Path(tmp)
            (ov / "zzz").mkdir()
            (ov / "zzz" / "星见雅.json").write_text(
                json.dumps({"character": {"role_comment": "手工精校简评"}}),
                encoding="utf-8",
            )
            merged = apply_char_overrides(card_json, "zzz", "星见雅", runtime_overrides_dir=ov)
            self.assertEqual(merged["character"]["role_comment"], "手工精校简评")

        # 模板渲染校验
        env = create_jinja_env(TEMPLATES_DIR)
        rendered = env.get_template("card_zzz.html").render(**card_json)
        self.assertIn("星见雅", rendered)
        self.assertIn("S 级", rendered)
        self.assertIn("烈霜", rendered)
        self.assertIn("异常", rendered)
        self.assertIn("霰落星殿", rendered)
        self.assertIn("折枝剑歌", rendered)
        self.assertIn("格列佛探员", rendered)
        self.assertNotIn("CRIT Rate", rendered)
        self.assertNotIn("Anomaly Proficiency", rendered)
        self.assertTrue(get_template_hash(TEMPLATES_DIR / "card_zzz.html"))

    def test_cli_multi_game_arguments(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["--game", "zzz", "--sync", "--limit", "2"])
        self.assertEqual(args.game, "zzz")
        self.assertTrue(args.sync)
        self.assertEqual(args.limit, 2)

        probe_args = parser.parse_args(["--game", "绝区零", "--probe"])
        self.assertEqual(probe_args.game, "绝区零")
        self.assertTrue(probe_args.probe)

    def test_v34_dictionary_alignment_en_fallback_and_curated_teams(self) -> None:
        terms = load_i18n_terms()
        obc_payload = _obc_fixture()
        ch43 = obc_payload["data"]["list"][0]["children"][0]["list"]
        ch43.extend(
            [
                {
                    "content_id": "2290",
                    "title": "挽昼",
                    "article_time": "2026-12-02",
                    "icon": "https://example.com/sunbringer.png",
                    "summary": "挽昼,3.4,罗斯凯利法",
                    "ext": json.dumps(
                        {"c_43": {"filter": {"text": '["稀有度/S","属性/燎源","特性/锋御","阵营/罗斯凯利法"]'}}},
                        ensure_ascii=False,
                    ),
                },
                {
                    "content_id": "2293",
                    "title": "知更鸟",
                    "article_time": "2026-12-02",
                    "icon": "https://example.com/robin.png",
                    "summary": "知更鸟,3.4,未明界域",
                    "ext": json.dumps(
                        {"c_43": {"filter": {"text": '["稀有度/S","属性/以太","特性/防护","阵营/未明界域"]'}}},
                        ensure_ascii=False,
                    ),
                },
                {
                    "content_id": "999",
                    "title": "星徽·比利·奇德",
                    "article_time": "2026-11-01",
                    "icon": "https://example.com/billy_star.png",
                    "summary": "3.3",
                    "ext": json.dumps({"c_43": {"filter": {"text": '["稀有度/S","属性/物理","特性/强攻"]'}}}),
                },
            ]
        )
        # 补充 3.4 音擎与驱动盘到 OBC
        obc_payload["data"]["list"][0]["children"][2]["list"].append(
            {
                "content_id": "4590",
                "title": "蜃炎梦火",
                "icon": "https://example.com/dragonfire.png",
                "ext": json.dumps({"c_45": {"filter": {"text": '["稀有度/S","特性/锋御"]'}}}),
            }
        )
        obc_payload["data"]["list"][0]["children"][3]["list"].append(
            {
                "content_id": "4690",
                "title": "星之碑",
                "icon": "https://example.com/monument.png",
                "ext": json.dumps(
                    {
                        "c_46": {
                            "table": {
                                "list": [
                                    {"key": "2", "value": "防御力+16%。"},
                                    {"key": "4", "value": "无视目标20%防御力。"},
                                ]
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
            }
        )
        obc = parse_obc_catalog(obc_payload)

        hoyo_lists = _hoyo_lists_fixture()
        # Sunbringer/Robin 仅存在于 EN 列表；星徽·比利 中文前缀不同
        hoyo_lists["agents"]["en"].extend(
            [
                {"entry_page_id": "1227", "name": "Sunbringer", "icon_url": ""},
                {"entry_page_id": "1229", "name": "Robin", "icon_url": ""},
                {"entry_page_id": "1073", "name": "Starlight Billy", "icon_url": ""},
            ]
        )
        hoyo_lists["agents"]["zh"].append({"entry_page_id": "1073", "name": "星徽·比利", "icon_url": ""})

        dicts = build_en_zh_dictionaries(hoyo_lists, obc, terms)
        self.assertEqual(dicts["agents_zh_to_ep"].get("挽昼"), "1227")
        self.assertEqual(dicts["agents_zh_to_ep"].get("知更鸟"), "1229")
        self.assertEqual(dicts["agents_zh_to_ep"].get("星徽·比利·奇德"), "1073")
        self.assertEqual(
            _resolve_prydwen_slug("挽昼", obc["agents"][3], dicts, ["sunbringer", "robin"], terms),
            "sunbringer",
        )
        self.assertEqual(dicts["engines_en_norm"]["dragonfiremirage"]["zh_name"], "蜃炎梦火")
        self.assertEqual(dicts["discs_en_norm"]["monumentofthestar"]["zh_name"], "星之碑")

        # 模拟 zh-cn 空占位页 + en-us 有立绘/技能图标/材料的双请求回退
        zh_stub = {"data": {"page": {"name": "挽昼", "modules": [{"name": "画廊", "components": []}]}}}
        en_detail = {
            "data": {
                "page": {
                    "name": "Sunbringer",
                    "desc": "<p>English quote should not leak.</p>",
                    "header_img_url": "https://example.com/sun_hdr.gif",
                    "icon_url": "https://example.com/sun_ico.gif",
                    "filter_values": {
                        "agent_stats": {"values": ["Fire"], "value_types": [{"icon": "https://example.com/fire.png"}]},
                        "agent_specialties": {
                            "values": ["Armorer"],
                            "value_types": [{"icon": "https://example.com/armorer.png"}],
                        },
                        "agent_faction": {"values": ["Roscaelifer"], "value_types": []},
                    },
                    "modules": [
                        {
                            "name": "Mindscapes",
                            "components": [
                                {
                                    "component_id": "summaryList",
                                    "data": json.dumps(
                                        {
                                            "list": [
                                                {"name": "EN Mind 1", "desc": "EN desc 1", "icon_url": "https://example.com/m1.png"}
                                                for _ in range(6)
                                            ]
                                        }
                                    ),
                                }
                            ],
                        },
                        {
                            "name": "Skills",
                            "components": [
                                {
                                    "component_id": "agent_talent",
                                    "data": json.dumps(
                                        {
                                            "list": [
                                                {"title": "Basic Attack", "icon_url": "https://example.com/sk_ba.png"},
                                                {"title": "Assist Attack", "icon_url": "https://example.com/sk_as.png"},
                                                {"title": "Ultimate", "icon_url": "https://example.com/sk_ult.png"},
                                                {"title": "Core Skill", "icon_url": "https://example.com/sk_core.png", "materials": []},
                                            ]
                                        }
                                    ),
                                }
                            ],
                        },
                        {
                            "name": "Ascension",
                            "components": [
                                {
                                    "component_id": "ascension",
                                    "data": json.dumps(
                                        {
                                            "list": [
                                                {
                                                    "key": "60",
                                                    "materials": [
                                                        '$[{"ep_id":"32","amount":10000,"nickname":"Denny"},{"ep_id":"9999","amount":5,"nickname":"Unmapped EN Mat"}]$'
                                                    ],
                                                }
                                            ]
                                        }
                                    ),
                                }
                            ],
                        },
                    ],
                }
            }
        }
        with mock.patch(
            "core.games.zzz.sources.http_get_json",
            side_effect=[zh_stub, en_detail],
        ):
            merged_detail = fetch_hoyowiki_agent_detail(
                "1227",
                materials_by_ep_id=dicts["materials_by_ep_id"],
                obc_mats_by_norm=dicts["obc_mats_by_norm"],
                terms=terms,
            )

        self.assertEqual(merged_detail["portrait_url"], "https://example.com/sun_hdr.gif")
        self.assertEqual(merged_detail["quote"], "")
        self.assertEqual(merged_detail["faction"], "")
        self.assertIn("支援技", merged_detail["skills_info"])
        self.assertIn("连携技", merged_detail["skills_info"])
        self.assertEqual([m["name"] for m in merged_detail["ascension_materials"]], ["丁尼"])
        self.assertEqual(merged_detail["mindscapes"][0]["title"], "意象影画 1")
        self.assertEqual(merged_detail["mindscapes"][0]["summary"], "")
        self.assertEqual(merged_detail["mindscapes"][0]["icon_url"], "https://example.com/m1.png")

        # Prydwen analytics 为空时使用 prydwen_data["teams"] 构建配队并通过就绪门控
        prydwen_mock = {
            "skillOrder": {"Order": "Special Attack, Chain Attack"},
            "character": {"name": "Sunbringer", "rarity": "S", "element": "Fire", "style": "Armorer"},
            "engineBuilds": [{"Engine": "Dragonfire Mirage", "Dupes": 1, "Percentage_top": "100.00%"}],
            "diskBuilds": [{"Set": "Monument of the Star", "Percentage": "100.00%", "Set_small_1": "Woodpecker Electro"}],
            "statBuilds": [{"Disk_4": "CRIT Rate%", "Disk_5": "Fire DMG%", "Disk_6": "DEF%", "Substats": "CRIT RATE > DEF%"}],
            "teams": [
                {"Member_1": "sunbringer", "Member_2": "robin, rina", "Member_3": "soukaku, starlight-billy"}
            ],
            "analytics": {},
            "global_characters": [
                {"slug": "sunbringer", "name": "Sunbringer"},
                {"slug": "robin", "name": "Robin"},
                {"slug": "soukaku", "name": "Soukaku"},
            ],
            "global_engines": [],
            "global_drive_sets": [],
        }
        sun_agent = next(a for a in obc["agents"] if a["name"] == "挽昼")
        card_json, _ = assemble_zzz_character(
            sun_agent,
            merged_detail,
            prydwen_mock,
            {"faction": "罗斯凯利法", "version": "v3.4"},
            dicts,
            terms,
            template_hash="h34",
        )
        self.assertTrue(get_adapter("zzz").check_guide_readiness(card_json).ready)
        self.assertEqual(card_json["w_engines"]["items"][0]["name"], "蜃炎梦火")
        self.assertEqual(card_json["drive_discs"]["four_pc"][0]["name"], "星之碑")
        self.assertEqual(len(card_json["teams"]["items"]), 1)
        self.assertEqual([m["name"] for m in card_json["teams"]["items"][0]["members"]], ["挽昼", "知更鸟", "苍角"])
        self.assertIn("可替换位", card_json["teams"]["items"][0]["note"])

    def test_stat_phrases_dict_cache_quality_gate_asset_refresh_and_smart_matching(self) -> None:
        terms = load_i18n_terms()
        # 1. Attack 25 -> 攻击力% 25%，in statscreen / Lumen DMG% 无英文残片
        self.assertEqual(
            _format_engine_substat({"stat": "Attack", "max_special": 25}, terms),
            "攻击力% 25%",
        )
        self.assertEqual(
            translate_stat_expr("ATK% (Until 4000 in statscreen) > Anomaly Proficiency > PEN", terms),
            "攻击力% (达4000 面板) > 异常精通 > 穿透值",
        )
        self.assertEqual(translate_stat_expr("Lumen DMG% = ATK%", terms), "流明属性伤害% = 攻击力%")

        # 2. HoYoWiki 词典分栏目容错 + 磁盘缓存回退 + 双缺失 Fail-Fast
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache" / "hoyowiki_dicts.json"
            fixture_lists = _hoyo_lists_fixture()

            def _ok_menu(mid, lang, **_kw):
                key_map = {"8": "agents", "11": "w_engines", "12": "drive_discs", "14": "materials", "15": "bangboos"}
                lang_k = "en" if lang == "en-us" else "zh"
                return list(fixture_lists[key_map[str(mid)]][lang_k])

            with mock.patch("core.games.zzz.sources.fetch_hoyowiki_menu", side_effect=_ok_menu):
                loaded = fetch_hoyowiki_dictionaries(cache_path=cache_path)
            self.assertTrue(cache_path.is_file())
            self.assertEqual(len(loaded["w_engines"]["zh"]), 2)

            # 在线全部失败时回退使用缓存
            with mock.patch("core.games.zzz.sources.fetch_hoyowiki_menu", side_effect=RuntimeError("timeout")):
                fallback_loaded = fetch_hoyowiki_dictionaries(cache_path=cache_path)
            self.assertEqual(len(fallback_loaded["agents"]["en"]), 3)

            # 无缓存且在线失败时 Fail-Fast 抛错
            with mock.patch("core.games.zzz.sources.fetch_hoyowiki_menu", side_effect=RuntimeError("timeout")):
                with self.assertRaises(RuntimeError):
                    fetch_hoyowiki_dictionaries(cache_path=Path(tmp) / "missing.json")

            # 3. 驱动盘未命中中文时不泄漏 Prydwen 英文长句，且残次卡片被质量门控拦截
            obc = parse_obc_catalog(_obc_fixture())
            empty_dicts = build_en_zh_dictionaries({}, obc, terms)
            prydwen_bad = {
                "character": {"name": "Remielle", "rarity": "S", "element": "Lumen", "style": "Anomaly"},
                "engineBuilds": [{"Engine": "Ode of Resurrected Wings", "Dupes": 1, "Percentage_top": "100%"}],
                "diskBuilds": [{"Set": "Feathered Fate", "Percentage": "100%", "Set_small_1": "Freedom Blues"}],
                "statBuilds": [{"Disk_4": "Anomaly Proficiency", "Disk_5": "ATK%", "Disk_6": "ATK%"}],
                "teams": [{"Member_1": "remielle", "Member_2": "miyabi", "Member_3": "soukaku"}],
                "global_drive_sets": [
                    {
                        "name": "Feathered Fate",
                        "piece_2": "Anomaly Proficiency +30",
                        "piece_4": "When the equipper enters the battlefield, gain 20% DMG.",
                    }
                ],
                "global_engines": [],
                "global_characters": [],
            }
            bad_json, _ = assemble_zzz_character(
                {"content_id": "2299", "name": "蕾米埃尔·丹", "rarity_grade": "S", "element": "流明", "specialty": "异常"},
                {},
                prydwen_bad,
                None,
                empty_dicts,
                terms,
                template_hash="h_bad",
            )
            self.assertEqual(bad_json["drive_discs"]["four_pc"][0]["four_pc"], "")
            self.assertTrue(bad_json["meta"]["degraded"])
            self.assertTrue(bad_json["meta"]["quality_issues"])
            zzz = get_adapter("zzz")
            self.assertFalse(zzz.check_guide_readiness(bad_json).ready)
            bad_path = Path(tmp) / "bad.json"
            bad_path.write_text(json.dumps(bad_json, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(is_zzz_char_missing_data(bad_path, "h_bad"))

            good_json = {"meta": {"degraded": False, "quality_issues": []}}
            self.assertTrue(should_preserve_existing_card(good_json, bad_json, game_id="zzz"))

            # 只减少英文漏译数量仍不能发布，全部译完且清除降级标记后允许旧卡自愈。
            legacy_bad = {
                "meta": {"game_id": "zzz", "hoyowiki_id": ""},
                "character": {"name": "比利·奇德", "role_comment": "", "mindscapes": [{"title": f"意象影画 {i}", "summary": ""} for i in range(1, 7)]},
                "w_engines": {"items": [{"name": "The Brimstone", "main_stat": "Attack 30", "note": "精炼 P5"}]},
                "drive_discs": {"four_pc": [{"name": "Woodpecker Electro", "two_pc": "CRIT Rate +8%", "four_pc": ""}], "main_stats": [], "sub_stats": []},
                "bangboos": {"items": [{"name": "Snap"}]},
                "teams": {"items": []},
                "materials": {"ascension_60": [], "skill_upgrade": []},
            }
            improved_new = {
                "meta": {"game_id": "zzz", "hoyowiki_id": "511", "degraded": True, "quality_issues": ["english_leak:bangboo_name"]},
                "w_engines": {"items": [{"name": "硫磺石", "main_stat": "攻击力% 30%", "note": "精炼 P5"}]},
                "drive_discs": {"four_pc": [{"name": "啄木鸟电音", "two_pc": "暴击率+8%", "four_pc": "暴击时攻击提升"}], "main_stats": [], "sub_stats": []},
                "bangboos": {"items": [{"name": "Snap"}]},
                "teams": {"items": []},
                "materials": {"ascension_60": [{"name": "丁尼"}], "skill_upgrade": []},
            }
            self.assertTrue(should_preserve_existing_card(legacy_bad, improved_new, game_id="zzz"))
            improved_new["bangboos"]["items"][0]["name"] = "咔嚓仔"
            improved_new["meta"].update(degraded=False, quality_issues=[])
            self.assertFalse(should_preserve_existing_card(legacy_bad, improved_new, game_id="zzz"))

            # 4. 资产 URL 变更自动覆盖更新（不再被旧图锁死）
            gp = RuntimePaths.from_data_dir(tmp).for_game("zzz")
            gp.ensure_dirs()
            import io
            from PIL import Image

            def _make_png_bytes(color):
                buf = io.BytesIO()
                Image.new("RGBA", (8, 8), color).save(buf, format="PNG")
                return buf.getvalue()

            class _FakeResp:
                def __init__(self, payload: bytes):
                    self._p = payload
                def read(self):
                    return self._p
                def __enter__(self):
                    return self
                def __exit__(self, *_a):
                    return False

            class _FakeOpener:
                def __init__(self):
                    self.calls = 0
                def open(self, req, timeout=20.0):
                    self.calls += 1
                    return _FakeResp(_make_png_bytes((255, 0, 0, 255) if self.calls == 1 else (0, 255, 0, 255)))

            fake_opener = _FakeOpener()
            with mock.patch("core.games.zzz.sources.build_opener", return_value=fake_opener):
                _localize_one("https://example.com/thumb.png", "assets/chars/test/stand.png", gp)
                _localize_one("https://example.com/thumb.png", "assets/chars/test/stand.png", gp)
                self.assertEqual(fake_opener.calls, 1)
                _localize_one("https://example.com/official_full.png", "assets/chars/test/stand.png", gp)
                self.assertEqual(fake_opener.calls, 2)
                stored = json.loads((gp.assets_dir / ".url_manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(stored["assets/chars/test/stand.png"], compute_url_hash("https://example.com/official_full.png"))

            # 5. 多级智能匹配：蕾米 / remielle / 未来新角色零人工别名 + 歧义只提示不乱猜
            (gp.cards_dir / "蕾米埃尔·丹.png").write_bytes(b"PNG-REMI")
            (gp.chars_dir / "蕾米埃尔·丹.json").write_text(
                json.dumps({"character": {"name": "蕾米埃尔·丹", "en_name": "REMIELLE"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            (gp.cards_dir / "阿尔法·贝塔.png").write_bytes(b"PNG-ALPHA")
            (gp.chars_dir / "阿尔法·贝塔.json").write_text(
                json.dumps({"character": {"name": "阿尔法·贝塔", "en_name": "ALPHA"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            resolver = zzz.get_resolver()
            self.assertEqual(resolver.resolve_card_match("蕾米", gp.cards_dir)[0], "蕾米埃尔·丹")
            self.assertEqual(resolver.resolve_card_match("remielle", gp.cards_dir)[0], "蕾米埃尔·丹")
            self.assertEqual(resolver.resolve_card_match("阿尔", gp.cards_dir)[0], "阿尔法·贝塔")
            self.assertEqual(resolver.resolve_card_match("alpha", gp.cards_dir)[0], "阿尔法·贝塔")

            # 新增同前缀角色制造歧义：仅返回 ambiguous 列表而不误命中
            (gp.cards_dir / "阿尔托·莉亚.png").write_bytes(b"PNG-ALT")
            canon, hit_p, amb = resolver.resolve_card_match("阿尔", gp.cards_dir)
            self.assertIsNone(hit_p)
            self.assertEqual(set(amb), {"阿尔法·贝塔", "阿尔托·莉亚"})

    def test_prydwen_rsc_undefined_refs_and_asset_localizer_cache(self) -> None:
        terms = load_i18n_terms()
        obc = parse_obc_catalog(_obc_fixture())
        dicts = build_en_zh_dictionaries(_hoyo_lists_fixture(), obc, terms)

        # 构造卡芙卡类前瞻角色：Prydwen RSC 字段大量为 "$undefined" / 无效引用
        rsc_payload = {
            "global": {"characters": [{"slug": "kafka", "name": "Kafka"}], "weapons": [], "discs": [], "bangboos": []},
            "character": {
                "slug": "kafka",
                "name": "Kafka",
                "rarity": "S",
                "element": "Electric",
                "role": "Anomaly",
                "endgameStats": "$undefined",
                "fullImageUrl": "https://example.com/kafka_full.png",
            },
            "analytics": "$undefined",
            "skillOrder": "$1b",
            "teams": "$undefined",
            "shiyuTeamsAll": "$undefined",
            "deadlyTeamsAll": "$undefined",
            "statBuilds": "$undefined",
            "engineBuilds": "$undefined",
            "diskBuilds": "$undefined",
            "bangboos": "$undefined",
            "synergies": "$undefined",
            "weapon": {"name": "Weeping Gemini"},
            "skill": {"Core": "Core"},
            "mindscapes": [],
        }
        rsc_text = (
            "1a:" + json.dumps(rsc_payload, ensure_ascii=False) + "\n"
            "1b:$undefined\n"
        )
        html = f"<script>self.__next_f.push([1,{json.dumps(rsc_text)}])</script>"
        parsed = parse_prydwen_rsc(html)
        self.assertEqual(parsed["analytics"], {})
        self.assertEqual(parsed["skillOrder"], {})
        self.assertEqual(parsed["teams"], [])
        self.assertEqual(parsed["bangboos"], [])

        # analytics 为 dict 但其内部 builds/teams 为 "$undefined" 时也能安全收敛
        rsc_nested = dict(rsc_payload, analytics={"builds": "$undefined", "shiyuTeamsAll": "$undefined", "deadlyTeamsAll": "$undefined"})
        html_nested = f"<script>self.__next_f.push([1,{json.dumps('1a:' + json.dumps(rsc_nested, ensure_ascii=False))}])</script>"
        parsed_nested = parse_prydwen_rsc(html_nested)
        self.assertEqual(parsed_nested["analytics"]["builds"], {})
        self.assertEqual(parsed_nested["analytics"]["shiyuTeamsAll"], [])
        self.assertEqual(parsed_nested["analytics"]["deadlyTeamsAll"], [])

        obc_kafka = {
            "entry_id": "2300",
            "name": "卡芙卡",
            "rarity": 5,
            "element": "电",
            "specialty": "异常",
            "faction": "新艾利都",
            "icon_url": "https://example.com/kafka.png",
            "update_at": "2026-12-03",
        }
        card_json, kb_md = assemble_zzz_character(
            obc_kafka,
            {},
            parsed,
            None,
            dicts,
            terms,
            template_hash="h_kafka",
        )
        self.assertEqual(card_json["character"]["name"], "卡芙卡")
        self.assertIn("卡芙卡", kb_md)

        # 验证 untracked 非立绘复用 + tracked URL 变更重下 + failed_urls 负缓存
        import io
        from PIL import Image

        def _make_png_bytes() -> bytes:
            buf = io.BytesIO()
            Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(buf, format="PNG")
            return buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("zzz")
            gp.ensure_dirs()
            shared_rel = "assets/shared/mat_existing.png"
            shared_path = gp.data_dir / shared_rel
            shared_path.parent.mkdir(parents=True, exist_ok=True)
            shared_path.write_bytes(_make_png_bytes())

            manifest: dict[str, str] = {}
            failed_urls: set[str] = set()

            class _FakeResp:
                def __init__(self, payload: bytes):
                    self._p = payload
                def read(self):
                    return self._p
                def __enter__(self):
                    return self
                def __exit__(self, *_a):
                    return False

            class _FlakyOpener:
                def __init__(self):
                    self.urls: list[str] = []
                def open(self, req, timeout=12.0):
                    u = req.full_url
                    self.urls.append(u)
                    if "broken" in u:
                        raise RuntimeError("HTTP Error 404")
                    return _FakeResp(_make_png_bytes())

            opener = _FlakyOpener()
            with mock.patch("core.games.zzz.sources.build_opener", return_value=opener):
                # 1. 本地已有非立绘资产且 manifest 未记录：不重下并回填 manifest
                got1 = _localize_one(
                    "https://example.com/mat_v1.png",
                    shared_rel,
                    gp,
                    url_manifest=manifest,
                    failed_urls=failed_urls,
                )
                self.assertEqual(got1, shared_rel)
                self.assertEqual(opener.urls, [])
                self.assertEqual(manifest.get(shared_rel), compute_url_hash("https://example.com/mat_v1.png"))

                # 2. manifest 已记录后 URL 变更：自动重下并更新记录
                got2 = _localize_one(
                    "https://example.com/mat_v2.png",
                    shared_rel,
                    gp,
                    url_manifest=manifest,
                    failed_urls=failed_urls,
                )
                self.assertEqual(got2, shared_rel)
                self.assertEqual(opener.urls, ["https://example.com/mat_v2.png"])
                self.assertEqual(manifest.get(shared_rel), compute_url_hash("https://example.com/mat_v2.png"))

                # 3. 下载失败记录到 failed_urls 负缓存，后续同 URL 不重复撞网
                opener.urls.clear()
                fail1 = _localize_one(
                    "https://example.com/broken.png",
                    "assets/shared/broken.png",
                    gp,
                    url_manifest=manifest,
                    failed_urls=failed_urls,
                )
                fail2 = _localize_one(
                    "https://example.com/broken.png",
                    "assets/shared/broken.png",
                    gp,
                    url_manifest=manifest,
                    failed_urls=failed_urls,
                )
                self.assertEqual(fail1, "")
                self.assertEqual(fail2, "")
                self.assertIn("https://example.com/broken.png", failed_urls)
                self.assertEqual(opener.urls, ["https://example.com/broken.png"])

    def test_v224_asymmetric_hoyowiki_reconcile_material_obc_fallback_and_quality_gates(self) -> None:
        terms = load_i18n_terms()

        # 1. HoYoWiki 列表单语异步缺失时通过详情接口自动补全并落盘缓存
        asym_lists = {
            "agents": {
                "en": [{"entry_page_id": "101", "name": "Hoshimi Miyabi", "icon_url": "https://ex/miyabi.png"}],
                "zh": [{"entry_page_id": "101", "name": "星见雅", "icon_url": "https://ex/miyabi.png"}],
            },
            "w_engines": {
                "en": [
                    {"entry_page_id": "201", "name": "Hailstorm Shrine", "icon_url": ""},
                    {"entry_page_id": "1209", "name": "Crimson Moon Casket", "icon_url": "https://ex/1209.png"},
                ],
                "zh": [{"entry_page_id": "201", "name": "霰落星殿", "icon_url": ""}],
            },
            "drive_discs": {
                "en": [{"entry_page_id": "301", "name": "Branch & Blade Song", "icon_url": ""}],
                "zh": [
                    {"entry_page_id": "301", "name": "折枝剑歌", "icon_url": ""},
                    {"entry_page_id": "1176", "name": "谶羽之誓", "icon_url": "https://ex/1176.png"},
                ],
            },
            "materials": {"en": [], "zh": []},
            "bangboos": {
                "en": [{"entry_page_id": "401", "name": "Agent Gulliver", "icon_url": ""}],
                "zh": [
                    {"entry_page_id": "401", "name": "格列佛探员", "icon_url": ""},
                    {"entry_page_id": "985", "name": "芽芽", "icon_url": "https://ex/985.png"},
                ],
            },
        }
        menu_map = {"8": "agents", "11": "w_engines", "12": "drive_discs", "14": "materials", "15": "bangboos"}

        def _asym_menu(mid, lang, **_kw):
            return list(asym_lists[menu_map[str(mid)]]["en" if lang == "en-us" else "zh"])

        detail_replies = {
            ("1209", "zh-cn"): {"data": {"page": {"name": "绯月银棺", "icon_url": "https://ex/1209_zh.png"}}},
            ("1176", "en-us"): {"data": {"page": {"name": "Feathered Fate", "icon_url": "https://ex/1176_en.png"}}},
            ("985", "en-us"): {"data": {"page": {"name": "Sprout", "icon_url": "https://ex/985_en.png"}}},
        }

        def _detail_get(url, headers=None, **_kw):
            ep = url.split("entry_page_id=")[-1]
            lang = (headers or {}).get("x-rpc-language", "")
            return detail_replies[(ep, lang)]

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "hoyowiki_dicts.json"
            with (
                mock.patch("core.games.zzz.sources.fetch_hoyowiki_menu", side_effect=_asym_menu),
                mock.patch("core.games.zzz.sources.http_get_json", side_effect=_detail_get),
            ):
                reconciled = fetch_hoyowiki_dictionaries(cache_path=cache_path)

            cached_saved = load_cached_dict(cache_path)
            self.assertIsNotNone(cached_saved)
            self.assertTrue(any(x["entry_page_id"] == "1209" and x["name"] == "绯月银棺" for x in reconciled["w_engines"]["zh"]))
            self.assertTrue(any(x["entry_page_id"] == "1176" and x["name"] == "Feathered Fate" for x in reconciled["drive_discs"]["en"]))
            self.assertTrue(any(x["entry_page_id"] == "985" and x["name"] == "Sprout" for x in reconciled["bangboos"]["en"]))

            dicts = build_en_zh_dictionaries(reconciled, parse_obc_catalog(_obc_fixture()), terms)
            self.assertEqual(dicts["engines_en_norm"]["crimsonmooncasket"]["zh_name"], "绯月银棺")
            self.assertEqual(dicts["discs_en_norm"]["featheredfate"]["zh_name"], "谶羽之誓")
            self.assertEqual(dicts["bangboos_en_norm"]["sprout"]["zh_name"], "芽芽")

        # 2. 词条拼写变体、副属性百分比与条件短语零英文泄漏
        self.assertEqual(_format_engine_substat({"stat": "Crit Damage", "max_special": 48}, terms), "暴击伤害% 48%")
        for expr in (
            "Anomaly Profiency",
            "ATK% (top priority until ability cap)",
            "Flat ATK (Top Priorities Until Ability Cap)",
            "CRIT Rate (Until 75% in stat screen)",
            "CRIT Rate% (aim for 70%+)",
            "CRIT Rate (Until 50% if using 4P King / 4pc Crimson)",
        ):
            translated = translate_stat_expr(expr, terms)
            self.assertEqual(evaluate_card_quality("zzz", {"drive_discs": {"sub_stats": [translated]}}), [], f"leak in {expr}: {translated}")

        # 3. HoYoWiki 材料繁简归一去重 + 缺失图标自动回退 OBC
        obc_payload = _obc_fixture()
        obc_payload["data"]["list"][0]["children"][4]["list"].extend(
            [
                {"content_id": "701", "title": "高维数据：拟造核心", "icon": "https://obc.example/core.gif", "ext": "{}"},
                {"content_id": "702", "title": "高维数据：深蚀回路", "icon": "https://obc.example/circuit.gif", "ext": "{}"},
                {"content_id": "703", "title": "刻命残蜕", "icon": "https://obc.example/remnant.gif", "ext": "{}"},
            ]
        )
        obc_parsed = parse_obc_catalog(obc_payload)
        dicts_mats = build_en_zh_dictionaries(_hoyo_lists_fixture(), obc_parsed, terms)

        mixed_detail_payload = {
            "data": {
                "page": {
                    "name": "克拉蕾·弗林特",
                    "modules": [
                        {
                            "name": "代理人技能",
                            "components": [
                                {
                                    "component_id": "agent_talent",
                                    "data": json.dumps(
                                        {
                                            "list": [
                                                {
                                                    "title": "核心技",
                                                    "materials": [
                                                        '$[{"ep_id":1199,"icon":"","amount":15,"name":"高維資料：擬造核心"}]$',
                                                        '$[{"ep_id":1199,"icon":"","amount":30,"name":"高维数据：拟造核心"}]$',
                                                        '$[{"ep_id":1102,"icon":"","amount":10,"name":"高維資料：深蝕迴路"}]$',
                                                        '$[{"ep_id":1103,"icon":"","amount":4,"name":"刻命殘蛻"}]$',
                                                    ],
                                                }
                                            ]
                                        }
                                    ),
                                }
                            ],
                        }
                    ],
                }
            }
        }
        parsed_detail = parse_hoyowiki_agent_detail(
            mixed_detail_payload,
            materials_by_ep_id=dicts_mats["materials_by_ep_id"],
            obc_mats_by_norm=dicts_mats["obc_mats_by_norm"],
        )
        skill_mats = {m["name"]: m for m in parsed_detail["skill_materials"]}
        self.assertEqual(set(skill_mats.keys()), {"高维数据：拟造核心", "高维数据：深蚀回路", "刻命残蜕"})
        self.assertEqual(skill_mats["高维数据：拟造核心"]["count"], 45)
        self.assertEqual(skill_mats["高维数据：拟造核心"]["icon_url"], "https://obc.example/core.gif")
        self.assertEqual(skill_mats["高维数据：深蚀回路"]["icon_url"], "https://obc.example/circuit.gif")
        self.assertEqual(skill_mats["刻命残蜕"]["icon_url"], "https://obc.example/remnant.gif")

        # 4. 质量门控：有 hoyowiki_id 却漏材料 -> missing_materials；已本地化卡片缺材料图 -> missing_material_icon；离线模式不误报
        missing_mats_card = {
            "meta": {"game_id": "zzz", "hoyowiki_id": "752"},
            "w_engines": {"items": [{"name": "青溟鸟舍", "main_stat": "生命值% 30%", "note": "精炼 P1"}]},
            "materials": {"ascension_60": [], "skill_upgrade": []},
        }
        self.assertIn("missing_materials", evaluate_card_quality("zzz", missing_mats_card))

        localized_missing_icon = {
            "meta": {"game_id": "zzz", "hoyowiki_id": "995"},
            "character": {"portrait_local": "assets/chars/x/portrait.png"},
            "materials": {
                "ascension_60": [{"name": "丁尼", "icon_local": "assets/shared/denny.png"}],
                "skill_upgrade": [{"name": "浊纹晶质", "icon_local": ""}],
            },
        }
        self.assertIn("missing_material_icon", evaluate_card_quality("zzz", localized_missing_icon))

        offline_unlocalized = {
            "meta": {"game_id": "zzz", "hoyowiki_id": "995"},
            "character": {"portrait_local": ""},
            "materials": {"ascension_60": [{"name": "丁尼", "icon_local": ""}], "skill_upgrade": []},
        }
        self.assertNotIn("missing_material_icon", evaluate_card_quality("zzz", offline_unlocalized))

    def test_hoyowiki_retry_upstream_pending_materials_and_prydwen_retry(self) -> None:
        terms = load_i18n_terms()
        obc = parse_obc_catalog(_obc_fixture())
        dicts = build_en_zh_dictionaries(_hoyo_lists_fixture(), obc, terms)

        # 1. HoYoWiki 详情重试：URLError -> 非零 retcode -> 空 page -> 最终成功
        ok_zh_payload = _hoyo_detail_fixture()
        with (
            mock.patch(
                "core.games.zzz.sources.http_get_json",
                side_effect=[
                    urllib.error.URLError("reset"),
                    {"retcode": -1, "message": "rate limit", "data": {}},
                    {"retcode": 0, "data": {"page": {}}},
                    ok_zh_payload,
                ],
            ),
            mock.patch("core.games.zzz.sources.time.sleep") as mock_sleep,
        ):
            detail = fetch_hoyowiki_agent_detail(
                "101",
                materials_by_ep_id=dicts["materials_by_ep_id"],
                obc_mats_by_norm=dicts["obc_mats_by_norm"],
                terms=terms,
            )
            self.assertEqual(detail["name"], "星见雅")
            self.assertEqual(mock_sleep.call_count, 3)

        # HTTP 500 瞬态错误同样重试
        with (
            urllib.error.HTTPError("https://ex", 500, "ISE", {}, io.BytesIO(b"")) as transient_error,
            mock.patch(
                "core.games.zzz.sources.http_get_json",
                side_effect=[
                    transient_error,
                    ok_zh_payload,
                ],
            ),
            mock.patch("core.games.zzz.sources.time.sleep") as mock_sleep_500,
        ):
            detail_500 = fetch_hoyowiki_agent_detail(
                "101",
                materials_by_ep_id=dicts["materials_by_ep_id"],
                obc_mats_by_norm=dicts["obc_mats_by_norm"],
                terms=terms,
            )
            self.assertEqual(detail_500["name"], "星见雅")
            self.assertEqual(mock_sleep_500.call_count, 1)

        # 2. 双语均有真实详情页但均未录入材料（如 知更鸟）：标记 materials_pending_upstream=True，放行质量门控但保留 --fix-missing 标记
        pending_zh = {
            "retcode": 0,
            "data": {
                "page": {
                    "name": "知更鸟",
                    "header_img_url": "https://example.com/robin.png",
                    "modules": [
                        {
                            "name": "意象影画",
                            "components": [
                                {
                                    "component_id": "summaryList",
                                    "data": json.dumps(
                                        {"list": [{"name": f"影画{i}", "desc": "效果"} for i in range(1, 7)]},
                                        ensure_ascii=False,
                                    ),
                                }
                            ],
                        },
                        {
                            "name": "代理人技能",
                            "components": [
                                {
                                    "component_id": "agent_talent",
                                    "data": json.dumps(
                                        {"list": [{"title": "普通攻击", "icon_url": "https://ex/sk.png", "materials": None}]},
                                        ensure_ascii=False,
                                    ),
                                }
                            ],
                        },
                        {
                            "name": "职级晋升",
                            "components": [
                                {"component_id": "ascension", "data": json.dumps({"list": []})},
                            ],
                        },
                    ],
                }
            },
        }
        pending_en = {
            "retcode": 0,
            "data": {
                "page": {
                    "name": "Robin",
                    "header_img_url": "https://example.com/robin.png",
                    "modules": [
                        {
                            "name": "Breakthrough",
                            "components": [
                                {"component_id": "ascension", "data": json.dumps({"list": []})},
                            ],
                        }
                    ],
                }
            },
        }
        with (
            mock.patch("core.games.zzz.sources.http_get_json", side_effect=[pending_zh, pending_en]),
            mock.patch("core.games.zzz.sources.time.sleep"),
        ):
            pending_detail = fetch_hoyowiki_agent_detail(
                "1229",
                materials_by_ep_id=dicts["materials_by_ep_id"],
                obc_mats_by_norm=dicts["obc_mats_by_norm"],
                terms=terms,
            )
        self.assertTrue(pending_detail.get("materials_pending_upstream"))

        prydwen_robin = {
            "skillOrder": {"Order": "Special Attack, Chain Attack"},
            "character": {"name": "Robin", "rarity": "S", "element": "Ether", "style": "Defense"},
            "engineBuilds": [{"Engine": "Hailstorm Shrine", "Dupes": 1, "Percentage_top": "100.00%"}],
            "diskBuilds": [{"Set": "Branch & Blade Song", "Percentage": "100.00%", "Set_small_1": "Woodpecker Electro"}],
            "statBuilds": [{"Disk_4": "CRIT Rate%", "Disk_5": "Ether DMG%", "Disk_6": "ATK%"}],
            "teams": [{"Member_1": "robin", "Member_2": "miyabi", "Member_3": "soukaku"}],
            "analytics": {},
            "global_characters": [],
            "global_engines": [],
            "global_drive_sets": [],
        }
        robin_obc = {
            "content_id": "2293",
            "name": "知更鸟",
            "rarity_grade": "S",
            "rarity": 5,
            "element": "以太",
            "specialty": "防护",
            "faction": "未明界域",
            "icon_url": "",
        }
        dicts_with_robin = dict(dicts)
        dicts_with_robin["agents_zh_to_ep"] = {**dicts["agents_zh_to_ep"], "知更鸟": "1229"}
        with mock.patch("core.games.zzz.sources.AssetLocalizer.flush"):
            robin_json, _ = assemble_zzz_character(
                robin_obc,
                pending_detail,
                prydwen_robin,
                {},
                dicts_with_robin,
                terms,
                template_hash="h_robin",
            )
        self.assertTrue(robin_json["meta"].get("hoyowiki_materials_pending"))
        self.assertEqual(evaluate_card_quality("zzz", robin_json), [])
        self.assertTrue(get_adapter("zzz").check_guide_readiness(robin_json).ready)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "知更鸟.json"
            p.write_text(json.dumps(robin_json, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(is_zzz_char_missing_data(p, "h_robin"))

        old_no_mats = {
            "meta": {"game_id": "zzz", "hoyowiki_id": "1229"},
            "w_engines": {"items": [{"name": "霰落星殿"}]},
            "materials": {"ascension_60": [], "skill_upgrade": []},
        }
        self.assertFalse(should_preserve_existing_card(old_no_mats, robin_json, game_id="zzz"))

        old_with_mats = {
            "meta": {"game_id": "zzz", "hoyowiki_id": "1229"},
            "w_engines": {"items": [{"name": "霰落星殿"}]},
            "materials": {"ascension_60": [{"name": "丁尼", "count": 800000}], "skill_upgrade": []},
        }
        self.assertTrue(should_preserve_existing_card(old_with_mats, robin_json, game_id="zzz"))

        # 若 en-us 抓取失败，则不应误判为上游未录入材料，仍须触发 missing_materials
        with (
            mock.patch(
                "core.games.zzz.sources.http_get_json",
                side_effect=[
                    pending_zh,
                    urllib.error.URLError("en failed"),
                    urllib.error.URLError("en failed"),
                    urllib.error.URLError("en failed"),
                ],
            ),
            mock.patch("core.games.zzz.sources.time.sleep"),
        ):
            unconfirmed_detail = fetch_hoyowiki_agent_detail(
                "1229",
                materials_by_ep_id=dicts["materials_by_ep_id"],
                obc_mats_by_norm=dicts["obc_mats_by_norm"],
                terms=terms,
            )
        self.assertFalse(unconfirmed_detail.get("materials_pending_upstream"))
        with mock.patch("core.games.zzz.sources.AssetLocalizer.flush"):
            unconfirmed_json, _ = assemble_zzz_character(
                robin_obc,
                unconfirmed_detail,
                prydwen_robin,
                {},
                dicts_with_robin,
                terms,
                template_hash="h_robin",
            )
        self.assertIn("missing_materials", evaluate_card_quality("zzz", unconfirmed_json))

        # 3. Prydwen 抓取瞬态错误 / 空 HTML 重试，404 快速失败
        ok_prydwen_html = _prydwen_html_fixture()
        with (
            mock.patch(
                "core.games.zzz.sources.http_get_text",
                side_effect=[urllib.error.URLError("net"), "<html>empty</html>", ok_prydwen_html],
            ),
            mock.patch("core.games.zzz.sources.time.sleep") as mock_pry_sleep,
        ):
            parsed_pry = fetch_prydwen_character("miyabi")
            self.assertEqual(parsed_pry["character"]["slug"], "miyabi")
            self.assertEqual(mock_pry_sleep.call_count, 2)

        with (
            urllib.error.HTTPError("https://ex", 404, "Not Found", {}, io.BytesIO(b"")) as not_found,
            mock.patch("core.games.zzz.sources.http_get_text", side_effect=not_found),
            mock.patch("core.games.zzz.sources.time.sleep") as mock_404_sleep,
        ):
            with self.assertRaises(urllib.error.HTTPError):
                fetch_prydwen_character("missing")
            self.assertEqual(mock_404_sleep.call_count, 0)

    def test_zzz_same_portrait_dedup_trim_and_template_layout(self) -> None:
        from PIL import Image, ImageDraw

        # 1. assemble_zzz_character 当 portrait_url == portrait_stand_url 时置 show_bg_splash=False
        obc = parse_obc_catalog(_obc_fixture())
        dicts = build_en_zh_dictionaries(
            {
                "agents": {"en": [], "zh": []},
                "w_engines": {"en": [], "zh": []},
                "drive_discs": {"en": [], "zh": []},
                "bangboos": {"en": [], "zh": []},
                "materials": {"en": [], "zh": []},
            },
            obc,
            load_i18n_terms(),
        )
        same_detail = {
            "name": "星见雅",
            "portrait_url": "https://example.com/same.png",
            "portrait_stand_url": "https://example.com/same.png",
            "ascension_materials": [{"name": "丁尼", "count": 100}],
            "skill_materials": [{"name": "丁尼", "count": 100}],
        }
        card_json, _ = assemble_zzz_character(
            obc["agents"][0],
            same_detail,
            _prydwen_rsc_payload() if "_prydwen_rsc_payload" in globals() else {},
            {},
            dicts,
            load_i18n_terms(),
            template_hash="h_zzz_same",
        )
        self.assertIs(card_json["character"]["show_bg_splash"], False)

        # 2. 存量同图经连续两次 prepare_render_context 后仍稳定置 show_bg_splash=False 且 stand.png 被裁剪
        zzz = get_adapter("zzz")
        env = create_jinja_env(TEMPLATES_DIR)
        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("zzz")
            gp.ensure_dirs()
            p_path = gp.assets_dir / "chars" / "星见雅" / "portrait.png"
            s_path = gp.assets_dir / "chars" / "星见雅" / "stand.png"
            p_path.parent.mkdir(parents=True, exist_ok=True)
            canvas = Image.new("RGBA", (1200, 1200), (0, 0, 0, 0))
            ImageDraw.Draw(canvas).rectangle([350, 100, 850, 1199], fill=(80, 200, 240, 255))
            canvas.save(p_path, format="PNG")
            canvas.save(s_path, format="PNG")

            for _ in range(2):
                ctx = {
                    "character": {
                        "name": "星见雅",
                        "en_name": "MIYABI",
                        "element": "烈霜",
                        "element_key": "frost",
                        "rarity_grade": "S",
                        "portrait_local": p_path.resolve().as_uri(),
                        "portrait_stand_local": s_path.resolve().as_uri(),
                        "role_tags": [],
                        "mindscapes": [],
                        "title": "代理人",
                    },
                    "w_engines": {"items": []},
                    "skills": {"priority": []},
                    "graduation_stats": {"items": []},
                    "drive_discs": {"four_pc": [], "two_pc": [], "main_stats": [], "sub_stats": []},
                    "bangboos": {"items": []},
                    "teams": {"items": []},
                    "materials": {},
                    "meta": {"updated_at": "2026-12-08"},
                }
                zzz.prepare_render_context(ctx, game_paths=gp)
                self.assertIs(ctx["character"].get("show_bg_splash"), False)
                with Image.open(s_path) as sim:
                    self.assertLess(sim.size[0], 1200)
                rendered = env.get_template("card_zzz.html").render(**ctx)
                self.assertNotIn('<img class="hero-bg-splash"', rendered)
                self.assertIn('<img class="hero-stand"', rendered)
                self.assertIn("object-position: center bottom;", rendered)


if __name__ == "__main__":
    unittest.main()
