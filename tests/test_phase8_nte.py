"""Phase 8 《异环》(`nte`) 适配器与零 Token 管线离线单元测试（不依赖 AstrBot、不撞网）。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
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
from core.dict_cache import trim_portrait_file_if_needed
from core.games.nte.sources import (
    assemble_nte_character,
    build_nte_dictionaries,
    fetch_bwiki_dictionaries,
    fetch_prydwen_nte_character,
    load_i18n_terms,
    merge_prydwen_catalog_entries,
    parse_bwiki_arcs_index,
    parse_bwiki_cartridge_index,
    parse_bwiki_cartridge_pages,
    parse_bwiki_char_images,
    parse_bwiki_char_index,
    parse_bwiki_char_revisions,
    parse_bwiki_char_wikitext,
    parse_gamekee_cartridge_detail,
    parse_gamekee_char_detail,
    parse_gamekee_entry_index,
    parse_prydwen_nte_arcs,
    parse_prydwen_nte_catalog,
    parse_prydwen_nte_rsc,
    translate_console_spec,
    translate_stat_expr,
    translate_team_name,
    trim_transparent_image,
)
from core.paths import TEMPLATES_DIR, RuntimePaths
from core.quality import evaluate_card_quality


def _bwiki_revisions_fixture() -> dict:
    return {
        "query": {
            "pages": {
                "6963": {
                    "pageid": 6963,
                    "ns": 0,
                    "title": "娜娜莉",
                    "revisions": [{"revid": 8986, "timestamp": "2026-06-15T10:00:00Z"}],
                },
                "7107": {
                    "pageid": 7107,
                    "ns": 0,
                    "title": "异能者·零",
                    "revisions": [{"revid": 8990, "timestamp": "2026-06-16T10:00:00Z"}],
                },
                "7249": {
                    "pageid": 7249,
                    "ns": 10,
                    "title": "模板:测试废弃",
                    "revisions": [{"revid": 9248, "timestamp": "2026-06-20T10:00:00Z"}],
                },
                "6960": {
                    "pageid": 6960,
                    "ns": 0,
                    "title": "创建角色图鉴",
                    "revisions": [{"revid": 9159, "timestamp": "2026-06-20T10:00:00Z"}],
                },
                "7195": {
                    "pageid": 7195,
                    "ns": 0,
                    "title": "预设:角色图鉴-五星",
                    "revisions": [{"revid": 9073, "timestamp": "2026-06-20T10:00:00Z"}],
                },
            }
        }
    }


def _bwiki_char_index_html_fixture() -> str:
    return (
        '<table>'
        '<tr class="divsort" data-param1="S" data-param2="输出" data-param3="灵">'
        '<td><a href="/yh/娜娜莉" title="娜娜莉"><img alt="角色-头像-娜娜莉.png" src="https://example.com/nanally.png" /></a></td>'
        '<td>娜娜莉</td><td></td><td></td><td>输出</td><td>主力输出，追加攻击</td>'
        '</tr>'
        '<tr class="divsort" data-param1="S" data-param2="输出" data-param3="光">'
        '<td><a href="/yh/异能者·零" title="异能者·零"><img alt="角色-头像-零.png" src="https://example.com/zero.png" /></a></td>'
        '<td>异能者·零</td><td></td><td></td><td>输出</td><td>即瞬环合，爆发输出</td>'
        '</tr>'
        '</table>'
    )


def _bwiki_arcs_html_fixture() -> str:
    return (
        '<table>'
        '<tr class="divsort" data-param1="S" data-param2="等离子">'
        '<td><img src="https://example.com/arc_ready.png" /><a title="预备备">预备备</a></td>'
        '<td>S</td><td>「预备」</td><td>攻击力提高15.00%。释放「变轨技能」使普通攻击伤害提升。</td>'
        '</tr>'
        '<tr class="divsort" data-param1="S" data-param2="液态">'
        '<td><img src="https://example.com/arc_fleet.png" /><a title="极速之棉">文件:极速之棉.png 极速之棉</a></td>'
        '<td>S</td><td>「疾行」</td><td>每1秒获得5.00%攻击力提升。</td>'
        '</tr>'
        '<tr class="divsort" data-param1="S" data-param2="固态">'
        '<td><img src="https://example.com/arc_echo.png" /><a title="静候彩铃">静候彩铃</a></td>'
        '<td>S</td><td>「信号」</td><td>光属性伤害提高20.00%。</td>'
        '</tr>'
        '</table>'
    )


def _bwiki_cartridges_fixtures() -> tuple[str, dict]:
    index_html = (
        '<table>'
        '<tr><td></td><td><a title="森林萤火之心">森林萤火之心</a></td><td></td><td>灵</td><td>生命/卡带</td></tr>'
        '<tr><td></td><td><a title="恶魔之血：魂伤">恶魔之血：魂伤</a></td><td></td><td>魂</td><td>灵泉/卡带</td></tr>'
        '<tr><td></td><td><a title="迪亚波罗斯">迪亚波罗斯</a></td><td></td><td>暗</td><td>混沌/卡带</td></tr>'
        '</table>'
    )
    pages_payload = {
        "query": {
            "pages": {
                "1": {
                    "title": "森林萤火之心",
                    "revisions": [
                        {
                            "*": "{{#set:\n|卡带名 = 森林萤火之心\n|TAG = Fireflies and the Forest\n"
                            "|描述 = 2件套效果<br>灵属性伤害提高10%<br><br>"
                            "4件套效果<br>附近敌人受到灵属性伤害时暴击伤害提高8%。\n}}"
                        }
                    ],
                },
                "2": {
                    "title": "恶魔之血：魂伤",
                    "revisions": [
                        {
                            "*": "{{#set:\n|卡带名 = 恶魔之血：魂伤\n|TAG = Devil's Blood: Curse\n"
                            "|描述 = 2件套效果<br>魂属性伤害提高10%<br><br>"
                            "4件套效果<br>攻击处于Nova或Stain状态的敌人时伤害提高36%。\n}}"
                        }
                    ],
                },
                "3": {
                    "title": "迪亚波罗斯",
                    "revisions": [{"*": "{{#set:\n|卡带名 = 迪亚波罗斯\n|TAG = {{{TAG|}}}\n|描述 = {{{描述|}}}\n}}"}],
                },
            }
        }
    }
    return index_html, pages_payload


def _bwiki_nanally_wt_fixture() -> str:
    return """{{角色图鉴
|姓名=娜娜莉
|名称=娜娜莉
|稀有度=S
|属性=灵
|类型=输出
|弧盘适配=等离子
|战斗类型=主力输出，追加攻击
|最高生命=145784
|最高攻击=8424
|最高物理防御=3112
|最高法术防御=2954
|人物故事=娜娜莉，桥间地的街头一霸，柯林斯家族的一代目大人。
|奥义1=柯林斯·终极术
|战技1=柯林斯·嗷呜术
|普攻1=柯林斯秘传技法
|特性1=天降正义
|特性1效果=队伍中任意角色每对敌人造成1次异能环合伤害，额外施加1次联袂邀击。
}}"""


def _gamekee_entry_fixture() -> dict:
    return {
        "code": 0,
        "data": {
            "entry_list": [
                {
                    "name": "角色图鉴",
                    "child": [
                        {
                            "name": "自机角色",
                            "child": [
                                {"name": "娜娜莉", "content_id": 663890},
                                {"name": "零（女主）", "content_id": 642222},
                            ],
                        }
                    ],
                },
                {
                    "name": "空幕图鉴",
                    "child": [
                        {
                            "name": "「卡带」",
                            "child": [
                                {"name": "「迪亚波罗斯」", "content_id": 663930},
                            ],
                        }
                    ],
                },
            ]
        },
    }


def _gamekee_nanally_detail_fixture() -> dict:
    blocks = [
        {
            "type": "skill-info",
            "data": {
                "title": [{"text": "常规技能"}],
                "skillList": [
                    {"name": [{"text": "柯林斯秘传技法 A-「普通攻击」"}]},
                    {"name": [{"text": "柯林斯·嗷呜术 E-「变轨攻击」"}]},
                    {"name": [{"text": "柯林斯·终极术 Q-「极轨终结」"}]},
                    {"name": [{"text": "天降正义 QTE"}]},
                ],
            },
        },
        {
            "type": "skill-info",
            "data": {
                "title": [{"text": "觉醒效果"}],
                "skillList": [
                    {"name": [{"text": f"觉醒名{i}"}], "desc": [{"text": f"觉醒第{i}阶中文效果描述。"}]}
                    for i in range(1, 7)
                ],
            },
        },
        {
            "type": "skill-info",
            "data": {
                "title": [{"text": "共鸣效果"}],
                "skillList": [
                    {"name": [{"text": "柯林斯秘辛·上"}], "desc": [{"text": "普通攻击与变轨技能等级+1。"}]},
                    {"name": [{"text": "柯林斯秘辛·下"}], "desc": [{"text": "副手远距离伤害提升15%。"}]},
                ],
            },
        },
    ]
    return {"code": 0, "data": {"content_json": json.dumps(blocks, ensure_ascii=False)}}


def _prydwen_nte_html_fixture(*, slug: str = "nanally", is_upcoming: bool = False) -> str:
    global_obj = {
        "characters": [
            {"slug": "nanally", "name": "Nanally", "element": "Anima", "role": "Damage", "is_upcoming": False},
            {"slug": "jiuyuan", "name": "Jiuyuan", "element": "Anima", "role": "Damage", "is_upcoming": False},
            {"slug": "zero", "name": "Zero", "element": "Cosmos", "role": "Damage", "is_upcoming": False},
            {"slug": "hotori", "name": "Hotori", "element": "Cosmos", "role": "Buff", "is_upcoming": False},
            {"slug": "elyms", "name": "Elyms", "element": "Cosmos", "role": "Damage", "is_upcoming": False},
            {"slug": "exe", "name": "Exe", "element": "Chaos", "role": "Damage", "is_upcoming": False},
            {"slug": "ellie", "name": "Ellie", "element": "Incantation", "role": "Unknown", "is_upcoming": True},
        ],
        "arcs": [
            {"id": 11, "name": "Ready-Ready", "rarity": "S", "class": "Plasma", "atk": 570, "special": "CRIT Rate", "stat_val": 24},
            {"id": 52, "name": "Echoes on Hold", "rarity": "S", "class": "Solid", "atk": 570, "special": "CRIT Rate", "stat_val": 24},
            {"id": 53, "name": "Dotted Horizon", "rarity": "S", "class": "Plasma", "atk": 570, "special": "CRIT DMG", "stat_val": 48},
        ],
        "sets": [
            {"id": 4, "name": "Fireflies and the Forest"},
            {"id": 3, "name": "Diabolos"},
        ],
        "modules": [],
        "effects": [],
        "esperCycles": [],
        "esperCyclePassives": [],
        "tierRatings": [],
    }
    if slug == "nanally":
        char_obj = {
            "slug": "nanally",
            "name": "Nanally",
            "rarity": "S",
            "element": "Anima",
            "role": "Damage",
            "arcCompatibility": "Plasma",
            "release_patch": "1.0",
            "is_upcoming": is_upcoming,
            "fullImage": "https://cdn.prydwen.gg/images/nte/characters/nanally_full.webp",
            "thumbnailUrl": "https://cdn.prydwen.gg/images/nte/characters/nanally_small.webp",
            "endgame_stats": "<ul><li>HP: <b>20,000+</b></li><li>ATK: <b>2200+</b></li><li>Crit Rate: <b>85%+</b></li><li>Anima DMG: <b>47.5%+</b></li></ul>",
            "console": {
                "name": "Type II Specialization",
                "type": "2",
                "effect": "Increases CRIT Rate by <b>6%</b> for each Type II Module equipped.",
            },
        }
        bundle = {
            "character": char_obj,
            "ratings": [{"category": "DPS", "tags": ["Blossom", "Follow-up"]}],
            "arcRecs": [
                {"arc": "Ready-Ready", "dupes": "1", "percentage": "100", "comment": "English arc comment"},
                {"arc": "Fluff of Fleetness", "dupes": "1", "percentage": "94.3", "comment": "English alt comment"},
            ],
            "setRecs": [
                {"set": "Fireflies and the Forest", "percentage": "100", "comment": "English set comment"},
            ],
            "statsRecs": [
                {"console_main": "Anima DMG % > Crit DMG > ATK % > Crit Rate", "subs_priority": "Crit Rate > Crit DMG > ATK %"},
            ],
            "skillPriority": [{"priority": "Basic = Ult > Skill > Support\nPassive 1 = Passive 2"}],
            "teams": [
                {
                    "name": "Blossom Team",
                    "slot_1": "nanally",
                    "slot_2": "jiuyuan",
                    "slot_3": "zero",
                    "slot_4": "hotori, elyms",
                    "comment": "English team writeup should never leak!",
                }
            ],
            "synergies": [],
            "dupeCalcs": {"dupe_a1": "5.57", "dupe_a1_solo": "31.9", "dupe_a3": "16.4", "dupe_a5": "14.2"},
        }
    else:
        char_obj = {
            "slug": "exe",
            "name": "Exe",
            "rarity": "S",
            "element": "Chaos",
            "role": "Damage",
            "arcCompatibility": "Plasma",
            "release_patch": "1.5",
            "is_upcoming": False,
            "fullImage": "$undefined",
            "endgame_stats": "$undefined",
            "console": {
                "name": "Type III Specialization",
                "type": "3",
                "effect": "Increases Chaos DMG Bonus by 10% for each Type III Module equipped.",
            },
        }
        bundle = {
            "character": char_obj,
            "ratings": [{"category": "DPS", "tags": ["Summon"]}],
            "arcRecs": [{"arc": "Dotted Horizon", "dupes": "1", "percentage": "100"}],
            "setRecs": [{"set": "Diabolos", "percentage": "100"}],
            "statsRecs": [{"console_main": "Chaos DMG % > Crit Rate > ATK %", "subs_priority": "Crit DMG > Crit Rate"}],
            "skillPriority": [{"priority": "Ult > Skill > Basic > Support"}],
            "teams": [],
            "synergies": [{"synergy": "nanally"}, {"synergy": "zero"}, {"synergy": "hotori"}],
            "dupeCalcs": "$undefined",
        }

    rsc_payload = (
        f"1e:{json.dumps([0, 1, 2, global_obj], ensure_ascii=False)}\n"
        f"84:{json.dumps([0, 1, 2, bundle], ensure_ascii=False)}\n"
    )
    return (
        '<html><body>'
        '<a href="/neverness-to-everness/characters/nanally">Nanally</a>'
        '<a href="/neverness-to-everness/characters/exe">Exe</a>'
        f"<script>self.__next_f.push([1,{json.dumps(rsc_payload)}])</script>"
        "</body></html>"
    )


class TestPhase8Nte(unittest.TestCase):
    def test_adapter_discovery_and_aliases(self) -> None:
        adapters = discover_adapters(refresh=True)
        gids = [a.game_id for a in adapters]
        self.assertEqual(gids, ["wuthering_waves", "zzz", "endfield", "nte", "genshin", "hsr"])

        for tok in ("异环", "yh", "YH", "nte", "NTE", "yihuan", "neverness"):
            self.assertEqual(resolve_game_id(tok, adapters=adapters), "nte")

        nte = get_adapter("异环")
        self.assertEqual(nte.template_name, "card_nte.html")

        multi_resolver = MultiGameAliasResolver.from_adapters(adapters)
        self.assertEqual(multi_resolver.resolve_name("nte", "猫猫"), "娜娜莉")
        self.assertEqual(multi_resolver.resolve_name("nte", "女主"), "异能者·零")
        self.assertEqual(multi_resolver.resolve_name("nte", "明音"), "明音凛")
        # 作用域隔离：其他游戏别名不污染异环
        self.assertEqual(multi_resolver.resolve_name("nte", "鲨鱼妹"), "鲨鱼妹")

    def test_bwiki_and_gamekee_parsers(self) -> None:
        revs = parse_bwiki_char_revisions(_bwiki_revisions_fixture())
        self.assertIn("娜娜莉", revs)
        self.assertIn("异能者·零", revs)
        self.assertNotIn("模板:测试废弃", revs)
        self.assertNotIn("创建角色图鉴", revs)
        self.assertNotIn("预设:角色图鉴-五星", revs)

        idx_chars = parse_bwiki_char_index(_bwiki_char_index_html_fixture())
        self.assertEqual(len(idx_chars), 2)
        self.assertEqual(idx_chars[0]["element"], "灵")

        arcs = parse_bwiki_arcs_index(_bwiki_arcs_html_fixture())
        self.assertEqual([a["name"] for a in arcs], ["预备备", "极速之棉", "静候彩铃"])

        cart_html, cart_pages = _bwiki_cartridges_fixtures()
        cart_idx = parse_bwiki_cartridge_index(cart_html)
        self.assertEqual(len(cart_idx), 3)
        parsed_pages = parse_bwiki_cartridge_pages(cart_pages)
        self.assertEqual(parsed_pages["森林萤火之心"]["tag"], "Fireflies and the Forest")
        self.assertIn("黯星或侵染", parsed_pages["恶魔之血：魂伤"]["four_pc"])
        self.assertEqual(parsed_pages["迪亚波罗斯"]["two_pc"], "")

        wt = parse_bwiki_char_wikitext(_bwiki_nanally_wt_fixture())
        self.assertEqual(wt["name"], "娜娜莉")
        self.assertEqual(wt["arc_compat"], "等离子")
        self.assertEqual(wt["skills_by_slot"]["Ultimate"], "柯林斯·终极术")
        self.assertIn("联袂邀击", wt["trait_summary"])

        imgs = parse_bwiki_char_images('<img alt="娜娜莉立绘.jpg" src="https://example.com/nana.jpg" />', "娜娜莉")
        self.assertEqual(imgs["portrait_url"], "https://example.com/nana.jpg")

        gk_idx = parse_gamekee_entry_index(_gamekee_entry_fixture())
        self.assertEqual(gk_idx["chars_by_name"]["娜娜莉"], 663890)
        self.assertEqual(gk_idx["chars_by_name"]["异能者·零"], 642222)
        self.assertEqual(gk_idx["cartridges_by_name"]["迪亚波罗斯"], 663930)

        gk_char = parse_gamekee_char_detail(_gamekee_nanally_detail_fixture())
        self.assertEqual(len(gk_char["awakenings"]), 6)
        self.assertEqual(len(gk_char["resonances"]), 2)
        self.assertEqual(gk_char["skills"]["Basic Attack"]["name"], "柯林斯秘传技法")

        gk_cart = parse_gamekee_cartridge_detail(
            {
                "code": 0,
                "data": {
                    "content_json": json.dumps(
                        [{"type": "paragraph", "children": [{"text": "2件：暗系伤害提高10% 4件：无视敌方15%防御力。"}]}],
                        ensure_ascii=False,
                    )
                },
            }
        )
        self.assertIn("暗系伤害提高10%", gk_cart["two_pc"])

    def test_prydwen_rsc_translation_assembly_and_render(self) -> None:
        terms = load_i18n_terms()
        html = _prydwen_nte_html_fixture(slug="nanally")
        prydwen_chars = parse_prydwen_nte_catalog(html)
        self.assertEqual(len(prydwen_chars), 7)

        # 过滤 is_upcoming=True（Ellie），仅合入已实装的 Prydwen-only 角色
        merged = merge_prydwen_catalog_entries(
            [{"entry_id": "6963", "name": "娜娜莉", "rarity": 5}],
            prydwen_chars,
            terms,
        )
        merged_names = [x["name"] for x in merged]
        self.assertIn("Exe", merged_names)
        self.assertIn("曳尔沐", merged_names)
        self.assertNotIn("艾莉", merged_names)
        self.assertNotIn("绘莉", merged_names)

        self.assertEqual(translate_stat_expr("Anima DMG % > Crit DMG > ATK %", terms), "灵系伤害% > 暴击伤害 > 攻击力%")
        self.assertEqual(translate_team_name("Blossom Team", "灵", terms), "创生队")
        cspec = translate_console_spec(
            {"name": "Type II Specialization", "effect": "Increases CRIT Rate by 6% for each Type II Module equipped."},
            terms,
        )
        self.assertEqual(cspec["title"], "Ⅱ型驱动特化")
        self.assertIn("暴击率提升 6%", cspec["effect"])

        prydwen_data = parse_prydwen_nte_rsc(html)
        arcs_idx = parse_bwiki_arcs_index(_bwiki_arcs_html_fixture())
        cart_html, cart_pages = _bwiki_cartridges_fixtures()
        carts_idx = {
            r["name"]: {**r, **parse_bwiki_cartridge_pages(cart_pages).get(r["name"], {})}
            for r in parse_bwiki_cartridge_index(cart_html)
        }
        dicts = build_nte_dictionaries(merged, arcs_idx, carts_idx, prydwen_arcs=prydwen_data["global_arcs"], terms=terms)

        bw_detail = parse_bwiki_char_wikitext(_bwiki_nanally_wt_fixture())
        gk_detail = parse_gamekee_char_detail(_gamekee_nanally_detail_fixture())

        card_json, kb_md = assemble_nte_character(
            {"entry_id": "6963", "name": "娜娜莉", "rarity": 5, "rarity_grade": "S"},
            bw_detail,
            gk_detail,
            prydwen_data,
            dicts,
            terms,
            template_hash="hash_nte",
        )

        nte = get_adapter("nte")
        self.assertTrue(nte.check_guide_readiness(card_json).ready)
        self.assertEqual(card_json["meta"]["quality_issues"], [])
        self.assertFalse(card_json["meta"]["degraded"])
        self.assertEqual(card_json["arcs"]["items"][0]["name"], "预备备")
        self.assertEqual(card_json["arcs"]["items"][1]["name"], "极速之绵")
        self.assertEqual(card_json["cartridges"]["sets"][0]["name"], "森林萤火之心")
        self.assertEqual(card_json["teams"]["items"][0]["tag"], "创生队")
        self.assertNotIn("English", json.dumps(card_json, ensure_ascii=False))
        self.assertIn("预备备", kb_md)

        # Layer C overrides
        with tempfile.TemporaryDirectory() as tmp:
            ov = Path(tmp)
            (ov / "nte").mkdir()
            (ov / "nte" / "娜娜莉.json").write_text(
                json.dumps({"character": {"role_comment": "异环精校简评"}}),
                encoding="utf-8",
            )
            overridden = apply_char_overrides(card_json, "nte", "娜娜莉", runtime_overrides_dir=ov)
            self.assertEqual(overridden["character"]["role_comment"], "异环精校简评")

        # 模板渲染校验
        env = create_jinja_env(TEMPLATES_DIR)
        rendered = env.get_template("card_nte.html").render(**card_json)
        self.assertIn("娜娜莉", rendered)
        self.assertIn("S级", rendered)
        self.assertIn("灵系", rendered)
        self.assertIn("预备备", rendered)
        self.assertIn("森林萤火之心", rendered)
        self.assertNotIn('<img class="hero-bg-splash"', rendered)
        self.assertIn("hero-stand", rendered)
        self.assertIn("object-position: center bottom;", rendered)
        self.assertNotIn("CRIT Rate", rendered)
        self.assertTrue(get_template_hash(TEMPLATES_DIR / "card_nte.html"))

    def test_prydwen_only_exe_no_english_leak_and_undef_safe(self) -> None:
        terms = load_i18n_terms()
        html = _prydwen_nte_html_fixture(slug="exe")
        prydwen_data = parse_prydwen_nte_rsc(html)
        self.assertEqual(prydwen_data["dupeCalcs"], {})

        arcs_idx = parse_bwiki_arcs_index(_bwiki_arcs_html_fixture())
        cart_html, cart_pages = _bwiki_cartridges_fixtures()
        carts_idx = {
            r["name"]: {**r, **parse_bwiki_cartridge_pages(cart_pages).get(r["name"], {})}
            for r in parse_bwiki_cartridge_index(cart_html)
        }
        dicts = build_nte_dictionaries(
            [{"entry_id": "prydwen:exe", "name": "Exe", "prydwen_slug": "exe"}],
            arcs_idx,
            carts_idx,
            prydwen_arcs=prydwen_data["global_arcs"],
            terms=terms,
        )

        card_json, _ = assemble_nte_character(
            {"entry_id": "prydwen:exe", "name": "Exe", "prydwen_slug": "exe", "rarity": 0},
            {},
            {},
            prydwen_data,
            dicts,
            terms,
            template_hash="hash_exe",
        )
        nte = get_adapter("nte")
        self.assertTrue(nte.check_guide_readiness(card_json).ready)
        self.assertEqual(evaluate_card_quality("nte", card_json), [])
        self.assertEqual(card_json["arcs"]["items"][0]["name"], "虚线彼方")
        self.assertEqual(card_json["cartridges"]["sets"][0]["name"], "迪亚波罗斯")
        self.assertIn("暗属性伤害提高10%", card_json["cartridges"]["sets"][0]["two_pc"])

    def test_bwiki_dict_cache_fail_fast_and_empty_probe_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache" / "bwiki_dicts.json"
            arcs_fix = parse_bwiki_arcs_index(_bwiki_arcs_html_fixture())
            cart_html, cart_pages = _bwiki_cartridges_fixtures()
            carts_fix = {
                r["name"]: {**r, **parse_bwiki_cartridge_pages(cart_pages).get(r["name"], {})}
                for r in parse_bwiki_cartridge_index(cart_html)
            }

            with (
                mock.patch("core.games.nte.sources.fetch_bwiki_arcs_index", return_value=arcs_fix),
                mock.patch("core.games.nte.sources.fetch_bwiki_cartridges_index", return_value=carts_fix),
            ):
                a1, c1 = fetch_bwiki_dictionaries(cache_path=cache_path)
            self.assertEqual(len(a1), 3)
            self.assertIn("迪亚波罗斯", c1)

            with (
                mock.patch("core.games.nte.sources.fetch_bwiki_arcs_index", side_effect=RuntimeError("567")),
                mock.patch("core.games.nte.sources.fetch_bwiki_cartridges_index", side_effect=RuntimeError("567")),
            ):
                a2, c2 = fetch_bwiki_dictionaries(cache_path=cache_path)
            self.assertEqual(len(a2), 3)
            self.assertIn("森林萤火之心", c2)

            with (
                mock.patch("core.games.nte.sources.fetch_bwiki_arcs_index", side_effect=RuntimeError("567")),
                mock.patch("core.games.nte.sources.fetch_bwiki_cartridges_index", side_effect=RuntimeError("567")),
            ):
                with self.assertRaises(RuntimeError):
                    fetch_bwiki_dictionaries(cache_path=Path(tmp) / "missing.json")

        nte = get_adapter("nte")
        with (
            mock.patch("core.games.nte.adapter.fetch_bwiki_catalog", return_value=[]),
            mock.patch("core.games.nte.adapter.fetch_prydwen_nte_catalog") as mock_prydwen,
        ):
            with self.assertRaises(RuntimeError):
                nte.probe_catalog()
            mock_prydwen.assert_not_called()

    def test_cli_nte_arguments_and_arcs_parser(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["--game", "异环", "--probe"])
        self.assertEqual(args.game, "异环")
        self.assertTrue(args.probe)

        arcs_html = _prydwen_nte_html_fixture(slug="nanally")
        parsed_arcs = parse_prydwen_nte_arcs(arcs_html)
        self.assertEqual(len(parsed_arcs), 0)  # global_arcs in bundle is nested under dict, /arcs has top-level list
        arcs_page_payload = "1a:" + json.dumps(
            [{"id": 11, "name": "Ready-Ready", "rarity": "S", "class": "Plasma", "atk": 570, "special": "CRIT Rate", "stat_val": 24}] * 10
        )
        arcs_page_html = f"<script>self.__next_f.push([1,{json.dumps(arcs_page_payload)}])</script>"
        self.assertEqual(len(parse_prydwen_nte_arcs(arcs_page_html)), 10)

    def test_prydwen_nte_character_retry_and_404_fail_fast(self) -> None:
        ok_html = _prydwen_nte_html_fixture(slug="nanally")
        with (
            urllib.error.HTTPError("https://ex", 503, "Service Unavailable", {}, io.BytesIO(b"")) as transient,
            mock.patch(
                "core.games.nte.sources.http_get_text",
                side_effect=[
                    urllib.error.URLError("transient"),
                    transient,
                    "<html><body>empty</body></html>",
                    ok_html,
                ],
            ),
            mock.patch("core.games.nte.sources.time.sleep") as mock_sleep,
        ):
            parsed = fetch_prydwen_nte_character("nanally")
            self.assertEqual(parsed["character"]["slug"], "nanally")
            self.assertEqual(mock_sleep.call_count, 3)

        with (
            urllib.error.HTTPError("https://ex", 404, "Not Found", {}, io.BytesIO(b"")) as missing,
            mock.patch("core.games.nte.sources.http_get_text", side_effect=missing),
            mock.patch("core.games.nte.sources.time.sleep") as mock_404_sleep,
        ):
            with self.assertRaises(urllib.error.HTTPError):
                fetch_prydwen_nte_character("missing")
            self.assertEqual(mock_404_sleep.call_count, 0)

    def test_portrait_trim_and_prepare_render_context(self) -> None:
        from PIL import Image, ImageDraw

        # 1. RGBA 2048x2048 模拟大留白立绘 + 抗锯齿低 alpha 噪点 + 贴底裁剪
        canvas = Image.new("RGBA", (2048, 2048), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([600, 300, 1400, 2047], fill=(200, 120, 255, 255))
        # 低 alpha 噪点应被阈值过滤
        canvas.putpixel((50, 50), (255, 255, 255, 4))
        trimmed = trim_transparent_image(canvas)
        self.assertEqual(trimmed.size, (805, 1750))  # 598..1403 x 298..2048（底部贴边保持 2048）

        # 2. 不透明 RGB 与全透明图应原样返回
        rgb = Image.new("RGB", (512, 512), (20, 30, 40))
        self.assertEqual(trim_transparent_image(rgb).size, (512, 512))
        empty_rgba = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        self.assertEqual(trim_transparent_image(empty_rgba).size, (512, 512))

        # 3. trim_portrait_file_if_needed 原子裁剪与幂等性 + prepare_render_context URI 解析
        with tempfile.TemporaryDirectory() as tmp:
            rp = RuntimePaths.from_data_dir(tmp)
            gp = rp.for_game("nte")
            gp.ensure_dirs()
            p_path = gp.assets_dir / "chars" / "娜娜莉" / "portrait.png"
            p_path.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(p_path, format="PNG")

            outside = Path(tmp) / "outside" / "portrait.png"
            outside.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(outside, format="PNG")

            nte = get_adapter("nte")
            # 目录外文件不处理
            nte.prepare_render_context({"character": {"portrait_local": outside.resolve().as_uri()}}, game_paths=gp)
            with Image.open(outside) as out_im:
                self.assertEqual(out_im.size, (2048, 2048))

            # 目录内 file:// 中文路径原地裁剪，再次调用幂等返回 False
            nte.prepare_render_context({"character": {"portrait_local": p_path.resolve().as_uri()}}, game_paths=gp)
            with Image.open(p_path) as trimmed_im:
                self.assertEqual(trimmed_im.size, (805, 1750))
            self.assertFalse(trim_portrait_file_if_needed(p_path))

        # 4. 有 portrait_local 时渲染 card_nte.html 也不输出背景重影 img，仅输出前景 hero-stand
        env = create_jinja_env(TEMPLATES_DIR)
        rendered = env.get_template("card_nte.html").render(
            character={
                "name": "测试角色",
                "en_name": "TEST",
                "element": "光",
                "element_key": "cosmos",
                "rarity_grade": "S",
                "portrait_local": "assets/chars/test/portrait.png",
                "role_tags": [],
                "awakenings": [],
                "title": "测试",
            },
            arcs={"items": []},
            skills={"items": []},
            graduation_stats={"items": []},
            cartridges={"sets": [], "main_stats": [], "sub_stats": []},
            teams={"items": []},
            materials={},
            meta={"updated_at": "2026-12-08"},
        )
        self.assertNotIn('<img class="hero-bg-splash"', rendered)
        self.assertIn('<img class="hero-stand"', rendered)


if __name__ == "__main__":
    unittest.main()
