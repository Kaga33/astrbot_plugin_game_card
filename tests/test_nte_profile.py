"""异环角色身份、简中资料、加点与换版的离线回归。"""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError

from core.dict_cache import card_regressions, compute_url_hash, load_url_manifest, save_url_manifest
from core.games.nte import adapter, sources
from core.games.nte.adapter import NteAdapter, is_nte_char_missing_data
from core.games.nte.profile import NteProfiles, parse_profile
from core.games.nte.scaling import RULES, station_rate
from core.paths import GameRuntimePaths


def _fixture():
    locale = {}

    def loc(key, text):
        locale[f"ST_Player.{key}"] = text
        return {"$type": "loc", "ns": "ST_Player", "key": key, "fallback": "テスト"}

    def costs(amount, group):
        return [{"id": "gold", "name": loc("money", "甲硬币"), "amount": amount,
                 "icon": f"/assets/items/{group}/1036/gold.webp?v=abc"}]

    entry = {"id": "1036", "name": loc("name", "残虹"), "implementationStatusRaw": "implemented"}
    char = {
        **entry,
        "description": {"$type": "richText", "ref": loc("story", "曾是<hot>红字</>成员。")},
        "tags": [{"label": loc(t, t)} for t in ("输出", "主力输出", "追加攻击")],
        "portrait": "/assets/characters/portraits/1036.webp?v=a1",
        "awakeningVisual": {"background": "/assets/characters/awakening-backgrounds/1036.webp?v=b2"},
        "skills": [],
        "awakening": [],
        "growth": {"breakthroughs": [{"stage": i, "costs": costs(i, "breakthrough")} for i in range(1, 7)]},
    }
    for i, name in enumerate(("燎原", "绯影闪", "焚天烬灭舞", "饲火"), start=1):
        char["skills"].insert(0, {
            "id": f"GA_{i}", "category": {"key": str(i)}, "name": loc(f"s{i}", name),
            "icon": f"/assets/skills/1036/GA_{i}.webp?v=abc",
            "levelCosts": [{"fromLevel": j, "toLevel": j + 1, "costs": costs(i, "skills")} for j in range(1, 10)],
        })
    for i in range(1, 7):
        for key in [f"Effect{i}"] + ([f"resonance_{i}"] if i in (3, 6) else []):
            char["awakening"].insert(0, {
                "order": i, "id": key, "awakeningLevel": i if key.startswith("resonance") else None,
                "title": loc(key, f"觉醒{i}" if key.startswith("Effect") else f"共鸣{i}"),
                "description": loc("effect", "伤害提高<NumGreen>10%</>。"),
                "icon": f"/assets/awakening/1036/{key}.webp?v=abc",
            })
    return locale, entry, char


