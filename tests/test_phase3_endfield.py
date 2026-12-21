"""Phase 3 《明日方舟：终末地》(`endfield`) 适配器与零 Token 管线离线单元测试（不依赖 AstrBot、不撞网）。"""

from __future__ import annotations

import json
import tempfile
import unittest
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
from core.games.endfield.sources import (
    _resolve_weapon_zh,
    assemble_endfield_character,
    build_endfield_dictionaries,
    build_endfield_kb_markdown,
    clean_wikitext_markup,
    fetch_bwiki_dictionaries,
    load_i18n_terms,
    merge_prydwen_catalog_entries,
    parse_bwiki_gear_index,
    parse_bwiki_operator_images,
    parse_bwiki_operator_index,
    parse_bwiki_operator_revisions,
    parse_bwiki_operator_wikitext,
    parse_bwiki_weapons_index,
    parse_prydwen_endfield_rsc,
    parse_prydwen_endfield_slugs,
    translate_stat_expr,
)
from core.quality import evaluate_card_quality
from core.paths import TEMPLATES_DIR, RuntimePaths


def _bwiki_revisions_fixture() -> dict:
    return {
        "query": {
            "pages": {
                "301": {
                    "pageid": 301,
                    "title": "佩丽卡",
                    "revisions": [{"revid": 6012, "timestamp": "2026-06-15T10:00:00Z"}],
                },
                "302": {
                    "pageid": 302,
                    "title": "莱万汀",
                    "revisions": [{"revid": 6020, "timestamp": "2026-06-20T12:00:00Z"}],
                },
                "303": {
                    "pageid": 303,
                    "title": "管理员",
                    "revisions": [{"revid": 6030, "timestamp": "2026-06-21T08:00:00Z"}],
                },
            }
        }
    }


def _bwiki_op_index_html_fixture() -> str:
    return (
        '<div class="zmd-icon divsort" data-param1="5星" data-param2="术师" data-param3="电磁" '
        'data-param4="电磁附着、导电" data-param5="终末地工业" data-param11="施术单元" '
        'data-param12="智识" data-param13="意志">'
        '<a href="/zmd/佩丽卡" title="佩丽卡"><img alt="佩丽卡头像.png" src="https://example.com/perlica.png" /></a>'
        '<span><img alt="术师.png" src="https://example.com/cls_1x.png" srcset="https://example.com/cls_2x.png 2x" /></span></div>'
        '<div class="zmd-icon divsort" data-param1="6星" data-param2="突击" data-param3="灼热" '
        'data-param4="燃烧、爆发" data-param5="罗德岛" data-param11="单手剑" '
        'data-param12="智识" data-param13="力量">'
        '<a href="/zmd/莱万汀" title="莱万汀"><img alt="莱万汀头像.png" src="https://example.com/laevatain.png" /></a></div>'
    )


def _bwiki_weapons_html_fixture() -> str:
    return (
        '<table>'
        '<tr class="divsort" data-param1="橙色">'
        '<td><img src="https://example.com/wp_forge.png" /></td>'
        '<td><a title="熔铸火焰">熔铸火焰</a></td>'
        '<td><span>6星</span></td>'
        '<td>单手剑</td>'
        '<td>智识提升·大</td>'
        '<td>攻击提升·大</td>'
        '<td>夜幕·嘶鸣烈火</td>'
        '</tr>'
        '<tr class="other" data-param1="紫色">'
        '<td><img src="https://example.com/wp_stanza.png" /></td>'
        '<td><a title="悼亡诗">悼亡诗</a></td>'
        '<td><span>5星</span></td>'
        '<td>施术单元</td>'
        '<td>智识提升·中</td>'
        '<td>攻击提升·中</td>'
        '<td>夜幕·冢火成莹</td>'
        '</tr>'
        '<tr class="other" data-param1="橙色">'
        '<td><img src="https://example.com/wp_custom.png" /></td>'
        '<td><a title="新星测试剑">新星测试剑</a></td>'
        '<td><span>6星</span></td>'
        '<td>单手剑</td>'
        '<td>敏捷提升·大</td>'
        '<td>暴击率提升·大</td>'
        '<td>附术·星辉试作</td>'
        '</tr>'
        '</table>'
    )


def _bwiki_gear_html_fixture() -> str:
    return (
        '<table>'
        '<tr class="divsort" data-param1="金色">'
        '<td><img src="https://example.com/g1.png" /><a title="脉冲干扰甲">脉冲干扰甲</a></td>'
        '<td>金色</td><td>护甲</td><td>脉冲式</td><td>装备制造</td>'
        '<td>防御力：56</td><td>智识：30</td><td>意志：20</td><td>电磁伤害：10%</td>'
        '<td>3件套组效果:装备者源石技艺强度 +30，施加导电后电磁伤害+60%。</td>'
        '</tr>'
        '<tr data-param1="金色">'
        '<td><img src="https://example.com/g2.png" /><a title="动火用护手">动火用护手</a></td>'
        '<td>金色</td><td>护手</td><td>动火用</td><td>装备制造</td>'
        '<td>防御力：42</td><td>智识：30</td><td>攻击力：10%</td><td>-</td>'
        '<td>3件套组效果:装备者源石技艺强度+30，施加燃烧后灼热伤害+60%。</td>'
        '</tr>'
        '</table>'
    )


