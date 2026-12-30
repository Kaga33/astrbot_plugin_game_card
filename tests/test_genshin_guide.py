"""原神推荐来源的最小离线样本，覆盖角色身份、流派隔离、队员与图标。"""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from core.aliases import AliasResolver
from core.games.genshin import guide
from core.models import CatalogEntry

RAIDEN = CatalogEntry("2404", "雷电将军", raw={"weapon_type": "长柄武器"}, is_preview=False)
ROSTER = [RAIDEN, *(CatalogEntry(str(i), n, is_preview=False) for i, n in enumerate(("行秋", "香菱", "班尼特")))]
SKILLS = "{{颜色|蓝|'''元素爆发'''}}≥{{颜色|蓝|'''元素战技'''}}，不升级'''普通攻击'''"


def _wiki(text="", title="雷电将军/攻略"):
    wikitext = """{{角色攻略头}}
{{角色/配装推荐|默认显示|直伤输出}}
{{简易配装
|圣遗物1={{图标|圣遗物|绝缘之旗印|||4件套}}
|圣遗物2={{图标|圣遗物|旧套|||2件套}}{{图标|圣遗物|新套|||2件套}}
|圣遗物3={{图标|圣遗物|单套|||2件套}}
|圣遗物描述2={{效果|月感电}}体系可选：只在这个流派使用
|沙=元素充能效率
|杯=
|头=暴击率、暴击伤害
|副词条=暴击率、暴击伤害＞攻击力百分比
|毕业武器={{图标|武器|薙草之稻光}}
|可选武器1={{图标|武器|「渔获」}}
|可选武器2={{图标|武器|武器名称}}
|技能升级推荐=%s<!-- 元素战技>普通攻击 -->
}}
{{角色/配装推荐|折叠内容}}
{{简易配装
|杯=元素精通
|毕业武器={{图标|武器|匣里灭辰}}
|技能升级推荐=普通攻击>元素战技
}}
""" % SKILLS
    return {"parse": {"title": title, "pageid": 63, "wikitext": {"*": wikitext + text}, "text": {"*": ""}}}


def _teams_page(*lineups):
    crumb = {"name": RAIDEN.name, "item": guide._BUILDS + "raiden_shogun"}
    data = json.dumps({"@type": "BreadcrumbList", "itemListElement": [crumb]}, ensure_ascii=False)
    html = f'<script type="application/ld+json">{data}</script><section id="teams">'
    for lineup in lineups:
        html += '<article><div class="guide-members">'
        for entry in lineup:
            slug, label = guide._builds_identity(entry)
            role = "Main DPS" if entry == RAIDEN else "Support"
            html += f'<a href="/cn/character/{slug}"><p><small>{role}</small><span>{label}</span></p></a>'
        html += "</div></article>"
    return html + "</section>"


def _wiki_table(entries):
    rows = "".join(f"|-\n| {{{{图标/攻略|角色|{c.name}}}}}\n| 示例\n" for c in entries)
    return ('下面将围绕【某队】进行具体分析\n*【配装示例】\n<center>\n'
            '{| class="wikitable TeamGuide"\n! 角色\n! 参考面板\n' + rows + '|}\n')


def _item(name, entry_id):
    return (f'<span data-entry-id="{entry_id}" data-entry-status="Online" data-entry-name="{name}" '
            f'data-entry-link="/ys/obc/content/{entry_id}/detail" '
            f'data-entry-img="https://act-upload.mihoyo.com/{entry_id}.png"></span>')


def _page():
    tables = [
        {"tab_name": "武器推荐", "row": [[_item("薙草之稻光", "2602"), ""]]},
        {"tab_name": "圣遗物推荐", "row": [
            [_item("绝缘之旗印", "2322"), "<p>四件套</p><p>空之杯：雷元素伤害加成</p><p>副词条：暴击率</p>"],
            [_item("乐园遗落之花", "5404"), "<p>时之沙：元素精通</p>"]]},
    ]
    component = {"data": json.dumps({"tables": tables})}
    return {"name": RAIDEN.name, "id": RAIDEN.entry_id, "status": "Online",
            "modules": [{"name": "推荐装备", "components": [component]}]}


