"""星铁攻略离线验收。小型合成 RSC 和米游社表格，不依赖在线服务。"""

from __future__ import annotations

import json
import re
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from core.aliases import AliasResolver
from core.games.hoyo_card import merge_guide
from core.games.hsr import guide, guide_prydwen as prydwen
from core.models import CatalogEntry


def _entry(eid: str, cn: str, aid: str, element="雷", path="虚无") -> CatalogEntry:
    raw = {"avatar_id": aid, "path": path, "title": re.sub(r"（[男女]）$", "", cn)}
    return CatalogEntry(eid, cn, element=element, raw=raw, is_preview=False)


def _avatar(aid: int, cn: str, en: str, element="Thunder", path="Warlock") -> dict:
    return {"id": aid, "name": cn, "route": en, "rank": 5,
            "types": {"combatType": element, "pathType": path}}


def _player(slug, name, element="Lightning", path="Nihility"):
    return {"unitId": "1", "slug": slug, "name": name, "element": element, "path": path,
            "rarity": "5", "isReleased": True, "upcoming": False}


def _rsc(*rows) -> str:
    # 故意将跨行中文文本记录与下一条 JSON 接在一起，并切开 RSC 数据块。
    value = "1:T7,文\n字2:" + json.dumps(rows) + "\n"
    return "".join(f"self.__next_f.push({json.dumps([1, part])})" for part in (value[:20], value[20:]))


def _module(label, cells):
    html = "<table><tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr></table>"
    return {"name": label, "components": [
        {"componentId": "character_rich", "data": json.dumps({"richText": html})},
    ]}


def _link(entry: CatalogEntry):
    return (f'<span data-entry-type="entry" data-entry-id="{entry.entry_id}" '
            f'data-entry-title="{entry.name}">{entry.name}</span>')


def _stats(*rows):
    return {"className": "hsr-main-stat-build", "children": [
        {"className": "hsr-main-stat-row", "children": [
            {"children": slot},
            {"className": "hsr-main-stat-panel", "children": [
                ["$", "strong", None, {"children": value}] if i % 2 == 0 else value
                for i, value in enumerate(values)
            ]},
        ]}
        for slot, *values in rows
    ]}


