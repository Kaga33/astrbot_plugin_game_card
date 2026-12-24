"""异环国服开放时间、已知资料、国际服追平及巡检推送的离线回归。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch

from core import CatalogEntry, PushStateStore, RuntimePaths, UpdateScheduler
from core.dict_cache import card_regressions, load_cached_dict, save_cached_dict
from core.games.nte import adapter, cn_guide, domestic, sources
from core.games.nte.adapter import NteAdapter
from core.games.nte.domestic import NEWS, fetch_cn_releases, merge_cn_releases, released_characters
from core.games.nte.station import fetch_station_profile, parse_station_profile
from core.renderer import create_jinja_env

NOTICE = NEWS + "20261216/265608.html"
NOW = datetime(2026, 12, 17, 3, tzinfo=timezone.utc)
INDEX = """
<a href="/news/gamebroad/20261216/265608.html"><h2>《异环》1.6版本「测试」更新公告</h2></a>
<a href="https://invalid.example/news/gamebroad/20261216/265611.html"><h2>《异环》1.6版本更新公告</h2></a>
<a href="/news/gamebroad/20261215/265600.html"><h2>《异环》1.6版本前瞻</h2></a>
"""
ARTICLE = """
更新维护时间：2026年12月17日06:00 - 11:00
● 全新限定S级角色「<b>妮夏</b>」
开放时间：12月17日版本更新后-1月7日05:59
棋盘说明：可通过「测试」限定棋盘获得S级角色「妮夏」。同时，A级角色「薄荷」也会出现。
● 全新限定S级弧盘「测试弧盘」开放时间：12月17日版本更新后
● 绘莉在剧情中登场。<script>全新限定S级角色「绘莉」</script>
"""
UPCOMING = [{"slug": s, "is_upcoming": True} for s in ("nitsa", "ellie")]


def _table(rows):
    return "<table>" + "".join("<tr>" + "".join(f"<td>{x}</td>" for x in row) + "</tr>" for row in rows) + "</table>"


def _station():
    info = _table([
        ["姓名", "妮夏（中）<br />Nitsa（英）"], ["属性", "魂"], ["弧盘适配", "固态"],
        ["战斗定位", "输出：主力输出"], ["实装版本", "1.6上半版本"], ["异能", "可塑性自我"],
    ]).replace("<table>", '<table class="ci-infotemp-table">')
    text = ('<title>妮夏 - 异环信息站</title><script>{"wgPageName":"妮夏"}</script>'
            '<a href="/images/b/bf/Nitsa_Normal.png"></a>' + info + "妮夏是游戏中的S级可操作角色。"
            "<h1>角色介绍</h1><p>角色档案正文。</p>")
    for slot, title in zip(("普通攻击", "变轨技能", "极轨终结", "援护技"), ("封锁", "诱发恐惧", "心渊的囚兽", "最后的拼图")):
        text += f"<h3>{slot}：{title}</h3>" + _table([
            [title, '获得<span data-simple-tooltip="说明文字<p>&lt;/p&gt;">「逸散思绪」</span>。'],
        ])
    text += "<h3>被动技能</h3>" + _table([["被动甲", "伤害提高。"]])
    text += "<h3>觉醒效果</h3>" + _table([[f"觉醒{i}：效果{i}", f"提高伤害{i}%。"] for i in range(1, 7)])
    text += "<h3>共鸣效果</h3>" + _table([[f"{i}次觉醒后额外获得：<br />共鸣{i}", "技能等级提高。"] for i in (3, 6)])
    text += '<h3>觉醒原画</h3><a href="/images/7/78/NitsaAwaken.png"></a>'
    text += "<h1>角色突破材料</h1><th>等级</th><th>突破等级</th><th>甲硬币</th><th>异象掉落材料</th><th>角色突破材料</th>"
    text += _table([[i * 10 + 10, i, 25000 * i, "悬想幻妄*2", "无" if i == 1 else "护巢残片*3"] for i in range(1, 7)])
    text += "<h3>常规技能</h3><th>等级</th><th>突破等级</th><th>甲硬币</th><th>异能升级材料</th><th>异象掉落材料</th><th>周本材料</th>"
    text += _table([[i, 2, 2000, "材料甲*2", "材料乙*1", "无" if i < 6 else "花籽*3"] for i in range(1, 10)])
    return text + "<h3>被动技能</h3>" + _table([[1, 1, 100000, "材料甲*3"]])


class TestNteDomestic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = RuntimePaths.from_data_dir(tmp.name)
        self.paths = self.root.for_game("nte")
        self.paths.ensure_dirs()
        self.cache = self.paths.data_dir / "cache"
        self.game = NteAdapter()

    def test_calendar_requires_same_character_board_and_opening_in_china(self):
        self.assertEqual(released_characters(ARTICLE, NOTICE, NOW - timedelta(seconds=1)), [])
        self.assertEqual(released_characters(ARTICLE, NOTICE, NOW, delayed=True), [])
        self.assertEqual([x["name"] for x in released_characters(ARTICLE, NOTICE, NOW)], ["妮夏"])
        for article in (
            ARTICLE.replace("获得S级角色「妮夏」", "获得S级角色「绘莉」"),
            ARTICLE.replace("全新限定", "复刻限定"), ARTICLE.replace("12月17日", "13月17日"),
            ARTICLE.replace("开放时间", "预计开放时间"),
        ):
            self.assertFalse(released_characters(article, NOTICE, NOW))
        self.assertFalse(released_characters(ARTICLE, NOTICE.replace("wanmei.com", "example.com"), NOW))
        future = ARTICLE.replace("12月17日版本更新后", "01月7日10:00")
        self.assertFalse(released_characters(future, NOTICE, NOW))
        self.assertEqual(released_characters(future, NOTICE, datetime(2027, 1, 7, 2, tzinfo=timezone.utc))[0]["name"], "妮夏")

    def test_year_rollover_delay_scope_and_version_notice_priority(self):
        later = datetime(2027, 3, 1, tzinfo=timezone.utc)
        for posted, date in (("20261130", "1月2日"), ("20261229", "2月1日")):
            page = ARTICLE.replace("12月17日版本更新后", date + "10:00")
            rows = released_characters(page, NOTICE.replace("20261216", posted), later)
            self.assertTrue(rows[0]["start"].startswith("2027-"))
        index = INDEX + "".join(
            f'<a href="{NEWS}202612{day}/1.html"><h2>《异环》12月{day}日停服维护公告</h2></a>'
            for day in (18, 19)
        ) + f'<a href="{NEWS}20261219/2.html"><h2>延迟开服公告</h2></a>'
        http = Mock(side_effect=lambda url, **kw: {NEWS + "index.html": index, NOTICE: ARTICLE}.get(url, ""))
        args = dict(proxy=None, cache=self.cache / "cn_releases.json", timeout=1)
        self.assertEqual(fetch_cn_releases(http, **args, now=NOW + timedelta(days=2)),
                         released_characters(ARTICLE, NOTICE, NOW))
        self.assertEqual(http.call_count, 3)

    def test_january_board_after_update_maintenance_needs_matching_end_time(self):
        # 合成未来维护公告。前瞻长图只给出日期，测试里的维护时分不代表实际开服时间。
        article = (ARTICLE.replace("2026年12月17日", "2027年1月7日")
                   .replace("12月17日版本更新后", "1月7日更新维护后")
                   .replace("妮夏", "绘莉").replace("1月7日05:59", "1月28日05:59"))
        start = datetime(2027, 1, 7, 3, tzinfo=timezone.utc)
        url = NOTICE.replace("20261216", "20270106")
        self.assertFalse(released_characters(article, url, start - timedelta(seconds=1)))
        self.assertFalse(released_characters(article, url, start, delayed=True))
        self.assertFalse(released_characters(article.replace("维护时间", "未知时间"), url, start))
        self.assertEqual([r["name"] for r in released_characters(article, url, start)], ["绘莉"])

    def test_only_verified_releases_persist_and_no_network_on_other_hosts(self):
        http = Mock(side_effect=lambda url, **kw: {NEWS + "index.html": INDEX, NOTICE: ARTICLE}[url])
        args = dict(proxy=None, cache=self.cache / "cn_releases.json", now=NOW, timeout=1)
        entries = fetch_cn_releases(http, **args)
        self.assertEqual(http.call_count, 2)
        self.assertFalse(args["cache"].exists())
        self.assertEqual(fetch_cn_releases(http, persist=True, **args), entries)
        http.side_effect = OSError("断网")
        self.assertEqual(fetch_cn_releases(http, **args), entries)
        self.assertFalse(fetch_cn_releases(http, **{**args, "now": NOW - timedelta(minutes=1)}))
        merged = merge_cn_releases([{"entry_id": "871", "name": "妮夏", "update_at": "old"}], entries)
        self.assertEqual([(i["entry_id"], i["update_at"]) for i in merged], [("871", "old")])
        self.assertEqual(merged[0]["cn_released_at"], entries[0]["start"])

    def test_historical_release_after_notice_rotation_is_read_only_and_catalog_scoped(self):
        # 合成后续公告挤出 1.6。两篇公告的预算不变，不读取攻略或额外请求原公告。
        later = datetime(2027, 3, 1, tzinfo=timezone.utc)
        version, maintenance = NEWS + "20270127/1.html", NEWS + "20270217/2.html"
        index = (INDEX + f'<a href="{version}"><h2>《异环》1.7版本更新公告</h2></a>'
                 + f'<a href="{maintenance}"><h2>《异环》2月18日停服维护公告</h2></a>')
        pages = {NEWS + "index.html": index, version: "", maintenance: ""}
        cache = self.cache / "cn_releases.json"
        with (
            patch.object(domestic, "datetime", wraps=datetime) as clock,
            patch.object(adapter, "http_get_text", side_effect=lambda url, **kw: pages[url]) as http,
            patch.object(adapter, "fetch_bwiki_catalog", return_value=[{"name": "残虹"}]) as bw,
            patch.object(adapter, "fetch_prydwen_nte_catalog", return_value=UPCOMING) as international,
            patch.object(cn_guide, "_bundled", side_effect=AssertionError("阶段一不得读取攻略")),
        ):
            clock.now.return_value = later

            def probe():
                http.reset_mock()
                entries = self.game.probe_catalog_for_runtime(runtime_paths=self.root)
                self.assertEqual([c.args[0] for c in http.call_args_list], list(pages))
                self.assertIn("残虹", [e.name for e in entries])
                row, = [e for e in entries if e.name == "妮夏"]
                self.assertEqual(row.raw["cn_notice"], NOTICE)
                self.assertTrue(row.raw["cn_historical"])
                self.assertEqual(row.released_at, "2026-12-17T11:00:00+08:00")
                return row

            self.assertEqual(probe().entry_id, "cn:妮夏")
            international.side_effect = TimeoutError()
            self.assertEqual(probe().entry_id, "cn:妮夏")
            international.side_effect = None
            international.return_value = [{"slug": "nitsa", "is_upcoming": False, "updatedAt": "p1"}]
            row = probe()
            self.assertEqual((row.entry_id, row.update_at), ("prydwen:nitsa", "p1"))
            bw.return_value.append({"name": "妮夏", "entry_id": "157", "update_at": "b2"})
            row = probe()
            self.assertEqual((row.entry_id, row.update_at), ("157", "b2"))
            bw.return_value = []
            with self.assertRaises(RuntimeError):
                self.game.probe_catalog_for_runtime(runtime_paths=self.root)
        self.assertFalse(cache.exists())

    def test_history_cannot_replace_empty_or_conflicting_primary_catalog_in_either_stage(self):
        for rows, error in (
            ([], RuntimeError),
            ([{"entry_id": "1", "name": "妮夏"}, {"entry_id": "2", "name": "妮·夏"}], ValueError),
            ([{"entry_id": "1", "name": "妮夏"}, {"entry_id": "1", "name": "残虹"}], ValueError),
        ):
            with self.subTest(rows=rows), patch.object(adapter, "fetch_bwiki_catalog", return_value=rows), \
                    patch.object(adapter, "fetch_prydwen_nte_catalog") as prydwen, \
                    patch.object(adapter, "fetch_bwiki_dictionaries") as dictionaries, \
                    patch.object(adapter, "fetch_cn_releases") as notices:
                with self.assertRaises(error):
                    self.game.probe_catalog_for_runtime(runtime_paths=self.root)
                with self.assertRaises(error):
                    self.game.sync_all(chars=["妮夏"], data_dir=self.root.data_dir)
                prydwen.assert_not_called()
                dictionaries.assert_not_called()
                notices.assert_not_called()

    def test_historical_release_respects_opening_delay_and_live_cache_priority(self):
        cache = self.cache / "cn_releases.json"
        args = dict(proxy=None, timeout=1, cache=cache)
        offline = Mock(side_effect=OSError())
        self.assertFalse(fetch_cn_releases(offline, **args, now=NOW - timedelta(seconds=1)))
        row, = fetch_cn_releases(offline, **args, now=NOW, persist=True)
        self.assertEqual((row["name"], row["grade"], row["notice"]), ("妮夏", "S", NOTICE))
        delayed = f'<a href="{NEWS}20261217/1.html"><h2>延迟开服公告</h2></a>'
        self.assertFalse(fetch_cn_releases(Mock(return_value=delayed), **args, now=NOW))
        self.assertFalse(fetch_cn_releases(offline, **args, now=NOW + timedelta(days=1), persist=True))
        self.assertFalse(cache.exists())  # 不将随包回退另存成当轮抓取的公告。
        http = Mock(side_effect=lambda url, **kw: {
            NEWS + "index.html": INDEX, NOTICE: ARTICLE.replace("11:00", "12:00"),
        }[url])
        self.assertFalse(fetch_cn_releases(http, **args, now=NOW))
        live = fetch_cn_releases(http, **args, now=NOW + timedelta(days=1), persist=True)
        self.assertEqual(live, [{"name": "妮夏", "grade": "S", "notice": NOTICE,
                                 "start": "2026-12-17T12:00:00+08:00"}])
        self.assertEqual(fetch_cn_releases(offline, **args, now=NOW + timedelta(days=2)), live)

    def test_corrected_opening_overrides_only_the_same_notice_in_history_and_cache(self):
        old = released_characters(ARTICLE, NOTICE, NOW)[0]
        other = {**old, "name": "合成甲"}
        page = ARTICLE.replace("12月17日版本更新后", "12月19日11:00")
        pages = {NEWS + "index.html": INDEX, NOTICE: page}
        http = Mock(side_effect=lambda url, **kw: pages[url])
        offline = Mock(side_effect=TimeoutError())
        before = NOW + timedelta(days=1)
        after = NOW + timedelta(days=2)
        for warm in (False, True):
            with self.subTest(warm=warm):
                cache = self.cache / f"correction-{warm}" / "cn_releases.json"
                args = dict(proxy=None, timeout=1, cache=cache)
                if warm:
                    save_cached_dict(cache, {"releases": [old, other]})
                expected = [other] if warm else []
                initial = cache.read_bytes() if warm else None
                self.assertEqual(fetch_cn_releases(http, **args, now=before), expected)
                self.assertEqual(cache.read_bytes() if cache.exists() else None, initial)
                self.assertEqual(fetch_cn_releases(offline, **args, now=after + timedelta(days=1)), expected)
                self.assertEqual(fetch_cn_releases(http, **args, now=before, persist=True), expected)
                if warm:
                    self.assertEqual(load_cached_dict(cache)["releases"], expected)
                else:
                    self.assertFalse(cache.exists())
                self.assertEqual(fetch_cn_releases(offline, **args, now=after - timedelta(seconds=1)), expected)
                updated = expected + released_characters(page, NOTICE, after)
                self.assertEqual(fetch_cn_releases(http, **args, now=after, persist=True), updated)
                self.assertEqual(load_cached_dict(cache), {"releases": updated})
                self.assertEqual(fetch_cn_releases(offline, **args, now=after), updated)

        # 同名其他公告独立核实，不能被旧地址的改期覆盖。未开放的新棋盘也不入缓存。
        cache = self.cache / "elsewhere.json"
        other_notice = {**old, "notice": NEWS + "20261217/1.html"}
        save_cached_dict(cache, {"releases": [other_notice]})
        self.assertEqual(fetch_cn_releases(http, proxy=None, cache=cache, timeout=1, now=before), [other_notice])
        pages[NOTICE] = page.replace("妮夏", "绘莉")
        cache = self.cache / "unreleased.json"
        fetch_cn_releases(http, proxy=None, cache=cache, timeout=1, now=before, persist=True)
        self.assertFalse(cache.exists())

    def test_delayed_maintenance_blocks_the_cached_opening_on_the_same_day(self):
        cache = self.cache / "cn_releases.json"
        old = released_characters(ARTICLE, NOTICE, NOW)[0]
        save_cached_dict(cache, {"releases": [old]})
        delayed = f'<a href="{NEWS}20261217/1.html"><h2>延迟开服公告</h2></a>'
        pages = {NEWS + "index.html": INDEX + delayed, NOTICE: ARTICLE}
        http = Mock(side_effect=lambda url, **kw: pages[url])
        args = dict(proxy=None, timeout=1, cache=cache)
        self.assertFalse(fetch_cn_releases(http, **args, now=NOW))
        pages[NEWS + "index.html"] = delayed
        self.assertFalse(fetch_cn_releases(http, **args, now=NOW))
        self.assertFalse(fetch_cn_releases(http, **args, now=NOW + timedelta(days=1)))
        pages[NEWS + "index.html"] = INDEX
        self.assertEqual(fetch_cn_releases(http, **args, now=NOW + timedelta(days=1)), [old])

    def test_history_delay_is_bounded_and_cannot_create_a_release(self):
        cache = self.cache / "cn_releases.json"
        args = dict(proxy=None, timeout=1, cache=cache, now=NOW + timedelta(days=1))
        offline = Mock(side_effect=TimeoutError())
        history = fetch_cn_releases(offline, **args)
        for notice, until in (
            (NOTICE, "2026-12-17T11:00:00+08:00"), (NOTICE, None), (NOTICE, "2027-01-07"),
            (NOTICE, "2099-01-01T00:00:00+08:00"), (NEWS + "20261217/1.html", "2027-01-07T11:00:00+08:00"),
        ):
            item = {"notice": notice, "until": until}
            save_cached_dict(cache, {"releases": [], "history_delays": {"妮夏": item, "绘莉": item}})
            self.assertEqual(fetch_cn_releases(offline, **args), history)

    def test_notice_never_attaches_to_ambiguous_or_conflicting_identity(self):
        release = domestic.historical_release("妮夏", NOW)
        self.assertEqual(release, released_characters(ARTICLE, NOTICE, NOW)[0])
        for row in (release, {**release, "historical": True}):
            for character in ({"name": "妮·夏"}, {"name": "妮夏", "rarity_grade": "A"}, {"name": "妮夏", "rarity": 4}):
                rows = [{"entry_id": "1", **character}]
                self.assertEqual(merge_cn_releases(rows, [row]), rows)
            for alias in ("妮·夏", "妮夏"):
                rows = [{"entry_id": "1", "name": alias}, {"entry_id": "2", "name": "妮夏"}]
                self.assertEqual(merge_cn_releases(rows, [row]), rows)
            unknown = {"entry_id": "3", "name": "妮夏", "rarity_grade": "", "rarity": 0}
            for grade, rarity in (("S", 5), ("A", 4)):
                merged, = merge_cn_releases([unknown], [{**row, "grade": grade}])
                self.assertEqual((merged["entry_id"], merged["rarity_grade"], merged["rarity"]), ("3", grade, rarity))

    def test_phase_one_reads_only_the_selected_runtime_release_cache(self):
        other = RuntimePaths.from_data_dir(self.root.data_dir / "another")

        def cache(root, name):
            target = root.for_game("nte").data_dir / "cache" / "cn_releases.json"
            item = {"name": name, "grade": "A", "notice": NEWS + "20261214/1.html",
                    "start": "2026-12-15T11:00:00+08:00"}
            save_cached_dict(target, {"releases": [item]})
            return target

        paths = (cache(other, "合成甲"), cache(self.root, "合成乙"))
        before = [p.read_bytes() for p in paths]
        with (
            patch.object(domestic, "datetime", wraps=datetime) as clock,
            patch.object(adapter, "fetch_bwiki_catalog", return_value=[{"name": "残虹"}]),
            patch.object(adapter, "fetch_prydwen_nte_catalog", return_value=[]),
            patch.object(adapter, "http_get_text", side_effect=TimeoutError()),
            patch.object(adapter, "get_runtime_paths", return_value=other) as default,
        ):
            clock.now.return_value = NOW + timedelta(days=5)
            local = self.game.probe_catalog_for_runtime(runtime_paths=self.root)
            default.assert_not_called()
            self.assertEqual({e.name for e in local}, {"残虹", "妮夏", "合成乙"})
            self.assertEqual({e.name for e in self.game.probe_catalog()}, {"残虹", "妮夏", "合成甲"})
            default.assert_called_once_with(auto_migrate=False)
        self.assertEqual([p.read_bytes() for p in paths], before)

    def test_catalog_has_cn_release_not_an_upcoming_link_or_future_story_character(self):
        links = sources.parse_prydwen_nte_catalog('<a href="/neverness-to-everness/characters/ellie">Ellie</a>')
        terms = sources.load_i18n_terms()
        self.assertEqual(terms["character_overrides"]["Ellie"], "绘莉")
        self.assertEqual(self.game.get_resolver().resolve_name("艾莉"), "绘莉")
        self.assertFalse(sources.merge_prydwen_catalog_entries([], links + UPCOMING, terms))
        with (
            patch.object(adapter, "fetch_bwiki_catalog", return_value=[{"name": "残虹"}]),
            patch.object(adapter, "fetch_prydwen_nte_catalog", return_value=UPCOMING),
            patch.object(adapter, "get_runtime_paths", return_value=self.root),
            patch.object(adapter, "fetch_cn_releases", return_value=released_characters(ARTICLE, NOTICE, NOW)),
            patch.object(adapter, "fetch_station_profile") as profile,
        ):
            entries = self.game.probe_catalog()
        self.assertEqual([(e.entry_id, e.name) for e in entries], [("残虹", "残虹"), ("cn:妮夏", "妮夏")])
        self.assertEqual(entries[1].released_at, released_characters(ARTICLE, NOTICE, NOW)[0]["start"])
        profile.assert_not_called()

    def test_station_identity_complete_cost_tables_and_no_duplicated_art(self):
        page = _station()
        profile = parse_station_profile(page, "妮夏")
        self.assertFalse(parse_station_profile(page, "绘莉"))
        self.assertFalse(parse_station_profile(page.replace("妮夏（中）", "绘莉（中）"), "妮夏"))
        self.assertFalse(parse_station_profile(page.replace('"wgPageName":"妮夏"', '"wgPageName":"绘莉"'), "妮夏"))
        self.assertEqual(profile["en_name"], "Nitsa")
        self.assertTrue(profile["portrait"].endswith("/Nitsa_Normal.png"))
        conflict = page.replace('<table class="ci-infotemp-table">', '<a href="/images/1/12/Other_Normal.png"></a>'
                                '<table class="ci-infotemp-table">')
        self.assertNotIn("portrait", parse_station_profile(conflict, "妮夏"))
        self.assertFalse(profile.get("background"))
        self.assertEqual(profile["skills"]["Support Skill"]["summary"], "获得「逸散思绪」。")
        self.assertEqual([x["node_num"] for x in profile["awakenings"]], [1, 2, 3, 4, 5, 6])
        self.assertEqual([x["node_num"] for x in profile["resonances"]], [3, 6])
        mats = profile["materials"]
        self.assertEqual({m["name"]: m["count"] for m in mats["ascension"]},
                         {"甲硬币": 525000, "悬想幻妄": 12, "护巢残片": 15})
        self.assertEqual({m["name"]: m["count"] for m in mats["skill_upgrade"]},
                         {"甲硬币": 72000, "材料甲": 72, "材料乙": 36, "花籽": 48})
        for before, after, key in (
            ("<td>70</td>", "<td>60</td>", "ascension"), ("<td>9</td>", "<td>8</td>", "skill_upgrade"),
            ("花籽*3", "花籽*?", "skill_upgrade"), ("援护技：最后的拼图", "未知技能", "skill_upgrade"),
        ):
            self.assertFalse(parse_station_profile(page.replace(before, after), "妮夏")["materials"].get(key))
        get = Mock(return_value=page)
        self.assertEqual(fetch_station_profile("妮夏", get, proxy=None, cache_dir=self.cache), profile)
        get.return_value = ""
        self.assertEqual(fetch_station_profile("妮夏", get, proxy=None, cache_dir=self.cache), profile)
        self.assertFalse(fetch_station_profile("绘莉", get, proxy=None, cache_dir=self.cache))

    def test_console_spec_stays_in_the_matching_section(self):
        page = _station() + "<h3>空幕特性</h3><p>每装配一个Ⅱ型驱动，使攻击力增加7.5%。</p>"
        spec = parse_station_profile(page, "妮夏")["console_spec"]
        self.assertEqual(spec, {"title": "Ⅱ型驱动特化", "effect": "每装配一个Ⅱ型驱动，使攻击力增加7.5%。"})
        self.assertNotIn("console_spec", parse_station_profile(page.replace("空幕特性", "其他内容"), "妮夏"))
        self.assertNotIn("console_spec", parse_station_profile(page.replace("7.5%", "待补"), "妮夏"))

    def _sync_profile(self, detail, catalog=UPCOMING):
        with (
            patch.dict("sys.modules", {"playwright.sync_api": MagicMock()}),
            patch.object(adapter, "fetch_bwiki_catalog", return_value=[{"name": "残虹"}]),
            patch.object(adapter, "fetch_cn_releases", return_value=released_characters(ARTICLE, NOTICE, NOW)),
            patch.object(adapter, "fetch_bwiki_char_detail") as bw,
            patch.object(adapter, "fetch_bwiki_dictionaries", return_value=([], {})),
            patch.object(adapter, "fetch_prydwen_nte_catalog", return_value=catalog),
            patch.object(adapter, "fetch_prydwen_nte_arcs", return_value=[]),
            patch.object(adapter, "fetch_prydwen_nte_character", return_value=detail),
            patch.object(adapter, "fetch_gamekee_entry_index", return_value={}),
            patch.object(adapter.NteProfiles, "fetch", return_value={}),
            patch.object(adapter.NteProfiles, "arc", return_value={}),
            patch.object(adapter.NteProfiles, "arc_class_icon", return_value=""),
            patch.object(adapter, "http_get_text", return_value=_station()),
            patch.object(sources, "_download_image_png", return_value=False),
            patch.object(adapter, "render_and_commit_character", return_value=(1800, 3200)) as commit,
        ):
            stats = self.game.sync_all(chars=["妮夏"], data_dir=self.root.data_dir)
        bw.assert_not_called()
        self.assertEqual(stats["updated"], 1)
        return commit.call_args.args[2:4]

    def test_profile_only_card_is_queryable_and_never_uses_preview_recommendations(self):
        detail = {"character": {"slug": "nitsa", "is_upcoming": True}, "dupeCalcs": {"dupe_a1": "999"},
                  "arcRecs": [{"arc": "Contemplative Cat"}], "skillPriority": [{"priority": "Basic Attack > Ultimate"}]}
        card, md = self._sync_profile(detail)
        self.assertTrue(self.game.needs_profile_update(card))
        self.assertFalse(self.game.check_guide_readiness(card).ready)
        self.assertTrue(card["meta"]["guide_pending"])
        self.assertEqual(card["meta"]["quality_issues"], [])
        self.assertFalse(card["arcs"]["items"])
        self.assertFalse(card["skills"]["priority_text"])
        self.assertFalse(card["character"]["awakening_summary"])
        self.assertIn("异环信息站", card["meta"]["profile_sources"])
        page = create_jinja_env().get_template("card_nte.html").render(**card)
        for text in (page, md):
            self.assertIn("国服角色档案", text)
            self.assertIn("提高伤害6%", text)
            self.assertIn("异能技能说明", text)
            self.assertNotIn("弧盘推荐", text)
            self.assertNotIn("4 人异能环合配队", text)
            self.assertNotIn("技能加点", text)
        detail["character"].pop("is_upcoming")
        self.assertFalse(self._sync_profile(detail)[0]["arcs"]["items"])
        for catalog in ([{"slug": "nitsa"}], [{"slug": "nitsa", "is_upcoming": None}]):
            card, _ = self._sync_profile(detail, catalog)
            self.assertFalse(card["arcs"]["items"])
            self.assertTrue(self.game.block_incomplete_push(card))
        card.update(arcs={}, graduation_stats={}, teams={})
        self.assertIn("妮夏", create_jinja_env().get_template("card_nte.html").render(**card))

    def test_complete_profile_without_guide_is_blocked_even_without_pending_marker(self):
        card, _ = self._sync_profile({}, [])
        self.assertFalse(adapter._profile_gaps(card))
        card["meta"].pop("guide_pending")
        card["meta"].pop("cn_notice")
        self.assertFalse(card["meta"]["degraded"])
        self.assertTrue(self.game.block_incomplete_push(card))
        self.assertEqual(self.game.check_guide_readiness(card).missing_fields, ["arcs", "cartridges", "teams"])

    def test_profile_becomes_a_guide_only_with_a_full_team_and_comparison(self):
        detail = {
            "character": {"slug": "nitsa", "is_upcoming": False},
            "arcRecs": [{"arc": "Contemplative Cat", "percentage": "100%"}],
            "setRecs": [{"set": "Diabolos"}],
            "skillPriority": [{"priority": "Basic Attack > Ultimate > Redirect Skill > Support Skill"}],
            "synergies": [{"synergy": name} for name in ("adler", "baicang", "blackbird")],
        }
        catalog = [detail["character"]]
        partial, _ = self._sync_profile(detail, catalog)
        self.assertTrue(partial["meta"]["guide_pending"])
        self.assertFalse(partial["teams"]["items"])
        team = {"slot_1": "nitsa", "slot_2": "adler", "slot_3": "baicang", "slot_4": "adler"}
        detail["teams"] = [team]
        self.assertFalse(self._sync_profile(detail, catalog)[0]["teams"]["items"])
        team["slot_4"] = "blackbird"
        unmeasured, _ = self._sync_profile(detail, catalog)
        self.assertIn("comparison", self.game.check_guide_readiness(unmeasured).missing_fields)
        self.assertTrue(unmeasured["meta"]["guide_pending"])
        detail["dupeCalcs"] = {"dupe_a1": "7.0"}
        guide, md = self._sync_profile(detail, catalog)
        self.assertFalse(self.game.needs_profile_update(guide))
        self.assertTrue(self.game.check_guide_readiness(guide).ready)
        self.assertFalse(self.game.block_incomplete_push(guide))
        self.assertNotIn("国服角色档案", md)
        self.assertFalse(card_regressions(partial, guide, game_id="nte"))
        self.assertIn("coverage_lost:guide", card_regressions(guide, unmeasured, game_id="nte"))
        del detail["dupeCalcs"]
        detail["arcRecs"].append({"arc": "Be Happy", "percentage": "88.5%"})
        self.assertTrue(self.game.check_guide_readiness(self._sync_profile(detail, catalog)[0]).ready)

    def test_patrol_waits_even_in_relaxed_mode_then_pushes_once_across_id_changes(self):
        state = PushStateStore(self.root.push_state_path)
        initial = CatalogEntry(entry_id="42", name="残虹")
        pending = CatalogEntry(entry_id="cn:妮夏", name="妮夏")
        released = CatalogEntry(entry_id="prydwen:nitsa", name="妮夏", update_at="2")
        card = {"character": {"name": "妮夏"}, "meta": {"guide_pending": True},
                "skills": {"priority": [{"name": "封锁"}]}}
        jp = self.paths.chars_dir / "妮夏.json"

        def sync(_adapter, names, **kwargs):
            self.assertEqual(names, ["妮夏"])
            card["meta"]["fetched_at"] = str(int(card["meta"].get("fetched_at", "0")) + 1)
            card["meta"]["catalog_update_at"] = catalog_version
            jp.write_text(json.dumps(card), encoding="utf-8")
            (self.paths.cards_dir / "妮夏.png").write_bytes(b"fixture")
            return {"returncode": 0}

        sched = UpdateScheduler(runtime_paths=self.root, adapters=[self.game], push_state=state, sync_executor=sync)
        catalog_version = ""
        def run(item, day):
            nonlocal catalog_version
            catalog_version = item.update_at if item else ""
            entries = [initial, item] if item else [initial]
            with patch.object(self.game, "probe_catalog", return_value=entries):
                return sched.run_game_cycle(self.game, now=NOW + timedelta(days=day), push_readiness_required=False)

        self.assertEqual(run(None, 0).baseline_seeded_count, 1)
        first = run(pending, 1)
        self.assertEqual(first.still_watching, ["妮夏"])
        self.assertEqual(first.ready_items, [])
        state.record_sync_outcome("nte", pending, ready=True)
        self.assertEqual(sched._collect_pending_ready(self.game, require_ready=False), [])
        self.assertEqual(run(released, 6).still_watching, ["妮夏"])
        old = json.loads(jp.read_text(encoding="utf-8"))
        card["meta"].pop("guide_pending")
        card.update(arcs={"items": [{"name": "弧盘甲"}]}, cartridges={"sets": [{"name": "套装甲"}]},
                    teams={"items": [{"name": "配队甲"}]})
        self.assertFalse(card_regressions(old, card, game_id="nte"))
        self.assertTrue(card_regressions(card, old, game_id="nte"))
        result = run(released, 7)
        self.assertEqual([item.char_name for item in result.ready_items], ["妮夏"])
        state.mark_pushed("nte", released.entry_id, now=NOW + timedelta(days=7))
        self.assertEqual(run(CatalogEntry(entry_id="328", name="妮夏", update_at="3"), 8).ready_items, [])
