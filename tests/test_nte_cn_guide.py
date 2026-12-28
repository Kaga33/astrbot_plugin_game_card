"""国服攻略审核、图鉴身份、单角色资料版本与防降级的离线回归。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import datetime
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import quote

from core import CatalogEntry, RuntimePaths
from core.dict_cache import card_regressions, load_cached_dict
from core.games.nte import adapter, cn_guide, domestic, everness, sources
from core.games.nte.domestic import CN_TIME
from core.games.nte.profile import NteProfiles
from core.games.nte.station import _SLOTS
from core.quality import evaluate_card_quality
from core.renderer import create_jinja_env, get_template_hash
from tools import check_nte_guide
from tools.check_nte_guide import article_digest

NOTICE = "https://yh.wanmei.com/news/gamebroad/20261216/265608.html"
SKILLS = ("封锁", "诱发恐惧", "心渊的囚兽", "最后的拼图")
TITLES = ("星坠于初春的雪", "被深爱着的空壳", "相遇，然后离别", "用哭号宣告诞生", "告别童话的蜃景", "此刻，见我如我")
TEAMMATES = ("达芙蒂尔", "黑羽", "早雾", "伊洛伊")


def _profile():
    return {
        "name": "妮夏", "en_name": "Nitsa", "station": True, "element": "魂", "rarity_grade": "S",
        "tags": ["输出"], "version": "1.6", "arc_compat": "固态",
        "portrait": "https://www.ntestation.com/images/b/bf/Nitsa_Normal.png",
        "skills": {k: {"name": v, "summary": "技能说明"} for k, v in zip(_SLOTS.values(), SKILLS)},
        "passives": [{"name": t, "summary": "被动说明"} for t in ("闪将", "双将")],
        "awakenings": [{"node": f"{i}觉", "node_num": i, "title": v, "summary": "觉醒说明"}
                       for i, v in enumerate(TITLES, 1)],
        "resonances": [{"node": f"{i}觉共鸣", "node_num": i, "title": "共鸣", "summary": "共鸣说明"} for i in (3, 6)],
        "materials": {k: [{"name": "甲硬币", "count": 100}] for k in ("ascension", "skill_upgrade")},
        "console_spec": {"title": "Ⅱ型驱动特化", "effect": "每装配一个Ⅱ型驱动，使攻击力增加7.5%。"},
    }


def _detail():
    abilities = [
        {"id": "GA_Nitsa_" + kind, "type": kind, "type_name": slot, "name": label,
         "icon": "/Game/UI/UI_Icon/Skill/Nitsa_" + kind}
        for kind, slot, label in zip(everness._SLOTS, ("普通攻击", "变轨技能", "极轨终结", "「援护技」"), SKILLS)
    ]
    for i, v in enumerate(("闪将", "双将"), 1):
        abilities.append({"id": f"GA_Nitsa_Passive_{i}", "type": "passive", "type_name": "被动技能",
                          "name": v, "icon": f"/Game/UI/UI_Icon/Skill/Nitsa_Pas{i}"})
    awake = [{"name": title, "icon": f"/Game/UI/UI/player/YH_UI_juexingICON/1078_{i}"}
             for i, title in enumerate(TITLES, 1)]
    awake.insert(1, {"name": "共鸣", "icon": "/Game/UI/UI/player/YH_UI_juexingICON/1009_3"})
    return {
        "id": "1078", "name": "妮夏", "element_name": "魂", "rarity": 5, "hp": 9516, "atk": 406, "def": 542,
        "stats": [{"id_stats": key, "values": [0] * 79 + [value]}
                  for key, value in zip(everness._STATS, (9516, 406, 542, 5, 50))],
        "abilities": abilities[::-1], "awaken": awake[::-1],
    }


def _everness_client(detail, ids=("1078",)):
    return Mock(side_effect=[
        "<html></html>",
        json.dumps({"data": {"espers": [{"name": "妮夏", "id": cid} for cid in ids]}}),
        json.dumps({"data": {"esper": detail}}),
    ])


class TestDomesticGuide(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = RuntimePaths.from_data_dir(tmp.name)
        self.game = adapter.NteAdapter()
        self.paths = self.root.for_game("nte")
        self.paths.ensure_dirs()
        self.cache = self.paths.data_dir / "cache"
        self.plan = json.loads((cn_guide.GUIDES / "妮夏.json").read_text(encoding="utf-8"))
        self.entry = {"name": "妮夏", "entry_id": "cn:妮夏", "cn_notice": NOTICE, "rarity_grade": "S"}
        self.roster = {name: {"name": name, "icon_url": f"https://example.org/{i}.png"}
                       for i, name in enumerate(("妮夏", *TEAMMATES))}
        self.terms = sources.load_i18n_terms()
        self.profile = _profile()
        clock = patch.object(cn_guide, "datetime")
        clock.start().now.return_value = datetime(2026, 12, 28, 12, tzinfo=CN_TIME)
        self.addCleanup(clock.stop)

    def enrich(self, client):
        profile = _profile()
        everness.enrich_station_profile(profile, self.terms, client, proxy=None, cache_dir=self.cache)
        return profile

    def load(self, client, **kwargs):
        return cn_guide.load_guide(kwargs.get("entry", self.entry), kwargs.get("profile", self.profile),
                                   kwargs.get("roster", self.roster), get_text=client,
                                   cache_dir=self.cache, proxy=None)

    def test_localized_session_checks_owner_slot_title_and_never_uses_resonance_icons(self):
        client = _everness_client(_detail())
        p = self.enrich(client)
        calls = client.call_args_list
        self.assertEqual(calls[0].args[0], "https://everness.info/zh-Hans/espers")
        self.assertEqual(len({id(c.kwargs["cookie_jar"]) for c in calls}), 1)
        self.assertEqual(json.loads(calls[2].kwargs["body"])["variables"], {"id": "1078"})
        self.assertEqual(p["base_stats"]["攻击力"], "406")
        self.assertEqual(p["base_stats"]["暴击率"], "5%")
        self.assertTrue(all(row["icon_url"] for row in [*p["skills"].values(), *p["passives"]]))
        for row in p["awakenings"]:
            self.assertTrue(row["icon_url"].endswith(f"1078_{row['node_num']}.webp"))
        self.assertFalse(any(row.get("icon_url") for row in p["resonances"]))
        bad = _detail()
        bad["abilities"][-1].update(id="GA_Zankou_melee", icon="/Game/UI/UI_Icon/Skill/Zankou_melee")
        bad["abilities"][-2]["type_name"] = "普通攻击"
        bad["awaken"][0]["name"] = "其他觉醒"
        bad["stats"][0]["values"].pop()
        matches, stats = everness._match(bad, self.profile, "1078", self.terms)
        self.assertEqual(len(matches), 9)
        self.assertFalse(any("Zankou" in url for _, url in matches))
        self.assertFalse(stats)

    def test_mixed_id_or_ambiguous_catalog_never_enriches_even_with_cache(self):
        for key, value in (("id", "1042"), ("element_name", "光"), ("name", "残虹"), ("rarity", 4)):
            with self.subTest(key=key):
                self.assertNotIn("everness_id", self.enrich(_everness_client({**_detail(), key: value})))
        self.enrich(_everness_client(_detail()))
        self.assertNotIn("everness_id", self.enrich(_everness_client(_detail(), ("1042", "1078"))))
        self.assertNotIn("everness_id", self.enrich(_everness_client(_detail(), ("1054",))))

    def test_unrelated_broken_ability_does_not_drop_verified_stats_and_icons(self):
        detail = _detail()
        expected = everness._match(detail, self.profile, "1078", self.terms)
        detail["abilities"].extend([None, {}, {"type": "passive"}, {"type": "skill", "name": "封锁"}])
        self.assertEqual(everness._match(detail, self.profile, "1078", self.terms), expected)
        self.assertTrue(expected[0] and expected[1])

    def test_partial_or_failed_everness_reuses_only_verified_complete_cache(self):
        client = Mock(side_effect=TimeoutError())
        self.assertNotIn("everness_id", self.enrich(client))
        p = self.enrich(_everness_client(_detail()))
        partial = {**_detail(), "abilities": [], "stats": []}
        self.assertEqual(p, self.enrich(_everness_client(partial)))
        self.assertEqual(p, self.enrich(client))
        self.assertEqual(p, self.enrich(_everness_client({}, ())))
        self.assertEqual(load_cached_dict(self.cache / "everness/妮夏.json"), _detail())

    def test_game_catalog_uses_only_unique_implemented_teammates_and_matching_icons(self):
        profiles = NteProfiles(self.cache, Mock(side_effect=AssertionError))
        row = {"name": {"$type": "loc", "key": "char"}, "id": "1042", "implementationStatusRaw": "implemented",
               "likeabilityIcon": "/assets/characters/likeability/1042.webp?v=1"}
        profiles.tables = {"locales/zh-CN": {"char": "黑羽"}, "core/characters": {"characters": [row]}}
        self.assertIn("黑羽", profiles.teammate_icons())
        for entries in [[row, row], [{**row, "implementationStatusRaw": "preview"}], [{**row, "id": "1003"}]]:
            profiles.tables["core/characters"]["characters"] = entries
            self.assertEqual(profiles.teammate_icons(), {})
        profiles.get_text.assert_not_called()

    def test_bundle_requires_official_notice_and_matching_profile_no_network(self):
        client = Mock(side_effect=AssertionError)
        self.assertEqual(self.load(client), self.plan)
        self.assertFalse(self.load(client, entry={"name": "妮夏"}))
        self.assertFalse(self.load(client, entry={**self.entry, "cn_notice": NOTICE.replace("265608", "265607")}))
        self.assertFalse(self.load(client, profile={**self.profile, "id": "1009"}))
        self.assertFalse(self.load(client, profile={**self.profile, "element": "暗"}))
        self.assertFalse(self.load(client, profile={**self.profile, "version": "1.5"}))
        self.assertFalse(self.load(client, profile={**self.profile, "name": "别的角色"}))
        self.assertFalse(self.load(client, roster={"妮夏": {}}))
        client.assert_not_called()

    def test_station_links_are_single_encoded_page_names(self):
        self.assertTrue(any(link["url"].endswith("E8%3DQ") for link in cn_guide._references(self.plan)))
        for name in ("..", "妮夏/其他", "../错误"):
            self.plan["arcs"][0]["station"] = name
            with self.assertRaises(ValueError):
                cn_guide._validate(self.plan, self.entry, self.profile, self.roster)

    def test_maintenance_checks_everness_identity_and_supplements_catalog_from_nte_db(self):
        release = {"name": "妮夏", "start": "2026-12-17T11:00:00+08:00", "grade": "S"}
        entries = [CatalogEntry(entry_id="cn:妮夏", name="妮夏", raw=self.entry)]
        digests = [post["text_sha256"] for post in self.plan["articles"]]
        with (
            patch.object(check_nte_guide, "http_get_text", return_value=""),
            patch.object(check_nte_guide, "released_characters", return_value=[release]),
            patch.object(adapter.NteAdapter, "probe_catalog", return_value=entries),
            patch.object(check_nte_guide, "parse_station_profile", return_value=self.profile),
            patch.object(everness, "enrich_station_profile"),
            patch.object(NteProfiles, "load_roster"),
            patch.object(NteProfiles, "teammate_icons", return_value={n: "icon" for n in TEAMMATES}),
            patch.object(check_nte_guide, "article_digest", side_effect=digests) as digest,
        ):
            self.profile["everness_id"] = "1009"
            with self.assertRaisesRegex(ValueError, "Everness"):
                check_nte_guide.check("妮夏")
            digest.assert_not_called()
            self.profile["everness_id"] = self.plan["everness_id"]
            check_nte_guide.check("妮夏")
            self.assertEqual(digest.call_count, len(digests))

    def test_maintenance_rejects_history_disagreeing_with_original_notice(self):
        with (
            patch.object(check_nte_guide, "http_get_text", return_value=""),
            patch.object(check_nte_guide, "released_characters") as parsed,
            patch.object(adapter.NteAdapter, "probe_catalog") as probe,
            patch.object(check_nte_guide, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = datetime(2027, 2, 1, tzinfo=CN_TIME)
            for grade, hour in (("A", 11), ("S", 10)):
                parsed.return_value = [{"name": "妮夏", "grade": grade, "notice": NOTICE,
                                        "start": f"2026-12-17T{hour}:00:00+08:00"}]
                with self.assertRaisesRegex(ValueError, "历史"):
                    check_nte_guide.check("妮夏")
            probe.assert_not_called()

    def test_only_original_article_author_text_and_dates_count_in_maintenance_check(self):
        source = self.plan["articles"][0]
        opened = datetime(2026, 12, 17, 11, tzinfo=CN_TIME)
        post = {
            "@type": "DiscussionForumPosting", "headline": "异环妮夏加点",
            "url": "https://www.taptap.cn/moment/" + source["id"], "text": "妮夏的加点顺序",
            "author": {"name": source["author"], "url": "https://www.taptap.cn/user/" + source["user"]},
            "datePublished": "2026-12-17T11:01:00+08:00", "dateModified": "2026-12-18T12:00:00+08:00",
        }

        def verify(record, *, copies=1, comment=""):
            page = '<script type="application/ld+json" data-hid="moment-ld-json">' + json.dumps(record) + "</script>"
            return article_digest(page * copies + comment, name="妮夏", article=source, opened=opened,
                                  checked=datetime(2026, 12, 21).date())

        self.assertEqual(verify(post), verify(post, comment="<p>评论推荐其他装备</p>"))
        self.assertNotEqual(verify(post), verify({**post, "text": "妮夏的加点顺序有调整"}))
        for field, value in (("headline", "异环其他角色"), ("url", "../"), ("author", {**post["author"], "url": "/"}),
                             ("datePublished", "2026-12-17T10:59:00+08:00"),
                             ("dateModified", "2026-12-22T00:00:01+08:00")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify({**post, field: value})
        with self.assertRaises(ValueError):
            verify(post, copies=2)

    def test_bad_content_cannot_override_or_enter_cache(self):
        invalid = [
            ("skill_names", "普通攻击", "旧技能"), ("priority", 1, "变轨技能"),
            ("benchmark", "team", 1, "未知角色"), ("benchmark", "baseline", 0),
            ("benchmark", "nodes", 1, "dps", float("nan")), ("benchmark", "nodes", 2, "title", "其他觉醒"),
            ("benchmark", "nodes", 5, "number", 3), ("teams", 1, "members", 1, "妮夏"),
            ("teams", 0, "members", 3, "待实装"), ("teams", 0, "roles", "辅助辅助"),
            ("arcs", 0, "image", "https://example.org/a.png"), ("arcs", 0, "percent", 91.3),
            ("arcs", 1, "percent", 101), ("arcs", 0, "note", "<img>"),
            ("sets", 0, "icon", "1/2"), ("arc_video", "id", "https://example.org/"),
            ("articles", 0, "id", "错"), ("articles", []), ("checked", "2026-12-15"),
            ("articles", 0, "text_sha256", "0"),
            ("checked", "2027-01-01"), ("format", True), ("rotation", "Attack Damage"),
        ]
        with patch.object(cn_guide, "GUIDES", self.cache / "no-bundle"):
            for *keys, value in invalid:
                with self.subTest(keys=keys):
                    plan = deepcopy(self.plan)
                    current = plan
                    for key in keys[:-1]:
                        current = current[key]
                    current[keys[-1]] = value
                    self.assertFalse(self.load(Mock(return_value=json.dumps(plan))))
            for raw in ("", "NaN", "null", "[]", "{" * 2000, " " * 33000 + json.dumps(self.plan)):
                self.assertFalse(self.load(Mock(return_value=raw)))
        self.assertFalse((self.cache / "guides/妮夏.json").exists())

    def test_new_unbundled_name_exact_url_then_revalidate_offline_fallback(self):
        new = "新角色·甲"
        plan = json.loads(json.dumps(self.plan, ensure_ascii=False).replace("妮夏", new))
        self.entry["name"] = self.profile["name"] = new
        self.roster[new] = self.roster.pop("妮夏")
        get = Mock(return_value=json.dumps(plan))
        self.assertEqual(self.load(get), plan)
        self.assertEqual(get.call_args.args[0], cn_guide._PUBLIC + quote(new) + ".json")
        self.assertEqual(get.call_args.kwargs["max_bytes"], 32768)
        self.assertEqual(self.load(Mock(side_effect=TimeoutError())), plan)
        self.assertEqual(self.load(Mock(return_value=json.dumps(self.plan))), plan)
        self.profile["skills"]["Ultimate"]["name"] = "改版技能"
        self.assertFalse(self.load(Mock(side_effect=OSError())))
        self.assertEqual(load_cached_dict(self.cache / f"guides/{new}.json"), plan)
        self.assertFalse(self.load(get, entry={**self.entry, "name": "../x"}))
        get.assert_called_once()

    def test_http_size_limit_before_decoding_and_reject_invalid_utf8(self):
        with patch.object(sources, "build_opener") as create:
            read = create.return_value.open.return_value.__enter__.return_value.read
            read.return_value = b"abc"
            self.assertEqual(sources.http_get_text("https://example.org/", max_bytes=3), "abc")
            read.assert_called_once_with(4)
            for bad in (b"abcd", b"\xff"):
                with self.assertRaises(ValueError):
                    read.return_value = bad
                    sources.http_get_text("https://example.org/", max_bytes=3)

    def _sync(self, *, primary=None, online=None, on_query=False, prydwen=True, releases=None):
        def fake_png(page, env, card, out, **kwargs):
            out.write_bytes(b"fixture")
            return 1800, 3200

        def fake_asset(url, dest, **kwargs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"fixture")
            return True

        release = {"name": "妮夏", "grade": "S", "start": "2026-12-17T11:00:00+08:00", "notice": NOTICE}
        with (
            patch.dict("sys.modules", {"playwright.sync_api": MagicMock()}),
            patch.object(adapter, "fetch_bwiki_catalog", return_value=[{"name": "残虹"}]),
            patch.object(adapter, "fetch_cn_releases", releases or Mock(return_value=[release])),
            patch.object(adapter, "fetch_bwiki_dictionaries", return_value=([], {})),
            patch.object(adapter, "fetch_prydwen_nte_catalog", return_value=[
                {"slug": "nitsa", "is_upcoming": True}] if prydwen else []),
            patch.object(adapter, "fetch_prydwen_nte_arcs", return_value=[]),
            patch.object(adapter, "fetch_prydwen_nte_character", return_value={
                "character": {"slug": "nitsa"}, "dupeCalcs": {"dupe_a1": "999"},
                "skillPriority": [{"priority": "Basic Attack > Ultimate"}],
            }),
            patch.object(adapter, "fetch_gamekee_entry_index", return_value={}),
            patch.object(NteProfiles, "fetch", return_value=primary or {}),
            patch.object(NteProfiles, "teammate_icons", return_value={
                k: self.roster[k]["icon_url"] for k in TEAMMATES}),
            patch.object(NteProfiles, "arc", return_value={"icon_url": "https://example.org/icon.png"}),
            patch.object(NteProfiles, "arc_class_icon", return_value="https://example.org/class.png"),
            patch.object(adapter, "fetch_station_profile", return_value=deepcopy(self.profile)),
            patch.object(adapter, "http_get_text", online or _everness_client(_detail())),
            patch.object(sources, "_download_image_png", side_effect=fake_asset),
            patch("core.renderer.render_card_png", side_effect=fake_png),
        ):
            if on_query:
                with patch.object(self.game, "probe_catalog", wraps=self.game.probe_catalog) as probe:
                    self.game.ensure_character_card("妮夏", data_dir=self.root.data_dir)
                    probe.assert_called_once()
            else:
                result = self.game.sync_all(chars=["妮夏"], data_dir=self.root.data_dir, force=True)
                self.assertEqual(result["updated"], 1)
        card = json.loads((self.paths.chars_dir / "妮夏.json").read_text(encoding="utf-8"))
        md = (self.paths.kb_docs_dir / "妮夏.md").read_text(encoding="utf-8")
        return card, md

    def test_quick_guide_and_team_filter_use_verified_lineups(self):
        from core.quick_card import summarize
        card, _ = self._sync(prydwen=False)
        brief = summarize(self.game, card, "简").text()
        self.assertIn("核验 2026-12-28", brief)
        self.assertIn("恶魔之血", brief)
        self.assertIn("黯星增伤队", brief)
        alternative = summarize(self.game, card, "配队", "早雾").text()
        self.assertIn("伊洛伊", alternative)
        self.assertNotIn("黯星增伤队", alternative)
        self.assertIn("暂无符合", summarize(self.game, card, "配队", "黑羽").text())
        self.assertIn("请核对", summarize(self.game, card, "配队", "未知队员").text())

    def test_domestic_guide_without_prydwen_has_no_prydwen_attribution(self):
        card, _ = self._sync(prydwen=False)
        self.assertNotIn("PRYDWEN", card["meta"]["profile_sources"])
        self.assertTrue(self.game.check_guide_readiness(card).ready)
        self.assertFalse(self.game.block_incomplete_push(card))

    def test_cold_query_after_rotation_then_repair_profile_missing_notice(self):
        def query():
            everness_client = _everness_client(_detail())
            def get(url, **kwargs):
                if url == domestic.NEWS + "index.html":
                    raise TimeoutError()
                return everness_client(url, **kwargs)

            with patch.object(domestic, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2027, 2, 1, tzinfo=CN_TIME)
                card, _ = self._sync(online=get, on_query=True, prydwen=False, releases=domestic.fetch_cn_releases)
            self.assertEqual(card["meta"]["cn_notice"], NOTICE)
            self.assertEqual(card["meta"]["everness_id"], "1078")
            self.assertTrue(card["meta"]["cn_guide"])
            self.assertTrue(self.game.check_guide_readiness(card).ready)
            self.assertFalse((self.cache / "cn_releases.json").exists())
            return card

        old = query()
        for key in ("cn_notice", "cn_guide", "cn_guide_revision"):
            old["meta"].pop(key)
        old["meta"]["profile_checked_at"] = int(time.time())
        path = self.paths.chars_dir / "妮夏.json"
        png = self.paths.cards_dir / "妮夏.png"
        path.write_text(json.dumps(old), encoding="utf-8")
        with patch.object(domestic, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2027, 2, 1, tzinfo=CN_TIME)
            self.assertTrue(self.game.cached_card_state(self.paths, png).repair_on_query)
            with patch.object(cn_guide, "revision", return_value="some-file"):
                self.assertFalse(cn_guide.changed({"character": {"name": "绘莉"}}))
        query()
        self.assertFalse(self.game.cached_card_state(self.paths, png).repair_on_query)

    def test_preview_becomes_verified_guide_with_separate_benchmarks_and_sources(self):
        card, md = self._sync()
        self.assertTrue(self.game.check_guide_readiness(card).ready)
        self.assertFalse(self.game.needs_profile_update(card))
        self.assertNotIn("profile_checked_at", card["meta"])
        self.assertEqual(card["meta"]["quality_issues"], [])
        self.assertEqual(card["meta"]["cn_guide_revision"], cn_guide.revision("妮夏"))
        benchmark = card["meta"]["cn_guide"]["benchmark"]
        self.assertEqual((benchmark["version"], benchmark["baseline"]), ("3.29", 143771.11))
        self.assertEqual([node["dps"] for node in benchmark["nodes"]],
                         [155614.49, 144282.27, 150189.86, 151844.07, 143771.11, 149159.87])
        self.assertEqual([x["gain_badge"] for x in card["character"]["awakenings"]],
                         ["+8.24%", "+0.36%", "+4.46%", "+5.62%", "持平", "+3.75%"])
        self.assertEqual([r["rank"] for r in card["skills"]["priority"]], [1, 2, 3, 4])
        self.assertEqual([a.get("comparison_pct") for a in card["arcs"]["items"]],
                         [None, 89.73, 87.62, 87.02, 86.24, 85.53, 84.01])
        self.assertEqual(len({s["icon_local"] for s in card["cartridges"]["sets"]}), 2)
        self.assertEqual([t["members"][-1]["role"] for t in card["teams"]["items"]], ["辅助", "治疗"])
        self.assertIn("BV1Z9m9zQEu7/?t=168", md)
        self.assertEqual(md.count("https://www.taptap.cn/moment/"), 4)
        self.assertIn("https://www.ntetools.com/dps/", md)
        self.assertIn("155,614.49", md)
        page = create_jinja_env().get_template("card_nte.html").render(**card)
        for text in (page, md):
            for expected in ("1觉、4觉、3觉", "推荐手法", "143,771.11", "心渊的囚兽", "暴击率", "达芙蒂尔", "治疗续航队",
                             "战力云", "e8=Q#", "89.73%", "莫凡的退休生活", "Ⅱ型驱动特化", "TapTap"):
                self.assertIn(expected, text)
            self.assertNotIn("待补", text)
            self.assertNotIn("999%", text)
        self.assertIn("抗打断、回血、增防", page)
        self.assertEqual(len(list(self.paths.chars_dir.glob("*.json"))), 1)

    def test_rechecked_simulator_refreshes_a_complete_guide_once_without_changing_gains(self):
        previous = deepcopy(self.plan)
        previous["checked"] = "2026-12-21"
        previous["benchmark"]["version"] = "2.33"
        with patch.object(cn_guide, "_bundled", return_value=json.dumps(previous, ensure_ascii=False).encode()):
            old, _ = self._sync()
            self.assertTrue(self.game.check_guide_readiness(old).ready)
            self.assertFalse(self.game.needs_profile_update(old))
        self.assertTrue(self.game.needs_profile_update(old))
        current, md = self._sync(on_query=True)
        self.assertEqual(current["meta"]["cn_guide"]["checked"], "2026-12-28")
        self.assertIn("异环战力云 V3.29", md)
        self.assertNotIn("异环战力云 V2.33", md)
        self.assertEqual(current["character"]["awakenings"], old["character"]["awakenings"])
        self.assertFalse(self.game.needs_profile_update(current))
        with patch.object(self.game, "probe_catalog") as probe, patch.object(self.game, "sync_all") as sync:
            self.game.ensure_character_card("妮夏", data_dir=self.root.data_dir)
            probe.assert_not_called()
            sync.assert_not_called()

    def test_new_bundle_bypasses_pending_cooldown_without_template_change_then_reuses_png(self):
        p = self.paths.cards_dir / "妮夏.png"
        p.write_bytes(b"old")
        jp = self.paths.chars_dir / "妮夏.json"
        old = {
            "character": {"name": "妮夏", "element": "魂"},
            "skills": {"priority": [{"name": "封锁"}]},
            "meta": {"cn_notice": NOTICE, "guide_pending": True, "profile_checked_at": int(time.time()),
                     "template_hash": get_template_hash(self.game.get_template_path())},
        }
        jp.write_text(json.dumps(old), encoding="utf-8")
        state = self.game.cached_card_state(self.paths, p)
        self.assertFalse(state.needs_render)
        self.assertTrue(state.repair_on_query)
        with patch.object(self.game, "probe_catalog") as probe:
            self.game.ensure_character_card("妮夏", allow_online_sync=False, data_dir=self.root.data_dir)
            probe.assert_not_called()
        self.assertEqual(p.read_bytes(), b"old")
        card, _ = self._sync(on_query=True)
        self.assertTrue(self.game.check_guide_readiness(card).ready)
        self.assertEqual(p.read_bytes(), b"fixture")
        with patch.object(self.game, "probe_catalog") as probe:
            self.game.ensure_character_card("妮夏", data_dir=self.root.data_dir)
            probe.assert_not_called()
        with patch.object(cn_guide, "revision", return_value="changed"):
            self.assertTrue(self.game.cached_card_state(self.paths, p).repair_on_query)

    def test_unbundled_profile_picks_up_published_guide_after_cooldown_and_survives_outage(self):
        def server(payload):
            return Mock(side_effect=[*list(_everness_client(_detail()).side_effect), payload])

        png = self.paths.cards_dir / "妮夏.png"
        jp = self.paths.chars_dir / "妮夏.json"
        with patch.object(cn_guide, "GUIDES", self.cache / "no-bundle"):
            pending, _ = self._sync(online=server(TimeoutError()))
            self.assertTrue(pending["meta"]["guide_pending"])
            self.assertFalse(self.game.cached_card_state(self.paths, png).repair_on_query)
            pending["meta"]["profile_checked_at"] = int(time.time()) - 4 * 3600 - 1
            jp.write_text(json.dumps(pending), encoding="utf-8")
            self.assertTrue(self.game.cached_card_state(self.paths, png).repair_on_query)
            source = server(json.dumps(self.plan))
            ready, md = self._sync(online=source, on_query=True)
            self.assertEqual(source.call_args.args[0], cn_guide._PUBLIC + quote("妮夏") + ".json")
            self.assertTrue(self.game.check_guide_readiness(ready).ready)
            self.assertFalse(self.game.cached_card_state(self.paths, png).needs_profile)
            self.assertFalse(card_regressions(pending, ready, game_id="nte"))
            cached, offline_md = self._sync(online=Mock(side_effect=TimeoutError()))
            self.assertTrue(self.game.check_guide_readiness(cached).ready)
            self.assertEqual(cached["meta"]["cn_guide"], ready["meta"]["cn_guide"])
            self.assertEqual(offline_md, md)

    def test_missing_art_or_changed_profile_is_not_a_ready_guide_and_obeys_cooldown(self):
        partial, _ = self._sync(online=Mock(side_effect=TimeoutError()))
        self.assertTrue(partial["meta"]["guide_pending"])
        self.assertTrue(partial["meta"]["cn_assets_pending"])
        self.assertFalse(self.game.check_guide_readiness(partial).ready)
        self.assertTrue(self.game.cached_card_state(self.paths, self.paths.cards_dir / "妮夏.png").profile_checked_recently)
        fresh, _ = self._sync()
        self.assertTrue(self.game.check_guide_readiness(fresh).ready)
        self.assertIn("coverage_lost:guide", card_regressions(fresh, partial, game_id="nte"))
        edited = deepcopy(fresh)
        edited["meta"].pop("cn_notice")
        edited["meta"].pop("cn_guide")
        for a in edited["character"]["awakenings"]:
            a["gain_badge"] = "推荐"
        for a in edited["arcs"]["items"]:
            a.pop("comparison_pct", None)
        edited["arcs"]["items"][0]["comparison_pct"] = 100
        self.assertIn("coverage_lost:guide", card_regressions(fresh, edited, game_id="nte"))
        edited = deepcopy(fresh)
        for t in edited["teams"]["items"]:
            for m in t["members"]:
                m.pop("avatar_local")
        self.assertIn("coverage_lost:icons:teammates", card_regressions(fresh, edited, game_id="nte"))
        edited["skills"]["rotation"] = "Attack Damage"
        self.assertIn("english_leak:skill_rotation", evaluate_card_quality("nte", edited))

    def test_missing_teammate_art_keeps_guide_pending_without_losing_identified_skills(self):
        for name in TEAMMATES:
            self.roster[name]["icon_url"] = ""
        card, _ = self._sync()
        self.assertTrue(card["meta"]["cn_assets_pending"])
        self.assertTrue(card["meta"]["guide_pending"])
        self.assertFalse(self.game.check_guide_readiness(card).ready)
        self.assertTrue(all(not m.get("avatar_local") for team in card["teams"]["items"]
                            for m in team["members"] if m["name"] != "妮夏"))

    def test_null_cartridge_sets_keep_bundled_guide_pending_even_on_old_cards(self):
        custom = self.root.overrides_dir / "nte/妮夏.json"
        custom.parent.mkdir(parents=True, exist_ok=True)
        custom.write_text('{"cartridges":{"sets":null}}', encoding="utf-8")
        card, _ = self._sync()
        self.assertTrue(card["meta"]["cn_guide"])
        self.assertEqual(card["meta"]["cn_guide_revision"], cn_guide.revision("妮夏"))
        self.assertIsNone(card["cartridges"]["sets"])
        self.assertTrue(card["meta"].pop("guide_pending"))
        # 旧缓存可能没有待补标记，判定须独立核查卡带及效果，保留已有词条。
        for sets, reason in ((None, "cartridge_set"), ([None], "cartridge_effects")):
            with self.subTest(sets=sets):
                card["cartridges"]["sets"] = sets
                self.assertIn("空幕卡带与词条", sources.build_nte_kb_markdown(card))
                self.assertTrue(self.game.needs_profile_update(card))
                readiness = self.game.check_guide_readiness(card)
                self.assertFalse(readiness.ready)
                self.assertIn(reason, readiness.missing_fields)
                self.assertTrue(self.game.block_incomplete_push(card))

    def test_verified_icons_appear_in_profile_without_suggesting_a_skill_priority(self):
        with patch.object(cn_guide, "load_guide", return_value={}):
            card, _ = self._sync()
        self.assertTrue(card["meta"]["guide_pending"])
        self.assertFalse(card["skills"]["priority_text"])
        page = create_jinja_env().get_template("card_nte.html").render(**card)
        self.assertIn("异能技能说明", page)
        self.assertNotIn("异能技能加点推荐", page)
        self.assertIn("profile-columns", page.split("<body", 1)[-1])
        self.assertIn(">被动技能</h2>", page)
        for passive in card["skills"]["passives"]:
            self.assertEqual(page.count(passive["icon_local"]), 1)
        for skill in card["skills"]["priority"]:
            self.assertTrue(skill["icon_local"])
            self.assertIn(skill["icon_local"], page)

    def test_switch_to_implemented_database_keeps_arc_badge_and_overrides(self):
        full, _ = self._sync()
        native = self.enrich(_everness_client(_detail()))
        for key in ("arc_compat", "station", "everness_id", "console_spec"):
            native.pop(key)
        native["id"] = "1078"
        partial = {**native, "awakenings": native["awakenings"][:-1]}
        self.assertTrue(adapter._select_cn_profile(partial, self.profile)["station"])
        self.assertIs(adapter._select_cn_profile(partial, {**self.profile, "element": "暗"}), partial)
        # 角色图鉴已收录，信息站暂不可用，类型图标仍能由审核过的适配类型恢复。
        self.profile = {}
        custom = self.root.overrides_dir / "nte/妮夏.json"
        custom.parent.mkdir(parents=True, exist_ok=True)
        custom.write_text(json.dumps({"skills": {"rotation": "本地手法"}}), encoding="utf-8")
        current, md = self._sync(primary=native)
        self.assertTrue(current["character"]["arc_icon_local"])
        self.assertEqual(current["skills"]["rotation"], "本地手法")
        self.assertIn("本地手法", md)
        self.assertNotIn("变轨三连", md)
        self.assertFalse(card_regressions(full, current, game_id="nte"))