class StarRailGuideTests(unittest.TestCase):
    def setUp(self):
        self.target = _entry("2300", "黄泉", "1308")
        self.catalog = [
            self.target, _entry("1", "椒丘", "1218", "火"), _entry("2", "黑天鹅", "1307", "风"),
            _entry("3", "符玄", "1208", "量子", "存护"),
        ]
        self.dicts = {
            "avatar": {"1308": _avatar(1308, "黄泉", "Acheron"), "1218": _avatar(1218, "椒丘", "Jiaoqiu", "Fire"),
                       "1307": _avatar(1307, "黑天鹅", "Black Swan", "Wind"),
                       "1208": _avatar(1208, "符玄", "Fu Xuan", "Quantum", "Knight")},
            "equipment": {"1": {"name": "行于流逝的岸", "route": "Along the Passing Shore",
                                "rank": 5, "types": {"pathType": "Warlock"}}},
            "relic": {"2": {"name": "停转的萨尔索图", "route": "Inert Salsotto", "isPlanarSuit": True},
                      "3": {"name": "死水深潜的先驱", "route": "Pioneer Diver of Dead Waters", "isPlanarSuit": False}},
        }
        self.players = [_player("acheron", "Acheron"), _player("jiaoqiu", "Jiaoqiu", "Fire"),
                        _player("black-swan", "Black Swan", "Wind"), _player("fu-xuan", "Fu Xuan", "Quantum", "Preservation")]
        self.canonical = {"rel": "canonical", "href": prydwen._BASE + "acheron"}
        self.header = {"className": "hsr-build-card-title", "children": ["Acheron", " Investment Priority"]}
        self.skills = {"aria-labelledby": "hsr-priority-skills", "children": [
            {"className": "hsr-priority-strip", "aria-label": "Ultimate > Skill = Talent > Basic"},
            {"src": prydwen._CDN + "skills/130803.webp"},
        ]}
        self.weapon = {"className": "item-cell", "children": [
            {"kind": "light-cone", "lightCone": {
                "name": "Along the Passing Shore", "slug": "along-the-passing-shore",
                "thumbnailUrl": prydwen._CDN + "light-cones/along-the-passing-shore.webp",
                "data": {"rarity": "5-star", "path": "Nihility"}}},
            {"className": "hsr-gear-badge", "children": "S1"},
        ]}
        self.planar = {"className": "item-cell", "children": [
            {"className": "hsr-set-stack set-count-1"},
            {"kind": "relic-set", "relicSet": {"slug": "inert-salsotto", "name": "Inert Salsotto",
                                                "data": {"type": "planetary"}}},
            {"src": "$undefined"},
        ]}
        self.team = {"name": "Acheron", "portraits": {"acheron": {}}, "modes": [
            {"key": "moc", "rows": [{"members": ["acheron", "jiaoqiu", "black-swan", "fu-xuan"]}]}
        ]}
        self.domestic = {"id": 2300, "title": "黄泉", "rpg_new_tmp_content": {"type": "role",
            "base": {"userInfo": {"name": "黄泉", "avatarId": "1308", "rarity": 5}}, "modules": [
            _module("光锥推荐", ['<img src="https://act-upload.mihoyo.com/sr-wiki/light.png">',
                             '<a href="/sr/wiki/content/1/detail">无边曼舞</a>']),
            _module("光锥推荐", ["推荐度★★★★★"]),
            _module("遗器推荐", ["隧洞遗器", _link(_entry("123", "死水深潜的先驱", "")) + " 四件套"]),
            _module("遗器推荐", ["※主词条", "<p>【躯干】暴击率</p><p>【脚部】速度</p>"]),
            _module("遗器推荐", ["※副词条", "双暴&gt;速度"]),
            _module("配队推荐", [_link(e) for e in self.catalog]),
        ]}}
        items = patch.object(guide, "yatta_items", side_effect=lambda game, section, **opts: self.dicts[section])
        self.addCleanup(items.stop)
        self.yatta = items.start()

    def _html(self, *parts):
        return _rsc(self.canonical, self.header, self.players, *parts)

    def _fetch(self, *parts, page=None):
        with patch.object(prydwen, "http_get_text", return_value=self._html(*parts)):
            return guide.fetch_guide(self.target, self.catalog, cache_dir=Path("."), page=page)

    def test_prydwen_build_and_team_keep_ties_and_only_first_stat_group(self):
        sub = {"aria-labelledby": "hsr-priority-substats", "children": [
            {"className": "hsr-priority-strip", "aria-label": "CRIT Rate = CRIT DMG > ATK% > SPD"}]}
        self.players[0]["defaultRole"] = "Main DPS"
        data = self._fetch(self.skills, self.weapon, self.planar, self.team, sub,
                           _stats(("Planar Sphere", "ATK% > Lightning DMG")), _stats(("Planar Sphere", "Speed")))
        self.assertEqual(data["role"], "主输出")
        self.assertEqual(data["priority"], [["终结技"], ["战技", "天赋"], ["普攻"]])
        self.assertEqual(data["main_stats"], [{"slot": "位面球", "stat": "攻击力百分比 > 雷属性伤害"}])
        self.assertEqual(data["sub_stats"], ["暴击率 = 暴击伤害", "攻击力百分比", "速度"])
        self.assertEqual(data["weapons"], [{"name": "行于流逝的岸", "note": "叠影1阶", "rarity": 5,
                                           "icon_url": prydwen._CDN + "light-cones/along-the-passing-shore.webp"}])
        self.assertEqual(data["sets"], [{"name": "停转的萨尔索图", "pieces": 2, "kind": "位面饰品"}])
        self.assertEqual([m["name"] for m in data["teams"][0]["members"]], [e.name for e in self.catalog])
        self.assertEqual(data["teams"][0]["tag"], "混沌回忆")

    def test_main_stats_and_skill_priority_keep_comparisons_through_card_merge(self):
        stats = _stats(("Body", "CRIT Rate >= CRIT DMG", None), ("Feet", "Speed ≥ ATK%"),
                       ("Planar Sphere", "Lightning DMG >= ATK%"), ("Link Rope", "ATK%"))
        sub = {"aria-labelledby": "hsr-priority-substats", "children": [
            {"className": "hsr-priority-strip", "aria-label": "SPD > HP% >= EFF RES% = DEF%"}]}
        self.skills["children"][0]["aria-label"] = "Skill >= Talent > Ultimate = Basic"
        data = self._fetch(self.skills, stats, sub)
        card = {"character": {}, "meta": {}, "skills": {"priority": [
            {"slot": s} for s in ("普攻", "战技", "终结技", "天赋")]}}
        merge_guide("hsr", self.target, self.catalog, card, data)
        self.assertEqual(card["skills"]["priority_text"], "战技 ≥ 天赋 > 终结技 = 普攻")
        self.assertFalse(any("rank" in item for item in card["skills"]["priority"]))
        self.assertEqual([item["stat"] for item in card["relics"]["main_stats"]],
                         ["暴击率 ≥ 暴击伤害", "速度 ≥ 攻击力百分比", "雷属性伤害 ≥ 攻击力百分比", "攻击力百分比"])
        self.assertEqual(card["relics"]["sub_stats"], ["速度", "生命值百分比 ≥ 效果抵抗 = 防御力百分比"])
        self.skills["children"][0]["aria-label"] = "Skill >= Unknown > Basic"
        self.assertNotIn("priority_text", self._fetch(self.skills, stats))

    def test_multiple_emphasized_values_require_an_explicit_relation(self):
        stats = _stats(("Body", "CRIT Rate", " or ", "CRIT DMG"), ("Feet", "Speed", " / ", "ATK%"),
                       ("Planar Sphere", "Lightning DMG", " >= ", "ATK%"), ("Link Rope", "Energy Regen Rate"))
        data = self._fetch(stats)
        self.assertEqual([row["stat"] for row in data["main_stats"]],
                         ["暴击率 / 暴击伤害", "速度 / 攻击力百分比", "雷属性伤害 ≥ 攻击力百分比", "能量恢复效率"])
        self.assertEqual(prydwen._stat("Outgoing Healing > HP%"), "治疗量加成 > 生命值百分比")
        for sep, alt in (("", "CRIT DMG"), (" or ", "Unknown"), (" if ", "HP%"), (" or ", {})):
            with self.subTest(sep=sep, alt=alt):
                self.assertEqual(self._fetch(_stats(("Body", "CRIT Rate", sep, alt))), {})

    def test_incomplete_stats_can_use_one_compatible_complete_table_with_source(self):
        sub = {"aria-labelledby": "hsr-priority-substats", "children": [
            {"className": "hsr-priority-strip", "aria-label": "CRIT Rate > SPD"}]}
        parts = (self.skills, self.weapon, self.planar, self.team, sub, _stats(("Feet", "SPD")))
        modules = self.domestic["rpg_new_tmp_content"]["modules"]
        # 米游社若也残缺，不能将两个不完整的表相加。
        partial = self._fetch(*parts, page=self.domestic)
        self.assertEqual(partial["main_stats"], [{"slot": "脚部", "stat": "速度"}])
        self.assertEqual(partial["source"], "Prydwen")
        modules[3] = _module("遗器推荐", ["※主词条", "【躯干】暴击率【脚部】速度【位面球】雷属性伤害【连结绳】攻击力"])
        result = self._fetch(*parts, page=self.domestic)
        self.assertEqual(len(result["main_stats"]), 4)
        self.assertNotIn("主词条", result["sources"][0]["fields"])
        self.assertEqual(result["sources"][1]["fields"], ["主词条"])
        for other in ("【脚部】生命值", "【脚部】速度【脚部】攻击力", "【脚部】速度【脚部】速度"):
            modules[3] = _module("遗器推荐", ["※主词条", f"【躯干】暴击率{other}【位面球】雷属性伤害【连结绳】攻击力"])
            self.assertEqual(self._fetch(*parts, page=self.domestic), partial)

    def test_reject_wrong_owner_wrong_form_and_preview(self):
        for obj, key, value in [
            (self.canonical, "href", prydwen._BASE + "firefly"), (self.header, "children", "Firefly Light Cone Ranking"),
            (self.players[0], "upcoming", True), (self.players[0], "isReleased", False),
            (self.players[0], "element", "Fire"), (self.players[0], "path", "Hunt"),
            (self.players[0], "rarity", "4"), (self.players[0], "name", "Acheron 2"),
            (self.dicts["avatar"]["1308"], "name", "黄泉·新"),
            (self.dicts["avatar"]["1308"], "id", 9999),
        ]:
            with self.subTest(key=key), patch.dict(obj, {key: value}):
                self.assertEqual(self._fetch(self.skills), {})
        self.yatta.reset_mock()
        self.target = replace(self.target, is_preview=True)
        self.assertEqual(self._fetch(self.skills, page=self.domestic), {})
        self.yatta.assert_not_called()

    def test_only_unambiguous_gear_and_trace_slots(self):
        self.skills["children"][1]["src"] = prydwen._CDN + "skills/131003.webp"
        self.planar["children"][0]["className"] = "hsr-set-stack set-count-2"
        self.weapon["children"][0]["lightCone"]["slug"] = "in-the-name-of-the-world"
        data = self._fetch(self.skills, self.weapon, self.planar, self.team)
        self.assertFalse(data.get("priority") or data["sets"] or data["weapons"])
        self.assertTrue(data["teams"])
        self.weapon["children"][0]["lightCone"]["slug"] = "along-the-passing-shore"
        self.dicts["equipment"]["99"] = {**self.dicts["equipment"]["1"], "name": "同名异物"}
        self.assertEqual(self._fetch(self.weapon), {})
        self.assertEqual(prydwen._stat("ATK% > Missing Value"), "")

    def test_lazy_light_cone_badge_must_match_the_item_link(self):
        cell = {"className": "item-cell", "children": {"card": self.weapon["children"][0], "children": "$Lb1"}}
        link = {"className": "hsr-gear-name", "href": "/star-rail/light-cones/along-the-passing-shore",
                "children": "Along the Passing Shore"}
        view = ["$", "span", None, {"className": "hsr-gear-item", "children": [link, self.weapon["children"][1]]}]

        def fetch():
            chunk = "b1:" + json.dumps(view) + "\n"
            html = self._html(cell) + f"self.__next_f.push({json.dumps([1, chunk])})"
            with patch.object(prydwen, "http_get_text", return_value=html):
                return guide.fetch_guide(self.target, self.catalog, cache_dir=Path("."))

        self.assertEqual(fetch()["weapons"][0]["note"], "叠影1阶")
        link["href"] = "/star-rail/light-cones/another"
        self.assertEqual(fetch(), {})

    def test_yatta_backup_icons_use_verified_ids_and_slots(self):
        self.dicts["equipment"]["1"].update(id=23024, icon="23024")
        self.dicts["relic"]["2"].update(id=306, icon="71017")
        data = self._fetch(self.weapon, self.planar)
        self.assertTrue(data["weapons"][0]["icon_url"].startswith(prydwen._CDN))
        self.assertTrue(data["weapons"][0]["icon_fallback_url"].endswith("/equipment/23024.png"))
        self.assertTrue(data["sets"][0]["icon_url"].endswith("/relic/71017.png"))
        self.dicts["equipment"]["1"]["icon"] = "23025"
        self.dicts["relic"]["2"]["icon"] = "../71017"
        data = self._fetch(self.weapon, self.planar)
        self.assertNotIn("icon_fallback_url", data["weapons"][0])
        self.assertNotIn("icon_url", data["sets"][0])

    def test_skip_incomplete_duplicated_and_unavailable_team(self):
        for members in (["acheron", "jiaoqiu", "black-swan"], ["acheron", "jiaoqiu", "black-swan", "jiaoqiu"],
                        ["acheron", "jiaoqiu", "black-swan", "unknown"]):
            with patch.dict(self.team["modes"][0]["rows"][0], members=members):
                self.assertEqual(self._fetch(self.team), {})
        self.catalog[-1] = replace(self.catalog[-1], is_preview=True)
        self.assertEqual(self._fetch(self.team), {})
        self.assertFalse(self._fetch(self.team, page=self.domestic)["teams"])

    def test_special_skills_keep_the_correct_path_and_avatar(self):
        hero = prydwen.Hero("开拓者·记忆（女）", "8008", "trailblazer-remembrance",
                            "Trailblazer • Remembrance", "Ice", "Remembrance", 5)
        icons = [{"src": prydwen._CDN + "skills/1800701.webp"}, {"src": prydwen._CDN + "skills/800701.webp"}]
        self.assertEqual(prydwen._priority("Memosprite Skill > Memosprite Talent > Ult = Basic", icons, hero),
                         [["忆灵技"], ["忆灵天赋"], ["终结技", "普攻"]])
        self.assertEqual(prydwen._priority("Elation Skill > Basic", [], hero), [])
        elation = prydwen.Hero("开拓者·欢愉（女）", "8010", "trailblazer-elation",
                              "Trailblazer • Elation", "Lightning", "Elation", 5)
        self.assertEqual(prydwen._priority("Elation Skill > Basic", [], elation),
                         [["欢愉技"], ["普攻"]])
        self.assertEqual(prydwen._priority("Elation Skill > Basic", [], replace(hero, path="Elation")), [])
        self.assertEqual(prydwen._priority("Memosprite Skill > Basic", icons, replace(hero, avatar_id="8005")), [])
        self.assertEqual(prydwen._stat("CRIT RATE = CRIT DMG"), "暴击率 = 暴击伤害")

    def test_editorial_team_is_bound_to_four_distinct_roles(self):
        target = prydwen._hero(self.target, self.dicts["avatar"])
        slugs = ["acheron", "march-7th", "march-7th-swordmaster", "fu-xuan"]
        group = {"className": "hsr-team-row", "children": [
            {"className": "hsr-team-member", "href": "/star-rail/characters/" + slug}
            for slug in slugs
        ]}
        available = dict(zip(slugs, ("黄泉", "三月七", "仙舟三月七", "符玄")))
        self.assertEqual(prydwen._teams([group], target, available), [])
        group["children"][2]["href"] = "/star-rail/characters/jiaoqiu"
        available["jiaoqiu"] = "椒丘"
        teams = prydwen._teams([group, group], target, available)
        self.assertEqual(len(teams), 1)
        self.assertEqual(teams[0]["tag"], "编辑推荐")

    def test_domestic_fallback_keeps_complete_primary_group_and_source(self):
        data = self._fetch(self.weapon, self.skills, page=self.domestic)
        self.assertEqual([w["name"] for w in data["weapons"]], ["行于流逝的岸"])
        self.assertEqual([s["name"] for s in data["sets"]], ["死水深潜的先驱"])
        self.assertEqual([s["name"] for s in data["sources"]], ["Prydwen", "米游社"])
        self.assertEqual(data["team_source"], "米游社")
        self.assertEqual(data["team_url"], data["sources"][1]["url"])
        self.assertNotIn("光锥", data["sources"][1]["fields"])
        self.assertEqual(len(data["main_stats"]), 2)
        self.assertEqual(data["sub_stats"], ["双暴＞速度"])
        with patch.dict(self.domestic, id=2674):
            self.assertEqual(self._fetch(page=self.domestic), {})
        with patch.dict(self.domestic, title="流萤"):
            self.assertEqual(self._fetch(page=self.domestic), {})

    def test_official_names_still_usable_without_dictionaries_or_invented_stars(self):
        self.yatta.side_effect = TimeoutError()
        data = self._fetch(page=self.domestic)
        self.assertEqual(data["source"], "米游社")
        self.assertEqual(data["weapons"][0]["name"], "无边曼舞")
        self.assertNotIn("rarity", data["weapons"][0])
        self.assertNotIn("priority", data)
        self.assertEqual(len(data["teams"]), 1)

    def test_absent_or_replaced_target_does_not_trigger_guide_requests(self):
        self.catalog[0] = replace(self.target, entry_id="42")
        self.assertEqual(self._fetch(self.skills, page=self.domestic), {})
        self.yatta.assert_not_called()

    @patch.object(prydwen.time, "sleep")
    def test_retry_empty_and_transient_but_not_404(self, sleep):
        with patch.object(prydwen, "http_get_text", side_effect=[TimeoutError(), _rsc({}), self._html(self.skills)]) as get:
            data = guide.fetch_guide(self.target, self.catalog, cache_dir=Path("."), proxy="http://proxy")
            self.assertEqual(data["priority"][0], ["终结技"])
            self.assertEqual(get.call_count, 3)
            self.assertEqual(get.call_args.kwargs["proxy"], "http://proxy")
            self.assertEqual(sleep.call_count, 2)
        with patch.object(prydwen, "http_get_text", side_effect=HTTPError("", 404, "missing", {}, None)) as get:
            data = guide.fetch_guide(self.target, self.catalog, cache_dir=Path("."), page=self.domestic)
            self.assertEqual(data["source"], "米游社")
            get.assert_called_once()

    def test_forms_are_explicit_and_aliases_do_not_choose_gender(self):
        aliases = AliasResolver(Path(guide.__file__).with_name("aliases.json"))
        self.assertEqual(aliases.resolve_name("Acheron"), "黄泉")
        self.assertEqual(aliases.resolve_name("饮月君"), "丹恒·饮月")
        self.assertEqual(aliases.resolve_name("巡猎三月七"), "仙舟三月七")
        self.assertEqual(aliases.resolve_name("银狼999"), "银狼LV.999")
        forms = ["开拓者·同谐（男）", "开拓者·同谐（女）"]
        self.assertCountEqual(aliases.match_candidates("开拓者·同谐", forms).ambiguous, forms)
        avatars = {"8005": _avatar(8005, "开拓者", "Trailblazer", "Imaginary", "Shaman")}
        entry = _entry("123", forms[0], "8005", "虚数", "同谐")
        self.assertEqual(prydwen._hero(entry, avatars).slug, "trailblazer-harmony")
        self.assertIsNone(prydwen._hero(replace(entry, name=forms[1]), avatars))
        wrong = _entry("123", forms[0], "8007", "虚数", "同谐")
        self.assertIsNone(prydwen._hero(wrong, {"8007": {**avatars["8005"], "id": 8007}}))
        page = {**self.domestic, "id": "123", "title": "开拓者·同谐", "summary": "角色-" + forms[1]}
        page["rpg_new_tmp_content"]["base"]["userInfo"].update(name=forms[0], avatarId="8005")
        self.assertEqual(guide._domestic(entry, [entry], page, {}), {})