def _bwiki_perlica_wikitext_fixture() -> str:
    return """{{干员
|干员代号=佩丽卡
|稀有度=5星
|职业=术师
|属性=电磁
|武器=施术单元
|TAG=电磁附着,导电
|阵营=终末地工业
|实装日期=2026.1.22
|主属性=智识
|副属性=意志
|干员精英化地图材料=血菌
|干员精英化副本材料=快子遴捡晶格
|天赋1=歼灭协议
|天赋1阶段1=对{{颜色|橙|失衡}}的敌人造成的伤害{{颜色|浅蓝|+20%}}。
|天赋1阶段2=对{{颜色|橙|失衡}}的敌人造成的伤害{{颜色|浅蓝|+30%}}。
|天赋2=循环协议
|天赋2阶段1=连携技{{颜色|蓝|即时协议·闪链}}命中{{异常|破防}}敌人后弹射1次。
|普攻名称=协议α·突破
|普攻专精地图材料=受蚀玉化叶
|普攻专精副本材料=超距辉映管
|战技名称=协议ω·雷击
|战技专精地图材料=受蚀玉化叶
|战技专精副本材料=D96钢样品四
|连携技名称=即时协议·闪链
|连携技描述=当主控干员对敌人造成重击后可以发动。
释放积蓄的电磁能量轰击目标并施加{{异常|导电}}。
|连携技专精地图材料=受蚀玉化叶
|连携技专精副本材料=超距辉映管
|终结技名称=协议ε·70.41κ
|终结技专精地图材料=受蚀玉化叶
|终结技专精副本材料=D96钢样品四
|潜能1=危机处理
|潜能1描述=连携技施加的{{异常|导电}}持续时间{{颜色|浅蓝|+75%}}。
|潜能2=谈判策略
|潜能2描述=终结技所需能量{{颜色|浅蓝|-15%}}。
|潜能3=监督重任
|潜能3描述=施加导电后攻击力{{颜色|浅蓝|+20%}}。
|潜能4=长效导流
|潜能4描述=导电法术易伤提升至1.33倍。
|潜能5=再入控制
|潜能5描述=终结技暴击率{{颜色|浅蓝|+30%}}。
|人事简述=佩丽卡，终末地工业的监督，主要负责推进协议源石技术的开发与应用。

——终末地人事助理
}}"""


def _bwiki_perlica_html_fixture() -> str:
    return (
        '<img alt="电磁.png" src="https://example.com/thumb/1/1d/elem.png/20px-elem.png" />'
        '<img alt="术师.png" src="https://example.com/thumb/2/2d/cls.png/20px-cls.png" />'
        '<img alt="佩丽卡立绘.png" src="https://example.com/stand.png" />'
        '<img alt="协议α·突破.png" src="https://example.com/sk1.png" />'
        '<img alt="协议ω·雷击.png" src="https://example.com/sk2.png" />'
        '<img alt="即时协议·闪链.png" src="https://example.com/sk3.png" />'
        '<img alt="协议ε·70.41κ.png" src="https://example.com/sk4.png" />'
        '<img alt="物品 血菌.png" src="https://example.com/mat_xb.png" />'
        '<img alt="物品_快子遴捡晶格.png" src="https://example.com/mat_kz.png" />'
        '<img alt="物品 受蚀玉化叶.png" src="https://example.com/mat_leaf.png" />'
        '<img alt="物品 折金票.png" src="https://example.com/mat_gold.png" />'
    )


def _prydwen_endfield_html_fixture(*, with_teams: bool = True) -> str:
    global_obj = {
        "characters": [
            {"slug": "perlica", "name": "Perlica", "class": "Caster", "element": "Electric", "smallImage": ""},
            {"slug": "laevatain", "name": "Laevatain", "class": "Striker", "element": "Heat", "smallImage": ""},
            {"slug": "wulfgard", "name": "Wulfgard", "class": "Caster", "element": "Heat", "smallImage": ""},
            {"slug": "antal", "name": "Antal", "class": "Supporter", "element": "Electric", "smallImage": ""},
            {"slug": "ardelia", "name": "Ardelia", "class": "Supporter", "element": "Nature", "smallImage": ""},
        ],
        "weapons": [
            {
                "Name": "Forgeborn Scathe",
                "Type": "Sword",
                "Rarity": "6",
                "ATK": 490,
                "Stat_1_Type": "Intellect",
                "Stat_2_Type": "Attack",
            },
            {
                "Name": "Stanza of Memorials",
                "Type": "Arts Unit",
                "Rarity": "5",
                "ATK": 385,
                "Stat_1_Type": "Intellect",
                "Stat_2_Type": "Attack",
            },
        ],
        "gearSets": [{"Name": "Pulser Labs"}, {"Name": "Hot Work"}],
        "gearPieces": [],
    }
    teams = (
        [
            {
                "ID": 1,
                "Name": "灼热熔核队",
                "Member_1_Name": "laevatain",
                "Member_1_Weapon": "Forgeborn Scathe",
                "Member_2_Name": "wulfgard",
                "Member_2_Weapon": "",
                "Member_3_Name": "antal",
                "Member_3_Weapon": "",
                "Member_4_Name": "ardelia",
                "Member_4_Weapon": "",
                "Writeup": "<p>高频叠层触发燃烧与法术爆发。</p>",
            }
        ]
        if with_teams
        else []
    )
    char_bundle = {
        "character": {
            "slug": "perlica",
            "name": "Perlica",
            "rarity": "5",
            "element": "Electric",
            "class": "Caster",
            "weaponType": "Arts Unit",
            "endgameStats": "$undefined",
            "stats": {
                "main_stat": "Intellect",
                "sub_stat": "Will",
                "int_max": 161,
                "will_max": 113,
                "atk_max": 303,
                "hp_max": 5495,
            },
        },
        "tierRatings": [{"category": "Buffer", "rating": 11}],
        "weaponRecs": [
            {"Weapon": "Stanza of Memorials", "Archetype": "Default", "Percentage_top": "100.00%"},
            {"Weapon": "Forgeborn Scathe", "Archetype": "Specialist", "Percentage_top": "92.50%"},
        ],
        "gearSetRecs": [
            {
                "Set": "Pulser Labs",
                "Gear": "Pulser Labs Disruptor Suit, Pulser Labs Calibrator",
                "Perc_team": "98.0%",
            },
            {
                "Set": "None",
                "Gear": "",
                "Perc_team": "",
            },
        ],
        "skillOrders": [{"Order": "Battle Skill <b>>=</b> Ultimate <b>>=</b> Basic Attack <b>></b> Combo Skill"}],
        "teams": teams,
        "teamSetup": None,
        "synergies": [
            {"Synergy": "laevatain"},
            {"Synergy": "antal"},
            {"Synergy": "ardelia"},
        ],
        "dupeCalcs": {"Pot_1_solo": 108.5, "Pot_2_solo": 115.0, "Pot_3_solo": 116.0},
    }
    rsc_payload = (
        f"1e:{json.dumps(global_obj, ensure_ascii=False)}\n"
        f"87:{json.dumps(char_bundle, ensure_ascii=False)}\n"
    )
    return (
        '<html><body>'
        '<a href="/arknights-endfield/characters/perlica">Perlica</a>'
        '<a href="/arknights-endfield/characters/1779530677139-6678ab35576dbef12799102c247bc848">hash</a>'
        f"<script>self.__next_f.push([1,{json.dumps(rsc_payload)}])</script>"
        "</body></html>"
    )