class TestNteProfile(unittest.TestCase):
    def setUp(self):
        self.locale, self.entry, self.char = _fixture()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = GameRuntimePaths.from_root(self.tmp.name, "nte")
        self.paths.ensure_dirs()

    def parse(self):
        return parse_profile(self.char, self.locale, name="残虹", cid="1036")

    def test_dynamic_awakening_and_resonance_only_use_the_matching_rate(self):
        names = {"1004": "安魂曲", "1010": "娜娜莉", "1072": "灵可", "1074": "Exe", "1090": "曳尔沐"}
        self.assertEqual({key[0] for key in RULES}, names.keys())
        for (cid, node, loc), rule in RULES.items():
            with self.subTest(name=names[cid]):
                locale, _, char = _fixture()
                name = locale["ST_Player.name"] = names[cid]
                char["id"] = cid
                effect = next(e for e in char["awakening"] if e["id"] == node)
                ns, key = loc.split(".", 1)
                effect["description"] = {"$type": "richText", "ref": {"$type": "loc", "ns": ns, "key": key}}
                locale[loc] = "效果为" + rule.phrase.replace("{0}", "<NumGreen>{0}</>") + "伤害。"
                if name == "Exe":
                    second = next(e for e in char["awakening"] if e["id"] == "Effect2")
                    second["title"] = {"$type": "loc", "ns": ns, "key": "GA_Exe_star2_name"}
                    locale[ns + ".GA_Exe_star2_name"] = "define X/Y"
                lookup = Mock(return_value="25.5")
                result = parse_profile(char, locale, name=name, cid=cid, lookup_rate=lookup)
                group = "resonances" if node.startswith("resonance") else "awakenings"
                items = result[group]
                self.assertEqual((len(result["awakenings"]), len(result["resonances"])), (6, 2))
                changed = next(item for item in items if item["node_num"] == effect["order"])
                lookup.assert_called_once_with(node, changed["title"], rule)
                self.assertIn("10级", changed["summary"])
                self.assertIn("25.5%", changed["summary"])
                self.assertTrue(result["rate_source"])
                self.assertNotIn("{0}", str(items))
                if name == "Exe":
                    self.assertEqual(result["awakenings"][1]["title"], "定义 X/Y")
                fallback = parse_profile(char, locale, name=name, cid=cid)
                self.assertTrue(fallback["rate_pending"])
                self.assertIn(rule.without_table, str(fallback[group]))
                self.assertNotIn("{0}", str(fallback[group]))
                for bad_loc, bad_value in ((loc + "_other", locale[loc]), (loc, locale[loc] + "{1}")):
                    effect["description"]["ref"]["key"] = bad_loc.split(".", 1)[1]
                    lookup.reset_mock()
                    result = parse_profile(char, {**locale, bad_loc: bad_value}, name=name, cid=cid, lookup_rate=lookup)
                    lookup.assert_not_called()
                    self.assertEqual(len(result[group]), len(items) - 1)

    def test_rate_table_binds_page_node_skill_column_level_and_cache(self):
        rule = RULES["1004", "Effect1", "Lacrimosa_SkillDes.GA_Lacrimosa_star6_des"]
        rows = json.dumps([[i / 100] for i in range(1, 12)])
        html = (
            '<title>安魂曲 - 异环信息站</title>"wgPageName":"安魂曲"<td>觉醒1：标题</td>'
            f"<script>var widgetId = 'RequiemMelee';var HEADERS = ['{rule.column}'];"
            f"var ROWS = {rows};var LEVELS = [1,2,3,4,5,6,7,8,9,10,11];</script>"
        )
        args = ("安魂曲", "Effect1", "标题", rule)
        self.assertEqual(station_rate(html, *args), "10")
        for before, after in (("安魂曲", "娜娜莉"), ("觉醒1", "觉醒2"), ("标题", "其他"),
                              ("RequiemMelee", "RequiemSkill"), (rule.column, "普通倍率"),
                              ("9,10,11", "9,11,10"), ("[0.1]", "[0.8]"), ("[0.1]", "[]")):
            with self.subTest(before=before):
                self.assertEqual(station_rate(html.replace(before, after), *args), "")
        self.assertEqual(station_rate(html + html, *args), "")
        unavailable = HTTPError("url", 404, "not found", {}, None)
        self.addCleanup(unavailable.close)
        profiles = NteProfiles(self.paths.data_dir, Mock(side_effect=[html, unavailable, unavailable]))
        self.assertEqual(profiles._rate("1004", *args), "10")
        self.assertEqual(profiles._rate("1004", *args), "10")
        self.assertEqual(profiles._rate("1004", "安魂曲", "Effect1", "其他", rule), "")

    def test_pending_rate_cannot_replace_verified_rate(self):
        old = {"character": {"name": "娜娜莉"}, "meta": {"profile_sources": ["NTE DB", "异环信息站"]}}
        new = {**old, "meta": {"profile_sources": ["NTE DB"], "nte_rate_pending": True}}
        self.assertIn("coverage_lost:awakening_rate", card_regressions(old, new, game_id="nte"))
        del new["meta"]["nte_rate_pending"]
        self.assertFalse(card_regressions(old, new, game_id="nte"))

    def test_zh_identity_order_and_complete_costs(self):
        result = self.parse()
        self.assertEqual(result["description"], "曾是红字成员。")
        self.assertEqual([w["node_num"] for w in result["awakenings"]], [1, 2, 3, 4, 5, 6])
        self.assertEqual([r["title"] for r in result["resonances"]], ["共鸣3", "共鸣6"])
        self.assertEqual(result["skills"]["Ultimate"]["name"], "焚天烬灭舞")
        self.assertEqual(result["materials"]["ascension"][0]["count"], 21)
        self.assertEqual(result["materials"]["skill_upgrade"][0]["count"], 90)
        self.char["growth"]["breakthroughs"].pop()
        self.char["skills"][0]["levelCosts"].pop()
        self.char["skills"][0]["icon"] = "/assets/skills/1020/GA_4.webp"
        self.char["awakeningVisual"]["background"] = "https://other.invalid/art.webp"
        del self.locale["ST_Player.story"]
        incomplete = self.parse()
        self.assertEqual(incomplete["materials"]["ascension"], [])
        self.assertEqual(incomplete["materials"]["skill_upgrade"], [])
        self.assertEqual(incomplete["background"], "")
        self.assertEqual(incomplete["skills"]["Support Skill"]["icon_url"], "")
        self.assertNotIn("テスト", json.dumps(incomplete, ensure_ascii=False))
        self.char["id"] = "1020"
        self.assertFalse(self.parse())
        self.char["id"] = "1036"
        self.locale["ST_Player.name"] = "哈尼娅"
        self.assertFalse(self.parse())

    def test_gamekee_incomplete_or_foreign_character_is_ignored(self):
        data = {"title": "残虹", "summary": "异能（未完成）", "content_json": []}
        self.assertEqual(sources.parse_gamekee_char_detail({"data": data}, expected_name="残虹"), {})
        data["summary"] = ""
        data["content_json"] = [{"type": "skill-info", "data": {
            "title": [{"text": "共鸣效果"}],
            "skillList": [{"desc": [{"text": "名为『哈尼娅』的旋律"}]}],
        }}]
        self.assertEqual(sources.parse_gamekee_char_detail({"data": data}, expected_name="残虹"), {})
        data["title"] = "哈尼娅"
        self.assertEqual(sources.parse_gamekee_char_detail({"data": data}, expected_name="残虹"), {})
        self.assertTrue(sources.parse_gamekee_char_detail({"data": data}, expected_name="哈尼娅")["resonances"])

    def test_background_prefers_verified_character_scene_only(self):
        base = self.parse()["background"]
        scene = "/assets/characters/costume-banners/Fashion_1036_2/background.webp?v=123"
        skin = {"id": "Fashion_1036_2", "characterId": "1020", "banner": {
            "preview": "/assets/characters/costume-banner-previews/Fashion_1036_2.webp",
            "composition": {"background": {"image": scene}},
        }}
        self.char["skins"] = [skin]
        self.assertEqual(self.parse()["background"], base)
        skin["characterId"] = "1036"
        result = self.parse()
        self.assertTrue(result["background"].endswith(scene))
        self.assertEqual(result["background_fallback"], base)
        skin["banner"]["composition"]["background"]["image"] = skin["banner"]["preview"]
        self.assertEqual(self.parse()["background"], base)

    @patch("core.games.nte.profile.time.sleep")
    def test_directory_retry_cache_and_ambiguous_name(self, sleep):
        cache = self.paths.data_dir / "cache"
        get = Mock(side_effect=[
            TimeoutError(), json.dumps(self.locale), json.dumps({"characters": [self.entry]}),
            json.dumps({"character": self.char}),
        ])
        profiles = NteProfiles(cache, get)
        first = profiles.fetch("残虹")
        self.assertEqual(first["id"], "1036")
        self.assertTrue(get.call_args.args[0].endswith("/core/characters/1036.json"))
        self.assertEqual(sleep.call_count, 1)
        missing = HTTPError("url", 404, "not found", {}, None)
        self.addCleanup(missing.close)
        unavailable = Mock(side_effect=missing)
        self.assertEqual(NteProfiles(cache, unavailable).fetch("残虹"), first)
        self.assertEqual(sleep.call_count, 1)
        profiles.tables["core/characters"]["characters"].append({**self.entry, "id": "1020"})
        self.assertEqual(profiles.fetch("残虹"), {})
        self.assertEqual(get.call_count, 4)
        with self.assertRaises(RuntimeError):
            NteProfiles(cache / "empty", unavailable).fetch("残虹")

    def test_missing_or_broken_table_retries_and_local_write_failure_keeps_data(self):
        gone = HTTPError("url", 404, "gone", {}, None)
        self.addCleanup(gone.close)
        get = Mock(side_effect=[gone, json.dumps({"forks": [{"id": "ok"}]})])
        profiles = NteProfiles(self.paths.data_dir, get)
        with patch("core.games.nte.profile.load_cached_dict", return_value={"forks": "broken"}):
            self.assertEqual(profiles._index("forks"), {})
        self.assertNotIn("core/forks", profiles.tables)
        with patch("core.games.nte.profile.save_cached_dict", side_effect=OSError("read only")):
            self.assertEqual(profiles._index("forks"), {"forks": [{"id": "ok"}]})
        self.assertEqual(profiles._index("forks"), {"forks": [{"id": "ok"}]})
        self.assertEqual(get.call_count, 2)

    def test_bwiki_identity_and_cartridge_aliases(self):
        page = {"wikitext": {"*": "{{角色图鉴\n|稀有度=S\n}}"}}
        with patch.object(sources, "bwiki_get_json", return_value={"parse": page}):
            self.assertFalse(sources.fetch_bwiki_char_detail("残虹"))
            page["title"] = " 残 虹 "
            self.assertEqual(sources.fetch_bwiki_char_detail("残虹")["name"], "残虹")
            page["wikitext"]["*"] = "{{角色图鉴\n|名称=其他人\n}}"
            self.assertFalse(sources.fetch_bwiki_char_detail("残虹"))
        data = {"query": {"pages": {"1": {"title": "卡带甲", "revisions": [{"*": "|卡带名=别名甲\n|TAG=攻击\n"}]}}}}
        cards = sources.parse_bwiki_cartridge_pages(data)
        self.assertEqual(cards["卡带甲"]["tag"], "攻击")
        self.assertEqual(cards["卡带甲"], cards["别名甲"])

    def test_cartridge_title_beats_alias_across_continuation_and_batches(self):
        def response(title, alias, tag):
            return {"query": {"pages": {"1": {
                "title": title, "revisions": [{"*": f"|卡带名={alias}\n|TAG={tag}\n"}],
            }}}}

        rows = [{"name": f"卡带{i}"} for i in range(31)]
        first = response("卡带0", "卡带30", "攻击")
        first["continue"] = {"rvcontinue": "next"}
        second = response("卡带1", "卡带0", "暴击")
        third = response("卡带30", "卡带1", "防御")
        with patch.object(sources, "bwiki_get_json", side_effect=[{}, first, second, third]) as get, \
             patch.object(sources, "parse_bwiki_cartridge_index", return_value=rows):
            cards = sources.fetch_bwiki_cartridges_index()
        self.assertEqual(get.call_args_list[2].args[0]["rvcontinue"], "next")
        self.assertEqual(get.call_args_list[3].args[0]["titles"], "卡带30")
        self.assertEqual([cards[f"卡带{i}"]["tag"] for i in (0, 1, 30)], ["攻击", "暴击", "防御"])

    def test_bwiki_catalog_continuation(self):
        page1 = {"query": {"pages": {"1": {"title": "残虹"}}}, "continue": {"gcmcontinue": "next"}}
        page2 = {"query": {"pages": {"2": {"title": "妮夏"}}}}
        with patch.object(sources, "bwiki_get_json", side_effect=[page1, page2]) as get:
            self.assertEqual(set(sources.fetch_bwiki_char_revisions()), {"残虹", "妮夏"})
            self.assertEqual(get.call_args.args[0]["gcmcontinue"], "next")

    def test_arc_level_and_localized_placeholders(self):
        profiles = NteProfiles(self.paths.data_dir, Mock())
        ref = {"$type": "loc", "key": "name"}
        profiles.tables.update({
            "locales/zh-CN": {"name": "噬心诡刃", "buff": "暴击率提高<lv>{0}</>。"},
            "core/forks": {"forks": [{"id": "fork_DemonBlade", "name": ref}]},
            "core/forks/fork_DemonBlade": {"fork": {"starEffects": [{
                "star": 5, "description": {"$type": "loc", "key": "buff"},
                "parameters": [{"values": [{"level": 1, "display": "16%"}, {"level": 5, "display": "32%"}]}],
            }]}},
        })
        self.assertEqual(profiles.arc("噬心诡刃", "5")["desc"], "暴击率提高32%。")
        self.assertNotIn("desc", profiles.arc("噬心诡刃", "1"))

    def test_no_foreign_illustrations_or_assumed_grade(self):
        html = '<img alt="哈尼娅立绘.png" src="https://patchwiki.biligame.com/images/foreign.png">'
        self.assertEqual(sources.parse_bwiki_char_images(html, "残虹")["portrait_url"], "")
        self.assertTrue(sources.parse_bwiki_char_images(html.replace("哈尼娅", "残虹"), "残虹")["portrait_url"])
        with patch.object(sources, "fetch_bwiki_char_revisions", return_value={"残虹": {"pageid": 12}}), \
             patch.object(sources, "fetch_bwiki_char_index", return_value=[]):
            entry = sources.fetch_bwiki_catalog()[0]
        self.assertEqual((entry["rarity"], entry["rarity_grade"]), (0, ""))
        for grade, number in [("A", 4), ("", 0)]:
            card, _ = sources.assemble_nte_character(
                entry, {}, {}, {"character": {"rarity": grade}}, {}, sources.load_i18n_terms(),
            )
            self.assertEqual(card["character"]["rarity"], number)
            self.assertEqual(card["character"]["rarity_grade"], grade)

    def test_team_and_personal_comparisons_do_not_mix(self):
        nodes = self.parse()["awakenings"]
        text = sources._awakening_comparison(nodes, {
            "dupe_a1": "5.07", "dupe_a1_solo": "9.46", "dupe_a2": "0", "dupe_a2_solo": "14.29",
        })
        self.assertIn("团队增益，优先 1觉", text)
        self.assertIn("个人优先 2觉、1觉", text)
        self.assertEqual([n["gain_badge"] for n in nodes[:3]], ["+5.1%", "持平", ""])
        self.assertFalse(nodes[1]["recommended"])
        self.assertIn("个人增益", sources._awakening_comparison(nodes, {"dupe_a1_solo": "9.46"}))
        self.assertEqual(nodes[0]["gain_badge"], "+9.5%")

    def test_shared_thumbnail_only_retries_failed_portrait(self):
        thumb = "https://example.org/images/yh/thumb/a/ab/n.png/30px-n.png"
        full = "https://example.org/images/yh/a/ab/n.png"
        detail = {"name": "残虹", "images": {"portrait_url": thumb}}
        manifest = {}

        def download(url, dest, **kwargs):
            if url == full and dest.name == "portrait.png":
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(url, encoding="utf-8")
            return True

        with patch.object(sources, "_download_image_png", side_effect=download):
            card, _ = sources.assemble_nte_character(
                {"name": "残虹"}, detail, {}, {}, {}, sources.load_i18n_terms(),
                game_paths=self.paths, url_manifest=manifest,
            )
        for field, expected in (("portrait_local", thumb), ("avatar_local", full)):
            rel = card["character"][field]
            self.assertEqual(manifest[rel], compute_url_hash(expected))
            self.assertEqual((self.paths.data_dir / rel).read_text(encoding="utf-8"), expected)

    def test_legacy_portrait_without_current_alternate_and_untracked_avatar(self):
        from PIL import Image

        primary = "https://example.org/n_full.webp"
        small = "https://example.org/n_small.webp"
        p = {"character": {"fullImage": primary, "thumbnailUrl": small}}
        portrait = "assets/chars/残虹/portrait.png"
        avatar = "assets/chars/残虹/avatar.png"
        for rel in (portrait, avatar):
            path = self.paths.data_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (30, 60)).save(path)
        old_avatar = (self.paths.data_dir / avatar).read_bytes()
        # 旧版曾把头像用作备用立绘，新版详情里可能已没有这个回退选项。
        manifest = {portrait: compute_url_hash(primary)}
        attempts = []
        failed = set()
        available = set()

        def download(url, dest, **kwargs):
            attempts.append((url, kwargs["force"]))
            if url not in available:
                return False
            dest.write_text(url, encoding="utf-8")
            return True

        def assemble():
            return sources.assemble_nte_character(
                {"name": "残虹"}, {}, {}, p, {}, sources.load_i18n_terms(),
                game_paths=self.paths, url_manifest=manifest, failed_urls=failed,
            )[0]["character"]

        with patch.object(sources, "_download_image_png", side_effect=download):
            self.assertEqual(assemble()["avatar_local"], avatar)
            self.assertEqual(assemble()["portrait_local"], portrait)
            self.assertCountEqual(attempts, [(primary, True), (small, True)])
            self.assertEqual(manifest, {portrait: compute_url_hash(primary)})
            self.assertEqual((self.paths.data_dir / avatar).read_bytes(), old_avatar)
            failed.clear()
            attempts.clear()
            available.update((primary, small))
            assemble()
            assemble()
            self.assertCountEqual(attempts, [(primary, True), (small, True)])
            for rel, url in ((portrait, primary), (avatar, small)):
                self.assertEqual(manifest[rel], compute_url_hash(url))
                self.assertEqual((self.paths.data_dir / rel).read_text(encoding="utf-8"), url)

    def test_alternate_image_uses_its_own_fingerprint_and_retries_primary(self):
        profile = self.parse()
        entry = {"name": "残虹"}
        primary = "https://www.prydwen.gg/portrait.webp"
        p = {"character": {"fullImage": primary}}
        manifest = {}
        offline = {primary}

        def download(url, dest, **kw):
            if url in offline:
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(url, encoding="utf-8")
            return True

        with patch.object(sources, "_download_image_png", side_effect=download):
            for i in range(3):
                if i == 1:
                    profile["portrait"] += "2"
                if i == 2:
                    offline.clear()
                card, _ = sources.assemble_nte_character(
                    entry, {}, {}, p, {}, sources.load_i18n_terms(), profile=profile,
                    game_paths=self.paths, url_manifest=manifest,
                )
                rel = card["character"]["portrait_local"]
                expected = primary if not offline else profile["portrait"]
                self.assertEqual(manifest[rel], compute_url_hash(expected))
                self.assertEqual((self.paths.data_dir / rel).read_text(encoding="utf-8"), expected)

    def test_profile_service_unavailable_keeps_verified_fallback_but_no_partial_push(self):
        entry = {"name": "残虹", "entry_id": "12"}
        bw = {"name": "残虹", "role_comment": "已核实的档案"}
        with (
            patch.dict("sys.modules", {"playwright.sync_api": MagicMock()}),
            patch.object(adapter, "fetch_bwiki_catalog", return_value=[entry]),
            patch.object(adapter, "fetch_cn_releases", return_value=[]),
            patch.object(adapter, "fetch_station_profile", return_value={}),
            patch.object(adapter, "fetch_bwiki_char_detail", return_value=bw) as detail,
            patch.object(adapter, "fetch_bwiki_dictionaries", return_value=([], {})),
            patch.object(adapter, "fetch_gamekee_entry_index", return_value={}),
            patch.object(adapter, "fetch_prydwen_nte_catalog", return_value=[]),
            patch.object(adapter, "fetch_prydwen_nte_arcs", return_value=[]),
            patch.object(adapter, "resolve_prydwen_slug", return_value=""),
            patch.object(NteProfiles, "fetch", side_effect=RuntimeError("断网")) as fetch,
            patch.object(sources, "_download_image_png", return_value=False),
            patch.object(adapter, "render_and_commit_character", return_value=(1800, 3200)) as commit,
        ):
            game = NteAdapter()
            self.assertEqual(game.sync_all(chars=["残虹"], data_dir=self.tmp.name)["updated"], 1)
            card = commit.call_args.args[2]
            self.assertEqual(card["character"]["role_comment"], bw["role_comment"])
            self.assertIn("missing_awakenings", card["meta"]["quality_issues"])
            self.assertTrue(card["meta"]["degraded"])
            self.assertFalse(game.check_guide_readiness(card).ready)
            detail.return_value = {}
            fetch.side_effect = None
            fetch.return_value = self.parse()
            self.assertEqual(game.sync_all(chars=["残虹"], data_dir=self.tmp.name)["updated"], 1)
            self.assertEqual(len(commit.call_args.args[2]["character"]["awakenings"]), 6)

    def test_arc_service_failure_does_not_remove_known_arcs(self):
        terms = sources.load_i18n_terms()
        cat = {"name": "残虹"}
        card, _ = sources.assemble_nte_character(
            cat, {}, {}, {"arcRecs": [{"arc": "Contemplative Cat", "dupes": "5"}]},
            sources.build_nte_dictionaries([cat], [], {}, terms=terms), terms,
            lookup_arc=Mock(side_effect=RuntimeError("断网")),
        )
        self.assertEqual(card["arcs"]["items"][0]["name"], "思考喵")

    def test_incomplete_legacy_awakening_is_not_ready_to_push(self):
        old = {
            "character": {"name": "残虹", "awakenings": [{"node_num": 1, "title": "瞳中深渊"}]},
            "arcs": {"items": [{"name": "思考喵"}]}, "cartridges": {"main_stats": ["暴击率"]},
            "teams": {"items": [{"name": "示例配队"}]},
        }
        state = NteAdapter().check_guide_readiness(old)
        self.assertFalse(state.ready)
        self.assertIn("missing_awakenings", state.missing_fields)
        self.assertIn("missing_esper_skills", state.missing_fields)

    def test_assembly_real_slots_rank_manifest_and_repair(self):
        profile = self.parse()
        terms = sources.load_i18n_terms()
        catalog = {"entry_id": "prydwen:zankou", "name": "残虹"}
        p = {
            "character": {"slug": "zankou", "unitId": 21, "element": "Incantation", "role": "Damage"},
            "skillPriority": [{"priority": "Ultimate > Basic = Skill > Support Skill"}],
            "arcRecs": [{"arc": "Fluff of Finesse", "percentage": "75", "dupes": "1"},
                        {"arc": "Contemplative Cat", "percentage": "85", "dupes": "5"}],
            "global_arcs": [{"name": "Contemplative Cat", "id": 13}],
            "setRecs": [{"set": "Thea's Night Tavern"}],
            "global_sets": [{"name": "Thea's Night Tavern", "id": 15}],
            "statsRecs": [{"name": "SubDPS", "console_main": "ATK %"},
                          {"name": "Default", "console_main": "Crit Rate = Crit DMG > ATK %"}],
            "teams": [{"slot_1": "zankou", "slot_2": "haniel", "slot_3": "iroi", "slot_4": "sakiri"}],
        }
        dicts = sources.build_nte_dictionaries([catalog], [], {}, terms=terms)

        def write(url, dest, **kwargs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(url, encoding="utf-8")
            return True

        def assemble():
            return sources.assemble_nte_character(
                catalog, {}, {"resonances": ["错误文案"]}, p, dicts, terms, game_paths=self.paths,
                template_hash="current", profile=profile,
            )

        with patch.object(sources, "_download_image_png", side_effect=write) as download:
            card, md = assemble()
            download.reset_mock()
            assemble()
            download.assert_not_called()
            # 还原只有 URL 指纹的旧清单。技能、背景、材料等不受旧版回退问题影响。
            path = self.paths.assets_dir / ".url_manifest.json"
            legacy = {k: v for k, v in load_url_manifest(path).items() if k.startswith("assets/")}
            save_url_manifest(path, legacy)
            assemble()
            ch = card["character"]
            expected = {ch["portrait_local"], ch["avatar_local"], ch["element_icon_local"],
                        card["arcs"]["items"][0]["icon_local"], card["cartridges"]["sets"][0]["icon_local"]}
            expected.update(m["avatar_local"] for team in card["teams"]["items"] for m in team["members"])
            self.assertCountEqual(
                [call.args[1].relative_to(self.paths.data_dir).as_posix() for call in download.call_args_list],
                expected,
            )
            download.reset_mock()
            profile["skills"]["Ultimate"]["icon_url"] += "1"
            assemble()
            self.assertEqual(download.call_count, 1)
        ch = card["character"]
        self.assertEqual(card["meta"]["profile_name"], "残虹")
        self.assertEqual(card["meta"]["quality_issues"], [])
        self.assertTrue(ch["show_bg_splash"])
        self.assertNotEqual(ch["portrait_bg_local"], ch["portrait_local"])
        self.assertTrue(all(a["icon_local"] for a in ch["awakenings"] + ch["resonances"] + card["skills"]["priority"]))
        self.assertEqual(card["skills"]["priority_text"], "极轨终结 > 普通攻击 = 变轨技能 > 援护技")
        self.assertEqual([s["rank"] for s in card["skills"]["priority"]], [1, 2, 2, 3])
        self.assertEqual(card["arcs"]["items"][0]["name"], "思考喵")
        self.assertEqual(card["cartridges"]["main_stats"], ["暴击率 = 暴击伤害", "攻击力%"])
        self.assertIn("甲硬币 × 90", md)
        self.assertIn("焚天烬灭舞", md)
        self.assertNotIn("错误文案", md)
        self.assertIn("哈尼娅", card["teams"]["items"][0]["name"])
        path = self.paths.chars_dir / "残虹.json"
        ch["awakenings"][0]["icon_local"] = ""
        path.write_text(json.dumps(card), encoding="utf-8")
        self.assertFalse(is_nte_char_missing_data(path, "current"))
        self.assertFalse(NteAdapter().needs_profile_update(card))
        card["meta"]["schema_version"] = 1
        path.write_text(json.dumps(card), encoding="utf-8")
        self.assertTrue(is_nte_char_missing_data(path, "current"))
        self.assertTrue(NteAdapter().needs_profile_update(card))
        profile["name"] = "哈尼娅"
        with self.assertRaises(ValueError):
            assemble()
