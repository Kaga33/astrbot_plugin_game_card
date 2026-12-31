"""旅行者的同元素攻略、星扩散流程与另一来源的同队示例命座。"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from core.games.genshin import guide
from core.games.hoyo_card import merge_guide
from core.games.hoyo_quality import lost_team_context
from core.models import CatalogEntry

ICE = CatalogEntry("509225", "旅行者·冰（女）", rarity=5, element="冰", is_preview=False, raw={
    "avatar_id": "10000007-cryo", "weapon_type": "单手剑",
    "skill_list": [{"pos_name": "元素战技", "name": "冰雾剑"}, {"pos_name": "元素爆发", "name": "聚冰成锋"}],
})
LEAD = CatalogEntry("504440", "梦见月瑞希", element="风", is_preview=False, raw={"skill_list": [
    {"pos_name": "元素战技", "name": "秋沙歌枕巡礼"}, {"pos_name": "元素爆发", "name": "安乐秘汤疗法"}]})
ROSTER = [ICE, LEAD, CatalogEntry("5493", "珐露珊", element="风", is_preview=False),
          CatalogEntry("1055", "砂糖", element="风", is_preview=False),
          CatalogEntry("509103", "奥黛塔", element="冰", is_preview=False)]

BUILD = """{{多义词|当前项={{PAGENAME}}|多义词=旅行者/攻略、旅行者/火/攻略、旅行者/冰/攻略}}
{{角色攻略头}}
冰雾剑、聚冰成锋
{{角色/配装推荐|默认显示|星烁辅助}}
{{角色/配装推荐|默认折叠|星超导主C}}
{{角色/配装推荐|显示内容}}
{{简易配装
|技能升级推荐=元素爆发＞普通攻击＞元素战技
|毕业武器={{图标|武器|星锋剑}}
|圣遗物1={{图标|圣遗物|千岩牢固|||4件套}}
|沙=攻击力百分比
}}
{{角色/配装推荐|内容结束}}
{{角色/配装推荐|折叠内容}}
{{简易配装
|技能升级推荐=普通攻击＞元素爆发＞元素战技
|杯=攻击力百分比
}}
"""
LINK = ('<h3><span id="作为辅助角色">作为辅助角色</span></h3><div class="team-box">'
        f'<a href="/ys/{quote("梦见月瑞希/攻略")}#阵容搭配" title="梦见月瑞希/攻略">梦见月瑞希</a>'
        '<div class="team-name">星扩散队</div></div><h3>作为站场角色</h3>')
ROTATION = """{{角色攻略头}}
==阵容搭配==
{{切换板|默认显示|星扩散队}}
{{切换板|显示内容}}
{{角色/阵容搭配|配队
|队伍类型=星扩散队
|辅助角色=珐露珊、砂糖、奥黛塔、旅行者/冰
}}
*<b>【流程示例】</b>
:1. {{图标/攻略|旅行者/冰}}上场，冰雾剑、聚冰成锋。
:2a. {{图标/攻略|珐露珊}}上场。
:2b. {{图标/攻略|砂糖}}上场。
:3. {{图标/攻略|奥黛塔}}上场。
:4. {{图标/攻略|梦见月瑞希}}上场，秋沙歌枕巡礼、安乐秘汤疗法。
{{切换板|内容结束}}
"""


def _wiki(text=BUILD, html=LINK, title="旅行者/冰/攻略", pid=169878):
    return {"parse": {"title": title, "pageid": pid, "wikitext": {"*": text}, "text": {"*": html}}}


def _reference(text=ROTATION):
    return _wiki(text, "", "梦见月瑞希/攻略", 138112)


def _builds(*ranks):
    slug, name = guide._builds_identity(ICE)
    crumb = {"@type": "BreadcrumbList", "itemListElement": [{"name": name, "item": guide._BUILDS + slug}]}
    html = f'<script type="application/ld+json">{json.dumps(crumb)}</script><section id="teams">'
    for rank in ranks:
        html += '<article><div class="guide-members">'
        for who, role in ((LEAD, "Main DPS"), (ICE, "Sub DPS"), (ROSTER[4], "Support"), (ROSTER[3], "Sub DPS")):
            slug, name = guide._builds_identity(who)
            badge = f"<b>C{rank}</b>" if who.name == "砂糖" else ""
            html += (f'<a href="/cn/character/{slug}">{badge}<p><small>{role}</small><span>{name}</span>'
                     f'<small>{guide._ELEMENTS[who.element]}</small></p></a>')
        html += "</div></article>"
    return html + "</section>"


def _official(element="冰", name="旅行者（荧）"):
    def cell(item, eid):
        return (f'<span data-entry-id="{eid}" data-entry-name="{item}" data-entry-status="Online" '
                f'data-entry-link="/ys/obc/content/{eid}/detail"></span>')

    tables = [{"tab_name": "武器推荐（火元素）", "row": [[cell("错武器", "1"), ""]]},
              {"tab_name": f"武器推荐（{element}元素）", "row": [[cell("星锋剑", "509223"), ""]]},
              {"tab_name": f"圣遗物推荐（{element}元素）", "row": [
                  [cell("影中沉凝的幻灭", "508652"), "<p>4件套</p><p>时之沙：攻击力</p>"],
                  [cell("炉火融炼之心", "2"), "<p>空之杯：攻击力</p>"]]}]
    info = {"component_id": "role_base_info", "data": json.dumps({"name": name, "star": 5})}
    return {"id": ICE.entry_id, "name": "旅行者·冰", "status": "Online", "menus": [{"id": "25", "name": "角色"}],
            "modules": [{"name": "基础信息", "components": [info]},
                        {"name": "推荐装备", "components": [{"data": json.dumps({"tables": tables})}]}]}


def _hydro_team():
    def member(eid, name, element, skill, burst):
        return CatalogEntry(eid, name, element=element, is_preview=False, raw={"skill_list": [
            {"pos_name": "元素战技", "name": skill}, {"pos_name": "元素爆发", "name": burst}]})

    hydro = member("505500", "旅行者·水（男）", "水", "水纹剑", "扬水制流")
    hydro.raw.update(avatar_id="10000005-hydro", weapon_type="单手剑")
    catalog = [hydro, member("2", "芙宁娜", "水", "孤心沙龙", "万众狂欢"),
               member("3", "枫原万叶", "风", "千早振", "万叶之一刀"),
               member("4", "绮良良", "草", "呜喵町飞足", "秘法·惊喜特派")]
    rows = "".join(f"|-\n| {{{{图标/攻略|角色|{name}}}}}\n" for name in ("旅行者", "芙宁娜", "枫原万叶", "绮良良"))
    text = """{{角色攻略头}}
{{角色/配装推荐|默认显示|水伤输出}}
{{简易配装
|技能升级推荐=站场：元素战技＞元素爆发<br>
速切爆发：元素爆发＞元素战技
|毕业武器={{图标|武器|狼牙}}
}}
==阵容搭配==
{{切换板|默认显示|水伤输出}}
{{切换板|显示内容}}
{{角色/阵容搭配|配队
|队伍类型=水伤输出
|辅助角色=芙宁娜、枫原万叶、莫娜、绮良良
}}
{| class="wikitable TeamGuide"
! 角色
%s|}
'''参考技能顺序'''：
:1. 荒性形态{{图标/攻略|芙宁娜}}施放孤心沙龙、万众狂欢。
:2. {{图标/攻略|枫原万叶}}上场施放万叶之一刀。
:3. {{图标/攻略|绮良良}}上场施放呜喵町飞足、秘法·惊喜特派。
:4. {{图标/攻略|枫原万叶}}上场施放千早振。
:5. {{图标/攻略|旅行者/水}}上场施放扬水制流、水纹剑。
{{切换板|内容结束}}
""" % rows
    return catalog, text


class TestTravelerGuide(unittest.TestCase):
    def _fetch(self, responses, *, catalog=ROSTER, page=None):
        with (patch.object(guide, "_get", side_effect=responses) as get,
              patch.object(guide, "_weapon_index", return_value={})):
            result = guide.fetch_guide(ICE, catalog, page=page, cache_dir=Path())
        self.assertEqual(get.call_count, len(responses))
        return result

    def test_default_role_and_only_matching_roster_receives_example_rank(self):
        with (patch.object(guide, "http_get_json", side_effect=[_wiki(), _reference()]) as get,
              patch.object(guide, "http_get_text", return_value=_builds(4)),
              patch.object(guide, "wait_bwiki_slot") as slots,
              patch.object(guide, "_weapon_index", return_value={})):
            result = guide.fetch_guide(ICE, ROSTER, cache_dir=Path())
        self.assertEqual(get.call_count, 2)
        self.assertEqual(slots.call_count, 2)
        self.assertTrue(all(c.args[0] >= 1.5 for c in slots.call_args_list))
        self.assertIn(quote("梦见月瑞希/攻略") + "&prop=wikitext%7Ctext", get.call_args.args[0])
        self.assertEqual(result["role"], "星烁辅助")
        self.assertEqual(result["priority_text"], "元素爆发>普通攻击>元素战技")
        self.assertEqual(result["main_stats"], [{"slot": "时之沙", "stat": "攻击力百分比"}])
        self.assertEqual(result["team_source"], "原神 BWIKI")
        self.assertEqual(len(result["teams"]), 2)
        self.assertEqual([t["members"][1]["name"] for t in result["teams"]], ["珐露珊", "砂糖"])
        self.assertTrue(all(t["tag"] == ICE.name + " · 辅助" for t in result["teams"]))
        self.assertFalse(result["teams"][0].get("note"))
        self.assertEqual(result["teams"][1]["note"], "示例命座　砂糖 4 命")
        old = {"teams": {"items": guide._teams(ICE, ROSTER, _builds(4))}}
        self.assertEqual(old["teams"]["items"][0]["tag"], ICE.name + " · 副输出")
        card = {"meta": {}, "character": {}, "skills": {"priority": []}}
        merge_guide("genshin", ICE, ROSTER, card, result)
        self.assertFalse(lost_team_context(old, card))
        self.assertEqual([s["url"] for s in card["meta"]["guide_sources"]],
                         [result["url"], result["team_url"], guide._BUILDS + "traveler_cryo"])

    def test_same_element_uses_selected_form_and_only_branches_containing_it(self):
        male = replace(ICE, name="旅行者·冰（男）", entry_id="509226", raw={**ICE.raw, "avatar_id": "10000005-cryo"})
        text = ROTATION.replace(":1.", ":1a.").replace(":2a.", ":1b.").replace(":2b.", ":2.")
        with (patch.object(guide, "_get", side_effect=[_wiki(), _reference(text), _builds(4)]),
              patch.object(guide, "_weapon_index", return_value={})):
            result = guide.fetch_guide(male, [*ROSTER, male], cache_dir=Path())
        team, = result["teams"]
        self.assertEqual([m["name"] for m in team["members"]], [male.name, "砂糖", "奥黛塔", LEAD.name])
        self.assertEqual(team["note"], "示例命座　砂糖 4 命")

    def test_wrong_identity_or_ambiguous_navigation_is_not_a_guide(self):
        for invalid in (replace(ICE, element="火"), replace(ICE, entry_id="509226"),
                        replace(ICE, raw={**ICE.raw, "avatar_id": "10000005-cryo"}), replace(ICE, is_preview=True)):
            self.assertFalse(self._fetch([], catalog=[invalid]))
            self.assertFalse(guide._wiki_guide(invalid, ROSTER, _wiki()))
        for body in (BUILD.replace("旅行者/冰/攻略", "旅行者/水/攻略"), BUILD.replace("PAGENAME", "别的页面"),
                     BUILD.replace("冰雾剑", "流火剑"), BUILD.replace("默认显示", "默认折叠"),
                     BUILD + "{{ 施工中 }}", "{{未完成}}\n" + BUILD):
            self.assertFalse(guide._wiki_guide(ICE, ROSTER, _wiki(body)))
        self.assertFalse(guide._wiki_guide(ICE, ROSTER, _wiki(title="旅行者/水/攻略")))

    def test_unverified_lead_or_reference_does_not_substitute_another_role(self):
        for html in (LINK.replace("星扩散队", "星超导队"), LINK.replace("作为辅助角色", "作为站场角色"),
                     LINK.replace("/ys/", "https://example.invalid/")):
            self.assertNotIn("teams", self._fetch([_wiki(html=html)]))
        self.assertNotIn("teams", self._fetch([_wiki()], catalog=[ICE, replace(LEAD, is_preview=True)]))
        for response in (TimeoutError(), _wiki(), _reference(ROTATION + "{{未完成}}"),
                         _wiki(ROTATION, "", "别的角色/攻略", 138112),
                         _reference(ROTATION.replace("秋沙歌枕巡礼", "风涡剑")),
                         _reference(ROTATION.replace("星扩散队", "感电队")),
                         _reference(ROTATION.replace("旅行者/冰", "旅行者/水", 1)),
                         _reference(ROTATION.replace("冰雾剑", "流火剑")),
                         _reference(ROTATION.replace(":2b.", ":3b.")),
                         _reference(ROTATION.replace("奥黛塔", "珐露珊")),
                         _reference(ROTATION.replace("梦见月瑞希", "候补"))):
            result = self._fetch([_wiki(), response])
            self.assertIn("priority", result)
            self.assertNotIn("teams", result)

    def test_missing_mismatched_or_ambiguous_badge_never_changes_verified_teams(self):
        for response in (TimeoutError(), _builds(3, 4), _builds(4).replace("cryo", "pyro"),
                         _builds(4).replace("Main DPS", "Support"), _builds(4).replace("砂糖", "珐露珊"),
                         _builds(4).replace("<small>anemo</small>", "")):
            result = self._fetch([_wiki(), _reference(), response])
            self.assertEqual(len(result["teams"]), 2)
            self.assertFalse(any(t.get("note") for t in result["teams"]))
            self.assertEqual(len(result["sources"]), 2)

    def test_rotation_requires_one_entrant_per_step_but_allows_teammate_references(self):
        step = ":2a. {{图标/攻略|珐露珊}}上场。"
        for action in ("随后{{图标/攻略|砂糖}}上场。", "随后{{图标/攻略|角色|砂糖}} 上场。"):
            result = self._fetch([_wiki(), _reference(ROTATION.replace(step, step + action))])
            self.assertNotIn("teams", result)
        text = ROTATION.replace(step, step + "为{{图标/攻略|梦见月瑞希}}提供增益。")
        result = self._fetch([_wiki(), _reference(text), _builds(4)])
        self.assertEqual(len(result["teams"]), 2)

    def test_obc_element_suffix_requires_same_character_and_keeps_one_row(self):
        guide_data = self._fetch([{}], page=_official())
        self.assertEqual([r["name"] for r in guide_data["weapons"]], ["星锋剑"])
        self.assertEqual(guide_data["sets"][0]["name"], "影中沉凝的幻灭")
        self.assertEqual(guide_data["main_stats"], [{"slot": "时之沙", "stat": "攻击力"}])
        self.assertNotIn("priority_text", guide_data)
        self.assertNotIn("teams", guide_data)
        for bad in (_official("水"), _official(name="旅行者（空）"), {**_official(), "id": "509226"}):
            self.assertFalse(guide._obc_guide(ICE, bad))

    def test_obc_traveler_selects_unique_element_tables_across_components(self):
        page = _official()
        module = page["modules"][1]
        fire, ice, artifact = json.loads(module["components"][0]["data"])["tables"]
        generic = [dict(fire, tab_name="武器推荐"),
                   dict(artifact, tab_name="圣遗物推荐", row=artifact["row"][1:])]

        def read(*groups):
            module["components"] = [{"data": json.dumps({"tables": group})} for group in groups]
            return guide._obc_guide(ICE, page)

        qualified = [fire, ice, artifact]
        for result in (read(generic, qualified), read(qualified, generic)):
            self.assertEqual([w["name"] for w in result["weapons"]], ["星锋剑"])
            self.assertEqual([a["name"] for a in result["sets"]], ["影中沉凝的幻灭"])
        self.assertNotIn("weapons", read(generic, [fire, artifact]))
        self.assertNotIn("weapons", read(generic, qualified, [dict(fire, tab_name=ice["tab_name"])]))
        self.assertNotIn("sets", read(qualified, [dict(artifact, row=artifact["row"][1:])]))
        self.assertIn("weapons", read([dict(ice, tab_name="武器推荐")]))

    def test_hydro_table_and_repeated_actions_prove_same_build_without_guessing_position(self):
        catalog, text = _hydro_team()
        payload = _wiki(text, "", "旅行者/水/攻略", 126423)
        with (patch.object(guide, "_get", side_effect=[payload]) as get,
              patch.object(guide, "_weapon_index", return_value={})):
            result = guide.fetch_guide(catalog[0], catalog, cache_dir=Path())
        get.assert_called_once()
        team, = result["teams"]
        self.assertEqual(team["tag"], "旅行者·水（男） · 水伤输出")
        self.assertEqual([m["name"] for m in team["members"]], [c.name for c in catalog])
        self.assertEqual(result["priority_text"], "站场：元素战技>元素爆发　速切爆发：元素爆发>元素战技")
        self.assertEqual(result["priority"], [])

    def test_hydro_requires_matching_heading_table_four_members_and_skill_evidence(self):
        catalog, text = _hydro_team()
        for old, new in (("队伍类型=水伤输出", "队伍类型=通用"), ("默认显示|水伤输出", "默认显示|辅助"),
                         ("旅行者/水", "旅行者/冰"), ("角色|绮良良", "角色|莫娜"),
                         ("千早振", "别的技能"), (":4.", ":3."), ("上场施放扬水制流", "下场后扬水制流")):
            page = _wiki(text.replace(old, new), "", "旅行者/水/攻略", 126423)
            self.assertNotIn("teams", guide._wiki_guide(catalog[0], catalog, page))
        page = _wiki(text, "", "旅行者/水/攻略", 126423)
        self.assertNotIn("teams", guide._wiki_guide(catalog[0], catalog[:-1], page))