class TestPhase3Endfield(unittest.TestCase):
    def test_adapter_discovery_and_aliases(self) -> None:
        adapters = discover_adapters(refresh=True)
        gids = [a.game_id for a in adapters]
        self.assertEqual(gids[:3], ["wuthering_waves", "zzz", "endfield"])

        for tok in ("终末地", "zmd", "ZMD", "endfield", "明日方舟：终末地", "明日方舟终末地"):
            self.assertEqual(resolve_game_id(tok, adapters=adapters), "endfield")

        ef = get_adapter("终末地")
        self.assertEqual(ef.template_name, "card_endfield.html")

        multi_resolver = MultiGameAliasResolver.from_adapters(adapters)
        self.assertEqual(multi_resolver.resolve_name("endfield", "佩佩"), "佩丽卡")
        self.assertEqual(multi_resolver.resolve_name("endfield", "42姐"), "莱万汀")
        self.assertEqual(multi_resolver.resolve_name("endfield", "女管"), "管理员")
        # 作用域隔离：绝区零别名不会污染终末地
        self.assertEqual(multi_resolver.resolve_name("endfield", "鲨鱼妹"), "鲨鱼妹")

    def test_bwiki_parsers_and_wikitext_multiline(self) -> None:
        revs = parse_bwiki_operator_revisions(_bwiki_revisions_fixture())
        self.assertEqual(revs["佩丽卡"]["update_at"], "6012:2026-06-15T10:00:00Z")
        self.assertIn("管理员", revs)

        idx_ops = parse_bwiki_operator_index(_bwiki_op_index_html_fixture())
        self.assertEqual(len(idx_ops), 2)
        self.assertEqual(idx_ops[0]["element"], "电磁")
        self.assertEqual(idx_ops[0]["main_stat"], "智识")
        self.assertEqual(idx_ops[0]["icon_url"], "https://example.com/perlica.png")

        wps = parse_bwiki_weapons_index(_bwiki_weapons_html_fixture())
        self.assertEqual(len(wps), 3)
        self.assertEqual(wps[0]["essence_prefix"], "夜幕")
        self.assertEqual(wps[1]["name"], "悼亡诗")

        gear = parse_bwiki_gear_index(_bwiki_gear_html_fixture())
        self.assertIn("脉冲式", gear["sets_by_name"])
        self.assertIn("导电后电磁伤害+60%", gear["sets_by_name"]["脉冲式"]["three_pc"])

        wt = parse_bwiki_operator_wikitext(_bwiki_perlica_wikitext_fixture())
        self.assertEqual(wt["name"], "佩丽卡")
        self.assertIn("主控干员对敌人造成重击后", wt["combo_trigger"])
        self.assertEqual(len(wt["potentials"]), 5)
        self.assertEqual(wt["potentials"][0]["title"], "危机处理")
        self.assertEqual(wt["talents"][0]["summary"], "对失衡的敌人造成的伤害+30%。")
        self.assertNotIn("{{", clean_wikitext_markup("{{颜色|橙|失衡}}"))

        imgs = parse_bwiki_operator_images(_bwiki_perlica_html_fixture(), "佩丽卡")
        self.assertEqual(imgs["portrait_url"], "https://example.com/stand.png")
        self.assertIn("血菌", imgs["item_icons"])
        self.assertIn("快子遴捡晶格", imgs["item_icons"])

    def test_prydwen_rsc_fingerprint_and_assembly_with_synergy_fallback(self) -> None:
        terms = load_i18n_terms()
        html = _prydwen_endfield_html_fixture(with_teams=False)
        self.assertEqual(parse_prydwen_endfield_slugs(html), ["perlica"])

        prydwen_data = parse_prydwen_endfield_rsc(html)
        self.assertEqual(len(prydwen_data["weaponRecs"]), 2)
        self.assertEqual(prydwen_data["gearSetRecs"][0]["Set"], "Pulser Labs")

        self.assertEqual(translate_stat_expr("Intellect / Critical Rate", terms), "智识 / 暴击率")

        revs = parse_bwiki_operator_revisions(_bwiki_revisions_fixture())
        idx_ops = parse_bwiki_operator_index(_bwiki_op_index_html_fixture())
        catalog = [{**idx_ops[0], "entry_id": revs["佩丽卡"]["pageid"], "update_at": revs["佩丽卡"]["update_at"]}]
        wps = parse_bwiki_weapons_index(_bwiki_weapons_html_fixture())
        gear = parse_bwiki_gear_index(_bwiki_gear_html_fixture())
        dicts = build_endfield_dictionaries(catalog, wps, gear, terms)

        # 结构指纹自动匹配未写进静态 overrides 的新武器
        fp_hit = _resolve_weapon_zh(
            "Future Star Sword",
            {"Name": "Future Star Sword", "Rarity": "6", "Type": "Sword", "Stat_1_Type": "Agility", "Stat_2_Type": "Critical Rate"},
            dicts,
            terms,
        )
        self.assertEqual(fp_hit["name"], "新星测试剑")

        detail = parse_bwiki_operator_wikitext(_bwiki_perlica_wikitext_fixture())
        detail["images"] = parse_bwiki_operator_images(_bwiki_perlica_html_fixture(), "佩丽卡")

        card_json, kb_md = assemble_endfield_character(
            catalog[0],
            detail,
            prydwen_data,
            dicts,
            terms,
            template_hash="hash_ef",
        )

        ef = get_adapter("endfield")
        self.assertTrue(ef.check_guide_readiness(card_json).ready)
        self.assertEqual(card_json["character"]["name"], "佩丽卡")
        self.assertEqual(card_json["weapons"]["items"][0]["name"], "悼亡诗")
        self.assertEqual(len(card_json["gear"]["sets"]), 1)
        self.assertEqual(card_json["gear"]["sets"][0]["name"], "脉冲式")
        # teams 为空时通过 synergies 自动生成 4 人协同队
        self.assertEqual(len(card_json["teams"]["items"]), 1)
        self.assertEqual(len(card_json["teams"]["items"][0]["members"]), 4)
        self.assertEqual(card_json["teams"]["items"][0]["members"][0]["name"], "佩丽卡")
        self.assertIn("悼亡诗", kb_md)
        self.assertIn("脉冲式", kb_md)

        # 未就绪检查
        bad = {"weapons": {}, "gear": {}, "teams": {}}
        res = ef.check_guide_readiness(bad)
        self.assertFalse(res.ready)
        self.assertCountEqual(res.missing_fields, [
            "weapons", "gear", "teams", "missing_operator_profile", "missing_operator_skills", "missing_operator_potentials",
        ])

        # Layer C overrides
        with tempfile.TemporaryDirectory() as tmp:
            ov = Path(tmp)
            (ov / "endfield").mkdir()
            (ov / "endfield" / "佩丽卡.json").write_text(
                json.dumps({"character": {"role_comment": "终末地精校简评"}}),
                encoding="utf-8",
            )
            merged = apply_char_overrides(card_json, "endfield", "佩丽卡", runtime_overrides_dir=ov)
            self.assertEqual(merged["character"]["role_comment"], "终末地精校简评")

        # 模板渲染校验（无英文词条泄漏、无 ×0 伪数量）
        env = create_jinja_env(TEMPLATES_DIR)
        rendered = env.get_template("card_endfield.html").render(**card_json)
        self.assertIn("佩丽卡", rendered)
        self.assertIn("5★", rendered)
        self.assertIn("电磁", rendered)
        self.assertIn("悼亡诗", rendered)
        self.assertIn("脉冲式", rendered)
        self.assertIn("即时协议·闪链", rendered)
        self.assertNotIn("Critical Rate", rendered)
        self.assertNotIn("Battle Skill", rendered)
        self.assertNotIn("×0", rendered)
        self.assertTrue(get_template_hash(TEMPLATES_DIR / "card_endfield.html"))

    def test_prydwen_full_4_member_teams(self) -> None:
        terms = load_i18n_terms()
        html = _prydwen_endfield_html_fixture(with_teams=True)
        prydwen_data = parse_prydwen_endfield_rsc(html)
        dicts = build_endfield_dictionaries(
            [{"name": "莱万汀", "rarity": 6, "element": "灼热", "op_class": "突击"}],
            parse_bwiki_weapons_index(_bwiki_weapons_html_fixture()),
            parse_bwiki_gear_index(_bwiki_gear_html_fixture()),
            terms,
        )
        card_json, _ = assemble_endfield_character(
            {"name": "莱万汀", "rarity": 6, "element": "灼热", "op_class": "突击", "entry_id": "302"},
            {},
            prydwen_data,
            dicts,
            terms,
        )
        team0 = card_json["teams"]["items"][0]
        self.assertEqual(team0["tag"], "灼热熔核队")
        self.assertEqual([m["name"] for m in team0["members"]], ["莱万汀", "狼卫", "安塔尔", "艾尔黛拉"])

    def test_cli_endfield_arguments(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["--game", "endfield", "--sync", "--limit", "2"])
        self.assertEqual(args.game, "endfield")
        self.assertTrue(args.sync)
        self.assertEqual(args.limit, 2)

        probe_args = parser.parse_args(["--game", "终末地", "--probe"])
        self.assertEqual(probe_args.game, "终末地")
        self.assertTrue(probe_args.probe)

    def test_prydwen_only_operator_merge_aliases_and_fallback_assembly(self) -> None:
        terms = load_i18n_terms()
        adapters = discover_adapters(refresh=True)
        multi_resolver = MultiGameAliasResolver.from_adapters(adapters)
        self.assertEqual(multi_resolver.resolve_name("endfield", "提丰"), "提弗洛斯")
        self.assertEqual(multi_resolver.resolve_name("endfield", "刻俄柏"), "小刻")
        self.assertEqual(multi_resolver.resolve_name("endfield", "小葱"), "祀")
        self.assertEqual(multi_resolver.resolve_name("endfield", "大猫猫"), "噗切娜")

        bwiki_ops = [{"entry_id": "301", "name": "佩丽卡", "rarity": 5}]
        merged = merge_prydwen_catalog_entries(
            bwiki_ops,
            ["perlica", "argent-flow", "kay", "unknown-slug"],
            terms,
        )
        self.assertEqual([op["name"] for op in merged], ["佩丽卡", "明河", "小刻"])
        self.assertEqual(merged[1]["entry_id"], "prydwen:argent-flow")
        self.assertEqual(merged[1]["prydwen_slug"], "argent-flow")

        dicts = build_endfield_dictionaries(
            merged,
            parse_bwiki_weapons_index(_bwiki_weapons_html_fixture()),
            parse_bwiki_gear_index(_bwiki_gear_html_fixture()),
            terms,
        )
        prydwen_argent = {
            "character": {
                "name": "Argent Flow",
                "rarity": "6",
                "element": "Electric",
                "class": "Guard",
                "weaponType": "Sword",
                "patchRelease": "1.6",
                "fullImageUrl": "https://example.com/argent-flow_full.webp",
                "thumbnailUrl": "https://example.com/argent-flow_icon.webp",
            },
            "weaponRecs": [
                {"Weapon": "Lunar Calling", "Percentage_top": "100.00%", "Archetype": "Default"},
                {"Weapon": "Complexed Industry", "Percentage_top": "92.50%", "Archetype": "Main Field"},
            ],
            "gearSetRecs": [
                {"Set": "Pulser Labs", "Perc_team": "100%", "Gear": "Pulser Labs Glove"},
            ],
            "teams": [
                {
                    "Name": "电磁近卫队",
                    "Member_1_Name": "argent-flow",
                    "Member_1_Weapon": "Lunar Calling",
                    "Member_2_Name": "perlica",
                    "Member_2_Weapon": "",
                    "Member_3_Name": "kay",
                    "Member_3_Weapon": "Sweet Deal",
                    "Member_4_Name": "si",
                    "Member_4_Weapon": "Jade Vessel",
                }
            ],
            "global_characters": [
                {"slug": "argent-flow", "name": "Argent Flow"},
                {"slug": "perlica", "name": "Perlica"},
                {"slug": "kay", "name": "Kay"},
                {"slug": "si", "name": "Si"},
            ],
            "global_weapons": [],
            "global_gear_sets": [],
        }

        card_json, _ = assemble_endfield_character(
            merged[1],
            {},
            prydwen_argent,
            dicts,
            terms,
            template_hash="hash_ef_p",
        )
        ef = get_adapter("endfield")
        self.assertFalse(ef.check_guide_readiness(card_json).ready)
        self.assertTrue(ef.block_incomplete_push(card_json))
        complete = {
            "name": "明河", "role_comment": "干员简述", "faction": "测试阵营",
            "skills_by_slot": {slot: f"技能{idx}" for idx, slot in enumerate(terms["skills"])},
            "potentials": [{"node_num": i, "title": f"强化{i}", "summary": "效果"} for i in range(1, 6)],
        }
        full, _ = assemble_endfield_character(merged[1], complete, prydwen_argent, dicts, terms)
        self.assertTrue(ef.check_guide_readiness(full).ready)
        self.assertFalse(ef.block_incomplete_push(full))
        self.assertEqual(card_json["character"]["name"], "明河")
        self.assertEqual(card_json["character"]["rarity"], 6)
        self.assertEqual(card_json["character"]["element"], "电磁")
        self.assertEqual(card_json["character"]["op_class"], "近卫")
        self.assertEqual(card_json["character"]["weapon_type"], "单手剑")
        self.assertEqual(card_json["character"]["version"], "1.6")
        self.assertEqual([w["name"] for w in card_json["weapons"]["items"]], ["唤月", "聚合工业"])
        self.assertEqual([m["name"] for m in card_json["teams"]["items"][0]["members"]], ["明河", "佩丽卡", "小刻", "祀"])

    def test_probe_catalog_raises_when_bwiki_empty_without_prydwen_substitution(self) -> None:
        ef = get_adapter("endfield")
        with (
            mock.patch("core.games.endfield.adapter.fetch_bwiki_catalog", return_value=[]),
            mock.patch(
                "core.games.endfield.adapter.fetch_prydwen_endfield_slugs",
                return_value=["perlica", "argent-flow"],
            ) as mock_prydwen,
        ):
            with self.assertRaises(RuntimeError):
                ef.probe_catalog()
            mock_prydwen.assert_not_called()

    def test_endfield_bwiki_dict_cache_no_english_team_leak_and_smart_matching(self) -> None:
        terms = load_i18n_terms()
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache" / "bwiki_dicts.json"
            wp_fixture = parse_bwiki_weapons_index(_bwiki_weapons_html_fixture())
            gear_fixture = parse_bwiki_gear_index(_bwiki_gear_html_fixture())

            with (
                mock.patch("core.games.endfield.sources.fetch_bwiki_weapons_index", return_value=wp_fixture),
                mock.patch("core.games.endfield.sources.fetch_bwiki_gear_index", return_value=gear_fixture),
            ):
                wps, gear = fetch_bwiki_dictionaries(cache_path=cache_path)
            self.assertTrue(cache_path.is_file())
            self.assertEqual(len(wps), 3)

            # 在线失败时从磁盘缓存恢复
            with (
                mock.patch("core.games.endfield.sources.fetch_bwiki_weapons_index", side_effect=RuntimeError("567")),
                mock.patch("core.games.endfield.sources.fetch_bwiki_gear_index", side_effect=RuntimeError("567")),
            ):
                wps2, gear2 = fetch_bwiki_dictionaries(cache_path=cache_path)
            self.assertEqual(len(wps2), 3)
            self.assertIn("脉冲式", gear2["sets_by_name"])

            # 无缓存且在线失败时 Fail-Fast
            with (
                mock.patch("core.games.endfield.sources.fetch_bwiki_weapons_index", side_effect=RuntimeError("567")),
                mock.patch("core.games.endfield.sources.fetch_bwiki_gear_index", side_effect=RuntimeError("567")),
            ):
                with self.assertRaises(RuntimeError):
                    fetch_bwiki_dictionaries(cache_path=Path(tmp) / "missing.json")

            # Prydwen 英文团队名与 Writeup 不应泄漏到中文终末地卡片
            prydwen_en_team = {
                "character": {"name": "Perlica", "rarity": "5", "element": "Electric", "class": "Caster", "weaponType": "Arts Unit"},
                "weaponRecs": [{"Weapon": "Stanza of Memorials", "Percentage_top": "100%"}],
                "gearSetRecs": [{"Set": "Pulser Labs", "Perc_team": "98%"}],
                "teams": [
                    {
                        "Name": "Electric Caster Hypercarry",
                        "Member_1_Name": "perlica",
                        "Member_2_Name": "antal",
                        "Writeup": "<p>High uptime electric team rotation.</p>",
                    }
                ],
                "global_characters": [
                    {"slug": "perlica", "name": "Perlica"},
                    {"slug": "antal", "name": "Antal"},
                ],
                "global_weapons": [],
                "global_gear_sets": [],
            }
            dicts = build_endfield_dictionaries(
                [{"name": "佩丽卡", "rarity": 5, "element": "电磁", "op_class": "术师"}],
                wp_fixture,
                gear_fixture,
                terms,
            )
            card_json, _ = assemble_endfield_character(
                {"name": "佩丽卡", "rarity": 5, "element": "电磁", "op_class": "术师", "entry_id": "301"},
                parse_bwiki_operator_wikitext(_bwiki_perlica_wikitext_fixture()),
                prydwen_en_team,
                dicts,
                terms,
                template_hash="h_ef",
            )
            team0 = card_json["teams"]["items"][0]
            self.assertEqual(team0["tag"], "主力配队")
            self.assertNotIn("High uptime", team0["note"])
            ef = get_adapter("endfield")
            self.assertTrue(ef.check_guide_readiness(card_json).ready)

            # 终末地前瞻/前缀智能匹配
            gp = RuntimePaths.from_data_dir(tmp).for_game("endfield")
            gp.ensure_dirs()
            (gp.cards_dir / "莱万汀.png").write_bytes(b"EF-PNG")
            (gp.chars_dir / "莱万汀.json").write_text(
                json.dumps({"character": {"name": "莱万汀", "en_name": "LAEVATAIN"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            resolver = ef.get_resolver()
            self.assertEqual(resolver.resolve_card_match("莱万", gp.cards_dir)[0], "莱万汀")
            self.assertEqual(resolver.resolve_card_match("laevatain", gp.cards_dir)[0], "莱万汀")

    def test_prydwen_endfield_rsc_undefined_fields_and_assembly(self) -> None:
        terms = load_i18n_terms()
        wp_fixture = parse_bwiki_weapons_index(_bwiki_weapons_html_fixture())
        gear_fixture = parse_bwiki_gear_index(_bwiki_gear_html_fixture())
        dicts = build_endfield_dictionaries(
            [{"name": "佩丽卡", "rarity": 5, "element": "电磁", "op_class": "术师"}],
            wp_fixture,
            gear_fixture,
            terms,
        )

        rsc_payload = {
            "global": {"characters": [{"slug": "perlica", "name": "Perlica"}], "weapons": "$undefined", "gearSets": [], "gearPieces": []},
            "character": {
                "slug": "perlica",
                "name": "Perlica",
                "rarity": "5",
                "element": "Electric",
                "class": "Caster",
                "weaponType": "Arts Unit",
                "stats": "$undefined",
                "endgameStats": "$undefined",
            },
            "tierRatings": "$undefined",
            "weaponRecs": "$undefined",
            "gearSetRecs": "$undefined",
            "skillOrders": "$1b",
            "teams": "$undefined",
            "teamSetup": "$undefined",
            "teamRotations": "$undefined",
            "synergies": "$undefined",
            "dupeCalcs": "$undefined",
            "altPieces": "$undefined",
        }
        rsc_text = (
            "1a:" + json.dumps(rsc_payload, ensure_ascii=False) + "\n"
            "1b:$undefined\n"
        )
        html = f"<script>self.__next_f.push([1,{json.dumps(rsc_text)}])</script>"
        parsed = parse_prydwen_endfield_rsc(html)
        self.assertEqual(parsed["dupeCalcs"], {})
        self.assertEqual(parsed["skillOrders"], [])
        self.assertEqual(parsed["teams"], [])
        self.assertEqual(parsed["teamSetup"], {})
        self.assertEqual(parsed["weaponRecs"], [])
        self.assertEqual(parsed["gearSetRecs"], [])

        card_json, kb_md = assemble_endfield_character(
            {"name": "佩丽卡", "rarity": 5, "element": "电磁", "op_class": "术师", "entry_id": "301"},
            {},
            parsed,
            dicts,
            terms,
            template_hash="h_ef_undef",
        )
        self.assertEqual(card_json["character"]["name"], "佩丽卡")
        self.assertIn("佩丽卡", kb_md)

    def test_gear_piece_structural_fingerprint_bwiki_cleaning_and_future_set_inference(self) -> None:
        terms = load_i18n_terms()
        wp_fixture = parse_bwiki_weapons_index(_bwiki_weapons_html_fixture())

        # 1. 验证 BWIKI 装备图鉴中 "文件:物品...png " 脏前缀与重复套装后缀会被清洗（含解析阶段与词典构建阶段）
        dirty_html = """
        <table>
          <tr data-param1="长息">
            <td>文件:物品长息蓄电核·壹型长息.png 长息蓄电核·壹型长息</td><td>6星</td><td>配件</td><td>长息</td><td>V70</td>
            <td>防御力：21</td><td>意志：21</td><td>智识：32</td><td>治疗效率加成：20.70%</td><td>3件套组效果：治疗量提高。</td>
          </tr>
          <tr data-param1="潮涌">
            <td>浊流切割炬</td><td>6星</td><td>配件</td><td>潮涌</td><td>V70</td>
            <td>防御力：21</td><td>力量：21</td><td>智识：32</td><td>普通攻击伤害加成：27.60%</td><td>3件套组效果：寒冷和电磁伤害提升。</td>
          </tr>
          <tr data-param1="潮涌">
            <td>悬河供氧栓</td><td>6星</td><td>配件</td><td>潮涌</td><td>V70</td>
            <td>防御力：21</td><td>力量：32</td><td>意志：21</td><td>寒冷和电磁伤害：23%</td><td>-</td><td>3件套组效果：寒冷和电磁伤害提升。</td>
          </tr>
          <tr data-param1="武陵">
            <td>纾难印章</td><td>6星</td><td>配件</td><td>武陵</td><td>V70</td>
            <td>防御力：21</td><td>智识：43</td><td>终结技充能效率：25.70%</td><td>-</td><td>3件套组效果：武陵区域效果。</td>
          </tr>
          <tr data-param1="武陵">
            <td>纾难印章·壹型</td><td>6星</td><td>配件</td><td>武陵</td><td>V70</td>
            <td>防御力：21</td><td>意志：43</td><td>治疗效率加成：21.60%</td><td>-</td><td>3件套组效果：武陵区域效果。</td>
          </tr>
          <tr data-param1="新星套">
            <td>新星核心</td><td>6星</td><td>配件</td><td>新星套</td><td>V70</td>
            <td>防御力：21</td><td>敏捷：32</td><td>力量：21</td><td>战技伤害加成：34.50%</td><td>3件套组效果：新星套装效果：全队伤害提高。</td>
          </tr>
        </table>
        """
        parsed_gear = parse_bwiki_gear_index(dirty_html)
        self.assertIn("长息蓄电核·壹型", parsed_gear["pieces_by_name"])
        self.assertNotIn("文件:物品长息蓄电核·壹型长息.png 长息蓄电核·壹型长息", parsed_gear["pieces_by_name"])

        # 模拟磁盘旧缓存直接残留脏 key：build_endfield_dictionaries 也会兜底清洗
        stale_cached_gear = {
            "sets_by_name": dict(parsed_gear["sets_by_name"]),
            "pieces_by_name": {
                **parsed_gear["pieces_by_name"],
                "文件:物品测试护手测试.png 测试护手测试": {
                    "name": "文件:物品测试护手测试.png 测试护手测试",
                    "slot": "护手",
                    "set_name": "测试",
                    "main_stat": "防御力：42",
                    "attrs": [],
                    "icon_url": "",
                },
            },
        }
        dicts = build_endfield_dictionaries(
            [{"name": "佩丽卡", "rarity": 5, "element": "电磁", "op_class": "术师"}],
            wp_fixture,
            stale_cached_gear,
            terms,
        )
        self.assertIn("测试护手", dicts["gear_pieces_by_name"])

        # 2. 验证：无套装散件（Set="" 的 Redeemer Seal -> 纾难印章）、同名不含套装字样散件（Hanging River 02 Tube -> 悬河供氧栓）
        #    以及未知未来新套装（Future Nova -> 新星套）通过结构指纹自动反推本地化 + 未知散件零英文泄漏兜底
        prydwen_fp_payload = {
            "character": {"name": "Perlica", "rarity": "5", "element": "Electric", "class": "Caster", "weaponType": "Arts Unit"},
            "weaponRecs": [{"Weapon": "Stanza of Memorials", "Percentage_top": "100%"}],
            "gearSetRecs": [
                {
                    "Set": "Tide Surge",
                    "Perc_team": "100%",
                    "Gear": "Hanging River 02 Tube, Redeemer Seal",
                },
                {
                    "Set": "Future Nova",
                    "Perc_team": "85%",
                    "Gear": "Nova Core Alpha, Mystery Relic X",
                },
            ],
            "teams": [
                {
                    "Name": "主力配队",
                    "Member_1_Name": "perlica",
                    "Member_2_Name": "antal",
                }
            ],
            "global_characters": [{"slug": "perlica", "name": "Perlica"}, {"slug": "antal", "name": "Antal"}],
            "global_weapons": [],
            "global_gear_sets": [],
            "global_gear_pieces": [
                {
                    "Name": "Hanging River 02 Tube",
                    "Type": "Kit",
                    "Set": "Tide Surge",
                    "Def": 21,
                    "Stat_1_Type": "Strength",
                    "Stat_1": "32",
                    "Stat_2_Type": "Will",
                    "Stat_2": "21",
                    "Stat_3_Type": "Cryo DMG",
                    "Stat_3": "23.00%",
                    "Stat_4_Type": "Electric DMG",
                    "Stat_4": "23.00%",
                    "image": "https://cdn.prydwen.gg/gear_27.webp",
                },
                {
                    "Name": "Redeemer Seal",
                    "Type": "Kit",
                    "Set": "",
                    "Def": 21,
                    "Stat_1_Type": "Intellect",
                    "Stat_1": "43",
                    "Stat_2_Type": "",
                    "Stat_2": "",
                    "Stat_3_Type": "Ultimate Gain Efficiency",
                    "Stat_3": "25.70%",
                    "image": "https://cdn.prydwen.gg/gear_57.webp",
                },
                {
                    "Name": "Nova Core Alpha",
                    "Type": "Kit",
                    "Set": "Future Nova",
                    "Def": 21,
                    "Stat_1_Type": "Agility",
                    "Stat_1": "32",
                    "Stat_2_Type": "Strength",
                    "Stat_2": "21",
                    "Stat_3_Type": "Battle Skill DMG",
                    "Stat_3": "34.50%",
                    "image": "https://cdn.prydwen.gg/gear_999.webp",
                },
            ],
        }
        card_json, _ = assemble_endfield_character(
            {"name": "佩丽卡", "rarity": 5, "element": "电磁", "op_class": "术师", "entry_id": "301"},
            {},
            prydwen_fp_payload,
            dicts,
            terms,
            template_hash="h_fp",
        )
        piece_names = [gp["name"] for gp in card_json["gear"]["pieces"]]
        self.assertEqual(piece_names, ["悬河供氧栓", "纾难印章", "新星核心", "推荐散件"])
        set_names = [gs["name"] for gs in card_json["gear"]["sets"]]
        self.assertEqual(set_names, ["潮涌", "新星套"])
        self.assertIn("新星套装效果", card_json["gear"]["sets"][1]["three_pc"])
        self.assertEqual(evaluate_card_quality("endfield", card_json), [])

        # 验证 Dessert Moment -> 点心时刻，且残缺 文件:...png 装备名被质量门控拦截
        wp_hit = _resolve_weapon_zh("Dessert Moment", {"Name": "Dessert Moment", "Rarity": "5", "Type": "Sword"}, dicts, terms)
        self.assertEqual(wp_hit["name"], "点心时刻")
        dirty_card = {
            "meta": {"game_id": "endfield"},
            "gear": {"pieces": [{"name": "文件:物品点剑重装甲点剑.png 点剑重装甲点剑"}]},
        }
        self.assertIn("dirty_wiki_markup:gear_piece_name", evaluate_card_quality("endfield", dirty_card))

    def test_endfield_portrait_trim_and_no_bg_splash(self) -> None:
        from PIL import Image, ImageDraw

        ef = get_adapter("endfield")
        env = create_jinja_env(TEMPLATES_DIR)
        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("endfield")
            gp.ensure_dirs()
            p_path = gp.assets_dir / "chars" / "莱万汀" / "portrait.png"
            p_path.parent.mkdir(parents=True, exist_ok=True)
            canvas = Image.new("RGBA", (1000, 1000), (0, 0, 0, 0))
            ImageDraw.Draw(canvas).rectangle([260, 80, 740, 999], fill=(242, 100, 68, 255))
            canvas.save(p_path, format="PNG")

            ctx = {
                "character": {
                    "name": "莱万汀",
                    "en_name": "LAEVATAIN",
                    "element": "灼热",
                    "element_key": "heat",
                    "rarity": 6,
                    "portrait_local": p_path.resolve().as_uri(),
                    "role_tags": [],
                    "potentials": [],
                    "title": "罗德岛",
                },
                "weapons": {"items": []},
                "skills": {"priority": []},
                "graduation_stats": {"items": []},
                "gear": {"sets": [], "pieces": [], "stat_focus": []},
                "talents": [],
                "teams": {"items": []},
                "materials": {},
                "meta": {"updated_at": "2026-12-08"},
            }
            ef.prepare_render_context(ctx, game_paths=gp)
            with Image.open(p_path) as pim:
                self.assertEqual(pim.size, (485, 922))
            rendered = env.get_template("card_endfield.html").render(**ctx)
            self.assertNotIn('<img class="hero-bg-splash"', rendered)
            self.assertIn('<img class="hero-stand"', rendered)
            self.assertIn("object-position: center bottom;", rendered)


if __name__ == "__main__":
    unittest.main()