def _weapons():
    rows = []
    for i, name, kind, rarity in [(2602, "薙草之稻光", "长柄武器", "五星"), (2604, "「渔获」", "弓", "四星")]:
        tags = json.dumps(["武器类型/" + kind, "武器星级/" + rarity])
        rows.append({"content_id": i, "title": name, "corner_mark": "None",
                     "icon": f"https://act-upload.mihoyo.com/{i}.png",
                     "ext": json.dumps({"c_5": {"filter": {"text": tags}}})})
    return {"retcode": 0, "data": {"list": [{"name": "武器", "id": 5, "list": rows}]}}


class TestGenshinGuide(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name)

    def test_default_build_and_conditional_priority(self):
        result = guide._wiki_guide(RAIDEN, ROSTER, _wiki())
        self.assertEqual(result["role"], "直伤输出")
        self.assertEqual(result["priority"], [["元素爆发"], ["元素战技"]])
        self.assertEqual(result["priority_text"], "元素爆发≥元素战技，不升级普通攻击")
        self.assertEqual([w["name"] for w in result["weapons"]], ["薙草之稻光", "「渔获」"])
        self.assertEqual([s["name"] for s in result["sets"]], ["绝缘之旗印", "旧套 ×2 + 新套 ×2"])
        self.assertEqual(result["sets"][1]["kind"], "月感电体系可选")
        self.assertEqual([s["slot"] for s in result["main_stats"]], ["时之沙", "理之冠"])
        self.assertEqual(guide._priority("元素战技=元素爆发＞普通攻击")["priority"],
                         [["元素战技", "元素爆发"], ["普通攻击"]])
        self.assertFalse(guide._priority("元素战技=元素战技"))
        self.assertFalse(guide._priority("元素战技待补"))
        self.assertEqual(guide._priority("按需升级普通攻击")["priority"], [])

    def test_wrong_page_preview_and_missing_catalog(self):
        self.assertFalse(guide._wiki_guide(RAIDEN, ROSTER, _wiki(title="雷电将军2/攻略")))
        self.assertFalse(guide._wiki_guide(RAIDEN, ROSTER, _wiki("{{施工中}}")))
        with mock.patch.object(guide, "_get") as request:
            for entry in (replace(RAIDEN, entry_id="88"), replace(RAIDEN, is_preview=True),
                          replace(RAIDEN, is_preview=None)):
                self.assertFalse(guide.fetch_guide(entry, ROSTER, cache_dir=self.cache))
            self.assertFalse(guide.fetch_guide(RAIDEN, ROSTER[1:], cache_dir=self.cache))
            request.assert_not_called()

    def test_bwiki_icon_must_match_item_and_file(self):
        name = "绝缘之旗印"
        base = "https://patchwiki.biligame.com/images/ys/thumb/a/"
        small, big = (base + str(n) + "px-" + quote(name + "生之花") + ".png" for n in (70, 140))
        html = (f'<a href="/ys/{quote(name)}" title="{name}"><img alt="{name}" '
                f'src="{small}" srcset="{big} 2x"></a>')
        self.assertEqual(guide._wiki_icon(html, name), big)
        self.assertFalse(guide._wiki_icon(html.replace("alt=", "data-alt="), name))
        self.assertFalse(guide._wiki_icon(html.replace("patchwiki.biligame.com", "bad.invalid"), name))
        self.assertFalse(guide._wiki_icon(html.replace("px-", "px-other"), name))

    def test_teams_keep_four_verified_members_and_one_order(self):
        html = _teams_page(ROSTER[:3], [*ROSTER, RAIDEN], [*ROSTER[:3], RAIDEN], ROSTER, ROSTER[::-1])
        teams = guide._teams(RAIDEN, ROSTER, html)
        self.assertEqual(teams, [{"members": [{"name": c.name} for c in ROSTER], "tag": "雷电将军 · 主输出", "note": ""}])
        self.assertFalse(guide._teams(RAIDEN, ROSTER, html.replace("xingqiu", "xiangling")))
        self.assertFalse(guide._teams(RAIDEN, ROSTER, html.replace("雷电将军", "雷电将军2", 1)))
        self.assertFalse(guide._teams(RAIDEN, [*ROSTER[:3], replace(ROSTER[3], is_preview=True)], html))
        self.assertFalse(guide._teams(RAIDEN, [*ROSTER[:3], replace(ROSTER[3], is_preview=None)], html))
        self.assertFalse(guide._teams(RAIDEN, ROSTER, html.replace("raiden_shogun", "nahida", 1)))
        self.assertFalse(guide._builds_identity(replace(RAIDEN, raw={"en_name": "Raiden"}))[0])

    def test_builds_keep_current_role_and_example_rank_before_limiting_teams(self):
        # 列表前四队的主输出不能挤掉后面的后台流派，队内角色位置不固定。
        nahida = replace(RAIDEN, name="纳西妲", entry_id="5111", element="草")
        first = _teams_page(ROSTER).replace("raiden_shogun", "nahida").replace("雷电将军", "纳西妲")
        head, block = first.split("<article>")
        block = block.partition("</article>")[0]
        last = block.replace("<small>Main DPS", "<small>Sub DPS").replace(
            "<span>纳西妲</span>", "<span>纳西妲</span><small>Dendro</small>").replace(
            'xiangling"><p>', 'xiangling"><div><b>C<!-- -->4</b></div><p>')
        last = last.replace("<span>班尼特</span>", "<span>钟离</span>").replace("/bennett", "/zhongli")
        catalog = [nahida, *ROSTER[1:], CatalogEntry("62", "钟离", is_preview=False)]
        extra = ("菲谢尔", "夜兰", "久岐忍")
        catalog.extend(CatalogEntry(str(70 + i), n, is_preview=False) for i, n in enumerate(extra))
        blocks = [block, *(block.replace("班尼特", n).replace("bennett", slug)
                          for n, slug in zip(extra, ("fischl", "yelan", "kuki_shinobu"))), last]
        html = head + "".join("<article>" + b + "</article>" for b in blocks) + "</section>"
        self.assertEqual(len(guide._teams(nahida, catalog, html)), 4)
        selected = guide._teams(nahida, catalog, html, build_role="草伤辅C")
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["tag"], "纳西妲 · 副输出")
        self.assertEqual(selected[0]["note"], "示例命座　香菱 4 命")
        self.assertEqual(selected[0]["members"][-1]["name"], "钟离")
        for bad in (html.replace("Dendro", "Hydro"), html.replace("Sub DPS", "Unverified"),
                    html.replace(">4</b>", ">7</b>"), html.replace("C<!-- -->4", "C4</b><b>C5")):
            self.assertFalse(guide._teams(nahida, catalog, bad, build_role="草伤辅C"))
        self.assertFalse(guide._teams(nahida, catalog, html, build_role="辅助"))
        self.assertEqual(guide._team_member("<p><small>Support</small><span>班尼特</span></p>"),
                         ("班尼特", "辅助", "", ""))

    def test_unknown_or_missing_role_is_not_inferred_from_member_order(self):
        html = _teams_page(ROSTER)
        for invalid in ("", "<small>待定</small>", "<small>Sub DPS</small><small>Main DPS</small>"):
            self.assertFalse(guide._teams(RAIDEN, ROSTER, html.replace("<small>Main DPS</small>", invalid)))

    def test_only_explicit_four_row_bwiki_examples_survive_team_source_failure(self):
        table = _wiki_table(ROSTER)
        self.assertFalse(guide._wiki_teams(RAIDEN, ROSTER, _wiki_table([*ROSTER, RAIDEN])))
        self.assertFalse(guide._wiki_teams(RAIDEN, ROSTER, table.replace("下面将围绕", "候选人物")))
        with mock.patch.object(guide, "_get", side_effect=[_wiki(table), {}, TimeoutError()]):
            result = guide.fetch_guide(RAIDEN, ROSTER, cache_dir=self.cache)
        self.assertEqual(result["teams"], [{"members": [{"name": c.name} for c in ROSTER]}])
        self.assertEqual(result["team_url"], result["url"])
        self.assertNotIn("rarity", result["weapons"][0])

    def test_obc_fallback_keeps_only_one_artifact_and_its_stats(self):
        with mock.patch.object(guide, "_get", side_effect=[TimeoutError(), _weapons(), _teams_page(ROSTER)]):
            result = guide.fetch_guide(RAIDEN, ROSTER, cache_dir=self.cache, page=_page())
        self.assertNotIn("priority", result)
        self.assertEqual(result["sets"][0]["name"], "绝缘之旗印")
        self.assertEqual(result["sets"][0]["pieces"], 4)
        self.assertEqual(result["main_stats"], [{"slot": "空之杯", "stat": "雷元素伤害加成"}])
        self.assertEqual(result["sub_stats"], ["暴击率"])
        self.assertEqual(result["team_source"], "Genshin-Builds")
        for bad in ({"status": "Offline"}, {"name": "纳西妲"}, {"id": "99"}, {"beta": True}):
            self.assertFalse(guide._obc_guide(RAIDEN, {**_page(), **bad}))

    def test_weapon_type_star_and_cache(self):
        with mock.patch.object(guide, "_get", side_effect=[_wiki(), _weapons(), _teams_page(ROSTER)]):
            result = guide.fetch_guide(RAIDEN, ROSTER, cache_dir=self.cache)
        self.assertEqual(len(result["weapons"]), 1)
        self.assertEqual(result["weapons"][0]["rarity"], 5)
        self.assertEqual(result["weapons"][0]["icon_url"], "https://act-upload.mihoyo.com/2602.png")
        with mock.patch.object(guide, "_get", side_effect=TimeoutError()) as get:
            current = guide._weapon_index(self.cache, None)
            get.assert_not_called()
            with mock.patch.object(guide.time, "time", return_value=0):
                self.assertEqual(current, guide._weapon_index(self.cache, None))
            get.assert_called_once()

    def test_bwiki_rate_limit_and_error_codes(self):
        def error(status):
            return urllib.error.HTTPError(guide._WIKI, status, "test", {}, None)
        with (mock.patch.object(guide, "wait_bwiki_slot") as slot,
              mock.patch.object(guide.time, "sleep") as sleep,
              mock.patch.object(guide, "http_get_json", side_effect=[error(567), _wiki(), error(404)]) as get,
              mock.patch.object(guide, "http_get_text", return_value=""),
              mock.patch.object(guide, "_weapon_index", return_value={})):
            guide.fetch_guide(RAIDEN, ROSTER, cache_dir=self.cache, proxy="http://test.invalid")
            self.assertEqual(get.call_count, 2)
            self.assertIn("prop=wikitext%7Ctext", get.call_args.args[0])
            self.assertEqual(get.call_args.kwargs["proxy"], "http://test.invalid")
            with self.assertRaises(urllib.error.HTTPError):
                guide._get(guide._WIKI, None, wiki=True)
            self.assertEqual(slot.call_count, 3)
            self.assertTrue(all(c.args[0] >= 1.5 for c in slot.call_args_list))
            sleep.assert_called_once()

    def test_traveler_variant_and_common_names(self):
        resolver = AliasResolver(Path(guide.__file__).with_name("aliases.json"))
        self.assertEqual(resolver.resolve_name("雷神"), "雷电将军")
        self.assertEqual(resolver.resolve_name("Raiden-Shogun"), "雷电将军")
        travelers = ["旅行者·风（男）", "旅行者·风（女）"]
        self.assertEqual(resolver.match_candidates("风荧", travelers).canonical, travelers[1])
        self.assertCountEqual(resolver.match_candidates("旅行者·风", travelers).ambiguous, travelers)
        self.assertEqual(guide._wiki_title(travelers[0]), "旅行者/风/攻略")
        self.assertFalse(guide._wiki_title("旅行者"))
        self.assertEqual(guide._builds_identity(CatalogEntry("1", travelers[1])), ("traveler_anemo", "旅行者 (风)"))
        self.assertFalse(guide._builds_identity(CatalogEntry("1", travelers[1], raw={"en_name": "Anemo Traveler Boy"}))[0])


if __name__ == "__main__":
    unittest.main()
