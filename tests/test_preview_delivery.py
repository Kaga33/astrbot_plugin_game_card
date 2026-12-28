"""验证主动查卡与后台巡检共用的预告限制，不请求真实角色接口。"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.error import HTTPError

import api_server
import cli
from core import (
    CatalogEntry,
    PushStateStore,
    RuntimePaths,
    UpdateScheduler,
    get_adapter,
)
from core.atlas import AtlasIndex, AtlasQuery, catalog_rows
from core.catalog import CatalogCache
from core.games.base import CardDeliveryHeld
from core.games.zzz import sources as zzz_sources
from core.lineups import Lineup
from core.preview_state import PreviewCheck
from tests.test_materials import WW, profile, store_card
from tests.test_personal_lineups import PersonalCommandCase
from tests.test_ww_preview import NOW as WW_NOW
from tests.test_ww_preview import _detail, _entry, _response, _tree

NOW = datetime.fromisoformat("2026-12-28T00:00:00+00:00")
HOLD = CatalogEntry("2296", "卡芙卡", is_preview=True, element="电", raw={"en_name": "Kafka"})
LATER = CatalogEntry("8", "露希尔", review_after=(NOW + timedelta(days=1)).isoformat())


class PreviewDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.adapter = get_adapter("zzz")
        self.gp = self.paths.for_game("zzz")
        self.holds = self.gp.data_dir / "cache" / "preview_holds.json"

    def observe(self, *entries):
        with patch.object(self.adapter, "probe_catalog", return_value=entries):
            return self.adapter.query_catalog(runtime_paths=self.paths)

    def test_conflicting_duplicate_markers_and_schedules_never_release_known_hold(self):
        self.assertEqual(self.observe(HOLD, HOLD), [HOLD])
        original = self.holds.read_bytes()
        for other in (replace(HOLD, is_preview=False), replace(HOLD, is_preview=None),
                      replace(HOLD, review_after=LATER.review_after)):
            for pair in ((HOLD, other), (other, HOLD)):
                with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, "预告状态冲突"):
                    self.observe(*pair)
                self.assertEqual(self.holds.read_bytes(), original)
                self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))

    def test_ww_disagrees_across_pages_before_teaser_check(self):
        game = get_adapter("wuthering_waves")
        teaser = dict(_entry().raw, name="露希尔")
        plain = dict(teaser, content={"title": teaser["name"]})
        second = {"entryId": 2, "name": "安娜"}
        for a, b in ((teaser, plain), (plain, teaser)):
            with patch("urllib.request.build_opener") as opener:
                request = opener.return_value.open
                request.side_effect = [_response({"results": {"total": 2, "records": rows}})
                                       for rows in ([a], [b, second])]
                with self.assertRaisesRegex(RuntimeError, "记录不一致"):
                    game.query_catalog(runtime_paths=self.paths)
                self.assertEqual(request.call_count, 2)

    def test_zzz_gateway_retry_shares_timeout_and_preserves_proxy_and_marker(self):
        row = {"content_id": 2296, "title": "卡芙卡", "corner_mark": "Forward"}
        payload = {"data": {"list": [{"children": [{"id": 43, "list": [row]}]}]}}
        failure = HTTPError(zzz_sources.OBC_CATALOG_URL, 503, "busy", {"Retry-After": "1"}, io.BytesIO())
        with patch.object(zzz_sources, "http_get_json", side_effect=[failure, payload]) as get, \
                patch.object(zzz_sources, "time") as clock:
            clock.monotonic.side_effect = [100, 102, 103]
            entries = self.adapter.query_catalog(runtime_paths=self.paths, proxy="test-proxy")
        self.assertTrue(entries[0].is_preview)
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.assertEqual([c.kwargs["timeout"] for c in get.call_args_list], [15, 12])
        self.assertTrue(all(c.kwargs["proxy"] == "test-proxy" for c in get.call_args_list))
        self.assertTrue(failure.closed)
        clock.sleep.assert_called_once_with(1)

    def test_zzz_failure_does_not_erase_holds_or_retry_past_deadline(self):
        self.observe(HOLD)
        before = self.holds.read_bytes()
        for code, headers, elapsed, calls in (
            (403, {}, 0, 1), (429, {}, 0, 1), (503, {"Retry-After": "60"}, 0, 1),
            (502, {}, 15, 1), (504, {}, 0, 2),
        ):
            failure = HTTPError(zzz_sources.OBC_CATALOG_URL, code, "busy", headers, io.BytesIO())
            with self.subTest(code=code), patch.object(zzz_sources, "time") as clock, \
                    patch.object(zzz_sources, "http_get_json", side_effect=failure) as get:
                clock.monotonic.side_effect = [0, elapsed, elapsed + 1]
                with self.assertRaises(HTTPError):
                    self.adapter.query_catalog(runtime_paths=self.paths)
                self.assertEqual(get.call_count, calls)
                self.assertEqual(clock.sleep.call_count, calls - 1)
                failure.close()
        with patch.object(zzz_sources, "http_get_json", return_value={"retcode": -1}) as get:
            with self.assertRaisesRegex(RuntimeError, "错误状态"):
                self.adapter.query_catalog(runtime_paths=self.paths)
            get.assert_called_once()
        self.assertEqual(self.holds.read_bytes(), before)

    def test_unknown_partial_and_id_changes_cannot_release_a_confirmed_preview(self):
        self.observe(HOLD)
        self.assertFalse(self.paths.push_state_path.exists())
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.assertTrue(get_adapter(WW).allows_card_delivery(HOLD.name, self.paths))
        self.observe(CatalogEntry(HOLD.entry_id, "同号新角色", is_preview=False))
        moved = replace(HOLD, entry_id="90", is_preview=None)
        self.assertTrue(self.observe(moved)[0].is_preview)
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        with self.assertRaises(ValueError):
            self.observe(replace(HOLD, is_preview=False), replace(HOLD, name="混淆"))
        self.assertFalse(self.observe())
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.observe(replace(moved, is_preview=False))
        self.assertTrue(self.adapter.allows_card_delivery(HOLD.name, self.paths))

    def test_late_probe_cannot_replace_a_newer_hold(self):
        for previous in (None, True, False):
            if previous is not None:
                self.observe(replace(HOLD, is_preview=previous))
            earlier = PreviewCheck(self.paths, "zzz")
            self.observe(HOLD)
            with self.assertRaisesRegex(RuntimeError, "变动"):
                earlier.publish([replace(HOLD, is_preview=False)], NOW, query=True)
            self.assertTrue(self.adapter.catalog_hold(HOLD.name, self.paths).observed)

    def test_legacy_preview_is_inherited_without_modifying_push_state(self):
        store = PushStateStore(self.paths.push_state_path)
        store.seed_baseline("zzz", [HOLD], now=NOW)
        before = self.paths.push_state_path.read_bytes()
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.observe(replace(HOLD, is_preview=None))
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.observe(replace(HOLD, is_preview=False))
        self.assertTrue(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.assertEqual(self.paths.push_state_path.read_bytes(), before)

    def test_schedule_is_a_lower_bound_and_missing_marker_does_not_unlock(self):
        def seen(entry, delta):
            return PreviewCheck(self.paths, WW).publish([entry], NOW + delta, query=True)[0].is_preview
        self.assertTrue(seen(replace(LATER, is_preview=False), timedelta(hours=23)))
        moved = replace(LATER, entry_id="88", review_after="")
        self.assertTrue(seen(moved, timedelta(days=1)))
        self.assertFalse(seen(replace(moved, is_preview=False), timedelta(days=1)))
        self.assertTrue(get_adapter(WW).allows_card_delivery(LATER.name, self.paths))

    def test_cold_start_schedule_requires_matching_profile_and_shows_beijing_time(self):
        game = get_adapter(WW)
        schedule = {("8", LATER.name): "2098-01-13T16:30:00+00:00"}
        with patch.object(game, "review_schedule", schedule), patch.object(game, "probe_catalog") as probe:
            data = profile(LATER.name)
            data["meta"]["entry_id"] = "9"
            store_card(self.paths, data)
            self.assertTrue(game.allows_card_delivery(LATER.name, self.paths))
            data["meta"]["entry_id"] = 8
            store_card(self.paths, data)
            with self.assertRaisesRegex(CardDeliveryHeld, "最早于北京时间 2098-01-14 00:30 复核"):
                game.check_card_delivery(LATER.name, self.paths)
            data["character"]["name"] = "同号其他人"
            store_card(self.paths, data)
            self.assertTrue(game.allows_card_delivery("同号其他人", self.paths))
            probe.assert_not_called()

    def test_ww_schedule_and_expiry_never_clear_preview_without_new_release_evidence(self):
        game = get_adapter(WW)
        eid, name = "1575575456906248192", "露希尔"
        after = game.review_schedule[(eid, name)]
        row = replace(_entry(eid, name), review_after=after)
        row.raw["content"]["teaserDateRange"] = ["2026-12-21 00:00:00", "2026-12-31 18:31:03"]
        gp = self.paths.for_game(WW)
        gp.ensure_dirs()
        (gp.cards_dir / f"{name}.png").write_bytes(b"old")
        with patch.object(game, "probe_catalog", return_value=[row]), \
                patch("core.games.base.datetime", wraps=datetime) as clock, \
                patch("urllib.request.build_opener") as opener:
            read = opener.return_value.open
            for when, answers in (
                (NOW, [_tree(), _detail(name, eid, name)]),
                (datetime.fromisoformat("2027-01-01T00:00:00+08:00"), [_tree(), _detail(name, eid, name)]),
                (datetime.fromisoformat(after), [_tree(), _detail(name, eid, name)]),
                (datetime.fromisoformat(after), [_tree(), _detail(name, eid, name, group="故事")]),
                (datetime.fromisoformat(after), [_tree(), _detail(name, eid, name,
                                                        link="攻略 https://wiki.kurobbs.com/mc/item/777")]),
                (datetime.fromisoformat(after), [TimeoutError()]),
            ):
                clock.now.return_value = when
                read.reset_mock()
                read.side_effect = answers
                self.assertTrue(game.query_catalog(runtime_paths=self.paths)[0].is_preview)
                self.assertTrue(game.catalog_hold(name, self.paths).observed)
                self.assertEqual(read.call_count, len(answers))
                self.assertEqual(api_server.dispatch_api_request(
                    f"/card?game=ww&name={name}", runtime_paths=self.paths)[0], 409)
            read.side_effect = [_tree([name])]
            self.assertFalse(game.query_catalog(runtime_paths=self.paths)[0].is_preview)
            self.assertEqual(api_server.dispatch_api_request(
                f"/card?game=ww&name={name}", runtime_paths=self.paths)[2], b"old")

    def test_ww_old_profile_after_schedule_requires_confirmation_and_retains_it_after_restart(self):
        game = get_adapter(WW)
        eid, name = "456", "旧排期角色"
        schedule = {(eid, name): "2020-01-01T10:00:00+08:00"}
        data = profile(name)
        data["meta"]["entry_id"] = eid
        store_card(self.paths, data)
        row = replace(_entry(eid, name), review_after=schedule[(eid, name)])
        with patch.object(game, "review_schedule", schedule), patch.object(game, "probe_catalog", return_value=[row]), \
                patch("core.games.base.datetime", wraps=datetime) as clock, patch("urllib.request.build_opener") as op:
            clock.now.return_value = NOW
            self.assertFalse(game.allows_card_delivery(name, self.paths))
            op.return_value.open.side_effect = [_tree(), _detail(name, eid, name, group="共鸣者")]
            self.assertFalse(game.query_catalog(runtime_paths=self.paths)[0].is_preview)
            reloaded = RuntimePaths.from_data_dir(self.paths.data_dir)
            self.assertTrue(game.allows_card_delivery(name, reloaded))
            schedule[(eid, name)] = "2021-01-01T10:00:00+08:00"
            self.assertFalse(game.allows_card_delivery(name, reloaded))

    def test_upgrade_with_new_id_recovers_schedule_before_review_even_with_unrelated_holds(self):
        game = get_adapter(WW)
        after = "2020-01-01T10:00:00+08:00"
        schedule = {("1", "旧档案"): after, ("2", "旧巡检"): after, ("3", "仅同名"): after}
        data = profile("旧档案")
        data["meta"]["entry_id"] = "1"
        store_card(self.paths, data)
        PushStateStore(self.paths.push_state_path).seed_baseline(
            WW, [CatalogEntry("2", "旧巡检"), CatalogEntry("3", "同号其他人")], now=NOW)
        push_before = self.paths.push_state_path.read_bytes()
        PreviewCheck(self.paths, WW).publish([CatalogEntry("4", "另一个预告", is_preview=True)], NOW, query=True)
        rows = [_entry(str(i), name) for i, name in enumerate(("旧档案", "旧巡检", "仅同名"), 11)]
        with patch.object(game, "review_schedule", schedule), patch.object(game, "probe_catalog", return_value=rows), \
                patch("core.games.base.datetime", wraps=datetime) as clock, patch("urllib.request.build_opener") as op:
            clock.now.return_value = NOW
            op.return_value.open.side_effect = [
                _tree(), _detail("旧档案", "11", "旧档案"), _detail("旧巡检", "12", "旧巡检")]
            result = game.query_catalog(runtime_paths=self.paths)
            self.assertEqual([e.is_preview for e in result], [True, True, False])
            self.assertEqual([game.allows_card_delivery(r.name, self.paths) for r in rows], [False, False, True])
            op.return_value.open.side_effect = [_tree(["旧档案", "旧巡检"])]
            self.assertTrue(all(e.is_preview is False for e in game.query_catalog(runtime_paths=self.paths)))
            self.assertTrue(all(game.allows_card_delivery(r.name, self.paths) for r in rows))
            self.assertFalse(game.allows_card_delivery("另一个预告", self.paths))
            self.assertEqual(self.paths.push_state_path.read_bytes(), push_before)

    def test_rescheduled_absent_entry_cannot_retain_prior_recovery_or_release_evidence(self):
        game = get_adapter(WW)
        row = replace(_entry("1", "改期"), is_preview=False, review_after="2020-01-01T10:00:00+08:00")
        data = profile(row.name)
        data["meta"]["entry_id"] = row.entry_id
        store_card(self.paths, data)
        path = self.paths.for_game(WW).data_dir / "cache" / "preview_holds.json"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"{")
        PreviewCheck(self.paths, WW).publish([row], NOW, query=True)
        schedule = {(row.entry_id, row.name): "2021-01-01T10:00:00+08:00"}
        with patch.object(game, "review_schedule", schedule), patch.object(
            game, "probe_catalog", return_value=[CatalogEntry("2", "其他人", is_preview=False)]
        ):
            game.query_catalog(runtime_paths=self.paths)
            self.assertEqual(game.catalog_hold(row.name, self.paths).after, schedule[(row.entry_id, row.name)])
            self.assertTrue(game.allows_card_delivery("其他人", self.paths))

    def test_revised_schedule_applies_to_both_held_and_opened_without_profile_or_patrol(self):
        game = get_adapter(WW)
        first = (WW_NOW + timedelta(hours=1)).isoformat()
        revised = (WW_NOW + timedelta(hours=15)).isoformat()
        previous = [replace(_entry("1", "旧预告"), is_preview=True, review_after=first),
                    replace(_entry("2", "旧开放"), is_preview=False, review_after=first)]
        schedule = {(r.entry_id, r.name): first for r in previous}
        PreviewCheck(self.paths, WW, review_schedule=schedule).publish(
            previous, WW_NOW + timedelta(hours=1), query=True)
        self.assertFalse(game.allows_card_delivery("旧预告", self.paths))
        self.assertTrue(game.allows_card_delivery("旧开放", self.paths))
        moved = [_entry("11", "旧预告"), _entry("12", "旧开放")]
        with patch.object(game, "review_schedule", dict.fromkeys(schedule, revised)), \
                patch.object(game, "probe_catalog", return_value=moved), \
                patch("core.games.base.datetime", wraps=datetime) as clock, patch("urllib.request.build_opener") as op:
            for row in moved:
                self.assertEqual(game.catalog_hold(row.name, self.paths).after, revised)
            op.return_value.open.side_effect = [_tree([r.name for r in moved]) for _ in range(2)]
            for hour, blocked in ((2, True), (15, False)):
                clock.now.return_value = WW_NOW + timedelta(hours=hour)
                rows = game.query_catalog(runtime_paths=self.paths)
                self.assertEqual([r.is_preview for r in rows], [blocked, blocked])
                reloaded = RuntimePaths.from_data_dir(self.paths.data_dir)
                self.assertEqual([game.allows_card_delivery(r.name, reloaded) for r in rows], [not blocked] * 2)
                state = PreviewCheck(reloaded, WW).previous
                self.assertEqual(set(state.origins.values()), set(schedule))
                self.assertEqual(state.opened, {} if blocked else {r.name: revised for r in rows})
        self.assertFalse(self.paths.push_state_path.exists())
        self.assertFalse(self.paths.for_game(WW).chars_dir.exists())

    def test_legacy_schedule_without_origin_uses_only_matching_old_patrol_identity(self):
        game = get_adapter(WW)
        first = (WW_NOW + timedelta(hours=1)).isoformat()
        revised = (WW_NOW + timedelta(hours=15)).isoformat()
        old = replace(_entry("1", "改期"), is_preview=True, review_after=first)
        record = PreviewCheck(self.paths, WW)
        record.publish([old], WW_NOW, query=True)
        data = json.loads(record.path.read_text(encoding="utf-8"))
        data.pop("origins")
        record.path.write_text(json.dumps(data), encoding="utf-8")
        store = PushStateStore(self.paths.push_state_path)
        store.seed_baseline(WW, [old], now=WW_NOW)
        schedule = {(old.entry_id, old.name): revised}
        with patch.object(game, "review_schedule", schedule), patch.object(
            game, "probe_catalog", return_value=[_entry("11", old.name)]
        ), patch("core.games.base.datetime", wraps=datetime) as clock, patch("urllib.request.build_opener") as op:
            op.return_value.open.return_value = _tree([old.name])
            clock.now.return_value = WW_NOW + timedelta(hours=2)
            self.assertTrue(game.query_catalog(runtime_paths=self.paths)[0].is_preview)
            current = PreviewCheck(self.paths, WW).previous
            self.assertEqual(current.holds[old.name].after, revised)
            self.assertEqual(current.origins[old.name], (old.entry_id, old.name))

    def test_stale_schedule_merge_never_confirms_a_conflicting_origin(self):
        old = replace(_entry("1", "同名"), is_preview=True, review_after=(NOW + timedelta(hours=1)).isoformat())
        other = replace(old, entry_id="2", review_after=(NOW + timedelta(hours=2)).isoformat())
        unrelated = replace(old, entry_id="3", name="独立排期")
        stale = PreviewCheck(self.paths, WW)
        PreviewCheck(self.paths, WW).publish([old], NOW, query=True)
        with self.assertRaisesRegex(RuntimeError, "变动"):
            stale.publish([other, unrelated], NOW, query=True)
        current = PreviewCheck(self.paths, WW).previous
        self.assertEqual(current.holds[old.name].after, other.review_after)
        self.assertNotIn(old.name, current.origins)
        self.assertEqual(current.origins[unrelated.name], (unrelated.entry_id, unrelated.name))

    def test_ww_over_budget_rotates_before_failures_and_preserves_holds(self):
        game = get_adapter(WW)
        entries = [_entry(str(i), f"候选{i}") for i in range(1, 6)]
        turns = []

        def request(req, **kwargs):
            if req.full_url.endswith("/config/getTree"):
                turns.append([])
                return _tree()
            turns[-1].append(req.data.decode().split("=")[1])
            raise TimeoutError

        with patch("core.games.base.datetime", wraps=datetime) as clock, \
                patch.object(game, "probe_catalog", return_value=entries), \
                patch("urllib.request.build_opener") as opener:
            clock.now.return_value = WW_NOW
            opener.return_value.open.side_effect = request
            for _ in range(3):
                rows = game.query_catalog(runtime_paths=self.paths)
                self.assertTrue(all(e.is_preview for e in rows))
                with self.assertRaisesRegex(CardDeliveryHeld, "状态待核实"):
                    game.check_card_delivery("候选5", self.paths)
        self.assertEqual(turns, [["1", "2"], ["3", "4"], ["5", "1"]])
        index = AtlasIndex(game, self.paths)
        remote = catalog_rows(rows)
        for label in ("预告", "待核实"):
            page = index.page(AtlasQuery(WW, (label,), online=True), remote)
            self.assertEqual(page.total, 5)
            self.assertTrue(index.current(page))
            self.assertTrue(all(e.status == "待核实" and e.preview for e in page.entries))
        self.assertFalse(self.paths.push_state_path.exists())

    def test_ww_missing_badge_does_not_clear_an_observed_or_scheduled_hold(self):
        game = get_adapter(WW)
        item = _entry()
        for k in ("showTeaserIcon", "teaserDateRange"):
            item.raw["content"].pop(k)
        item = replace(item, review_after=WW_NOW.isoformat())
        with patch("core.games.base.datetime", wraps=datetime) as clock, \
                patch.object(game, "probe_catalog", return_value=[item]), \
                patch("urllib.request.build_opener") as opener:
            clock.now.return_value = WW_NOW + timedelta(days=1)
            opener.return_value.open.side_effect = [_tree(), _tree([item.name])]
            self.assertTrue(game.query_catalog(runtime_paths=self.paths)[0].is_preview)
            self.assertFalse(game.allows_card_delivery(item.name, self.paths))
            self.assertFalse(game.query_catalog(runtime_paths=self.paths)[0].is_preview)
            self.assertTrue(game.allows_card_delivery(item.name, self.paths))
            self.assertEqual(opener.return_value.open.call_count, 2)

    def test_ww_empty_date_pairs_and_other_markers_do_not_suppress_the_real_preview(self):
        game = get_adapter(WW)
        rows = [_entry(str(i), f"常驻{i}") for i in range(2, 9)]
        for row in rows:
            row.raw["content"].pop("showTeaserIcon")
            row.raw["content"]["teaserDateRange"] = ["", ""]
        rows.extend([_entry("9", "联动", number=3), _entry()])
        scheduler = UpdateScheduler(runtime_paths=self.paths, adapters=[game])
        with patch("core.games.base.datetime", wraps=datetime) as clock, \
                patch.object(game, "probe_catalog", return_value=rows), \
                patch("urllib.request.build_opener") as opener:
            clock.now.return_value = WW_NOW
            opener.return_value.open.side_effect = [_tree(), _detail(), _tree(), _detail()]
            scheduler.probe_game(game, now=WW_NOW)
            saved = scheduler.push_state.reload()["games"][WW]
            self.assertFalse(saved.get("pending_previews"))
            self.assertFalse(any(r.get("suppressed") for r in saved["entries"].values()))
            self.assertEqual(saved["entries"]["1"]["status"], "preview")
            result = game.query_catalog(runtime_paths=self.paths)
            self.assertEqual([e.name for e in result if e.is_preview], ["露希尔"])
            self.assertIsNone(result[-2].is_preview)
            self.assertTrue(all(game.allows_card_delivery(e.name, self.paths) for e in rows[:-1]))
            self.assertEqual(opener.return_value.open.call_count, 4)

    def test_ww_unknown_marker_and_empty_dates_cannot_hide_conflicting_identity(self):
        game = get_adapter(WW)
        wrong = _entry(number=3)
        wrong.raw["content"]["linkConfig"]["entryId"] = "5"
        empty = _entry("2", "名字不符")
        empty.raw["content"].pop("showTeaserIcon")
        empty.raw["content"].update(title="另一角色", teaserDateRange=["", ""])
        with patch.object(game, "probe_catalog", return_value=[wrong, empty]), \
                patch("urllib.request.build_opener") as opener:
            game.query_catalog(runtime_paths=self.paths)
            self.assertFalse(game.allows_card_delivery(wrong.name, self.paths))
            self.assertFalse(game.allows_card_delivery(empty.name, self.paths))
            opener.assert_not_called()

    def test_ww_other_marker_does_not_release_preview_without_matching_topic(self):
        game = get_adapter(WW)
        item = _entry(number=3)
        PreviewCheck(self.paths, WW).publish([replace(item, is_preview=True)], WW_NOW, query=True)
        with patch.object(game, "probe_catalog", return_value=[item]), \
                patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = [_tree(), _tree([item.name])]
            self.assertTrue(game.query_catalog(runtime_paths=self.paths)[0].is_preview)
            self.assertFalse(game.query_catalog(runtime_paths=self.paths)[0].is_preview)
            self.assertEqual(opener.return_value.open.call_count, 2)

    def test_legacy_suppressed_unknowns_are_not_confirmed_and_never_reset_delivery_history(self):
        game = get_adapter(WW)
        store = PushStateStore(self.paths.push_state_path)
        unknown = [_entry(str(i), f"常驻{i}") for i in range(10, 16)]
        observed = replace(LATER, is_preview=True)
        store.diff_catalog(WW, [observed, *unknown], now=NOW, preview_revision=2,
                           pending_previews=[e.entry_id for e in unknown])
        rows = store.reload()["games"][WW]["entries"]
        self.assertTrue(all(row.get("suppressed") for row in rows.values()))
        before = self.paths.push_state_path.read_bytes()
        self.assertTrue(all(game.allows_card_delivery(e.name, self.paths) for e in unknown))
        self.assertFalse(game.allows_card_delivery(observed.name, self.paths))
        self.assertEqual(before, self.paths.push_state_path.read_bytes())

    def test_http_online_offline_force_and_materials_preserve_cache_and_cooldown(self):
        def request(path, online=False):
            status, _, body, _ = api_server.dispatch_api_request(
                path, runtime_paths=self.paths, allow_online_sync=online, sync_cooldown_seconds=60)
            self.assertEqual(status, 409, body)
            self.assertIn("预告", json.loads(body)["error"])
        with patch.object(self.adapter, "probe_catalog", return_value=[HOLD]) as probe, \
                patch.object(self.adapter, "sync_all") as sync, \
                patch.object(api_server, "_reserve_online_sync") as reserve:
            request("/card?game=zzz&name=卡妈", True)
            request("/card?game=zzz&name=卡妈")
            request("/materials?game=zzz&name=卡妈")
            store_card(self.paths, profile(HOLD.name, "zzz"))
            png = self.gp.cards_dir / "卡芙卡.png"
            png.write_bytes(b"old")
            request("/card?game=zzz&name=Kafka&sync=1", True)
            request("/card?game=zzz&name=卡芙卡")
            request("/materials?game=zzz&name=卡妈")
            probe.assert_called_once()
            sync.assert_not_called()
            reserve.assert_not_called()
            self.assertEqual(png.read_bytes(), b"old")

    def test_probe_lists_preview_names_even_outside_first_ten_without_sync(self):
        entries = [CatalogEntry(str(i), f"角色{i}", is_preview=False) for i in range(12)] + [HOLD]
        for game in ("zzz", "all"):
            output = io.StringIO()
            with patch.object(cli, "discover_adapters", return_value=[self.adapter]), \
                    patch.object(self.adapter, "probe_catalog", return_value=entries), \
                    patch.object(self.adapter, "sync_all") as sync, redirect_stdout(output):
                self.assertEqual(cli.main(["--game", game, "--data-dir", str(self.paths.data_dir), "--probe"]), 0)
            self.assertIn("预告或待核实（1）：卡芙卡", output.getvalue())
            self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
            sync.assert_not_called()

    def test_atlas_strips_local_data_and_revalidates_previous_page_before_delivery(self):
        data = profile(HOLD.name, "zzz")
        data["character"].update(element="冰", rarity="S", specialty="强攻")
        store_card(self.paths, data)
        index = AtlasIndex(self.adapter, self.paths)
        query = AtlasQuery("zzz")
        local = index.page(query)
        self.assertEqual(local.entries[0].element, "冰")
        self.observe(HOLD)
        self.assertFalse(index.current(local))
        self.assertFalse(index.page(query).entries)
        remote = catalog_rows([HOLD])
        page = index.page(replace(query, online=True), remote)
        self.assertTrue(index.current(page))
        self.assertEqual(page.entries[0], replace(remote[0], revision=local.entries[0].revision))
        self.observe(replace(HOLD, is_preview=False))
        self.assertFalse(index.current(page))
        refreshed = index.page(replace(query, online=True), remote)
        self.assertEqual(refreshed.entries[0].element, "冰")
        self.assertFalse(refreshed.entries[0].preview)

    def test_single_sync_worker_rechecks_current_hold_even_with_force(self):
        self.observe(HOLD)
        base = ["--game", "zzz", "--data-dir", str(self.paths.data_dir), "--sync"]
        with patch.object(self.adapter, "probe_catalog") as probe, patch.object(self.adapter, "sync_all") as sync:
            for options in (["--force", "--exact-char=卡芙卡"], ["--char", "卡妈"], ["卡芙卡"]):
                err = io.StringIO()
                with redirect_stderr(err), redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main([*base, *options]), 1)
                self.assertIn("预告", err.getvalue())
            probe.assert_not_called()
            sync.assert_not_called()

    def test_cli_and_cached_card_recheck_release_before_using_existing_png(self):
        self.gp.ensure_dirs()
        png = self.gp.cards_dir / "卡芙卡.png"
        png.write_bytes(b"old")
        self.observe(HOLD)
        err = io.StringIO()
        with patch.object(self.adapter, "probe_catalog") as probe, patch.object(self.adapter, "sync_all") as sync:
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--game", "zzz", "--data-dir", str(self.paths.data_dir),
                                           "卡妈", "--offline"]), 1)
            self.assertIn("预告", err.getvalue())
            probe.assert_not_called()
            with self.assertRaises(CardDeliveryHeld):
                self.adapter.load_card_image(self.gp, png)
            probe.side_effect = [OSError(), [replace(HOLD, is_preview=False)]]
            with self.assertRaises(CardDeliveryHeld):
                self.adapter.ensure_character_card("卡妈", data_dir=self.paths.data_dir)
            self.assertEqual(self.adapter.ensure_character_card("卡妈", data_dir=self.paths.data_dir), (HOLD.name, png))
            sync.assert_not_called()
            self.assertEqual(self.adapter.load_card_image(self.gp, png), b"old")

    def test_patrol_refreshes_restrictions_and_does_not_sync_preview(self):
        scheduler = UpdateScheduler(runtime_paths=self.paths, adapters=[self.adapter])
        with patch.object(self.adapter, "probe_catalog", return_value=[HOLD]) as probe:
            scheduler.probe_game(self.adapter, now=NOW)
            self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
            probe.return_value = [replace(HOLD, is_preview=None)]
            self.assertFalse(scheduler.probe_game(self.adapter, now=NOW + timedelta(days=1)).ready_items)
            self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
            probe.return_value = [replace(HOLD, is_preview=False)]
            released = scheduler.probe_game(self.adapter, now=NOW + timedelta(days=2))
            self.assertEqual([e.name for e in released.push_targets], [HOLD.name])
            self.assertTrue(self.adapter.allows_card_delivery(HOLD.name, self.paths))

    def test_corrupt_hold_stops_cached_delivery_until_rechecked_and_backed_up(self):
        self.observe(HOLD)
        bad = '{"game":"zzz","format":1,"holds":{},"holds":{}}'
        self.holds.write_text(bad, encoding="utf-8")
        with self.assertRaisesRegex(CardDeliveryHeld, "预告记录"):
            self.adapter.check_card_delivery(HOLD.name, self.paths)
        self.assertTrue(self.observe(replace(HOLD, is_preview=None))[0].is_preview)
        backup, = self.holds.parent.glob("preview_holds.json.corrupt-*")
        self.assertEqual(backup.read_text(encoding="utf-8"), bad)
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.observe(replace(HOLD, is_preview=False))
        self.assertTrue(self.adapter.allows_card_delivery(HOLD.name, self.paths))

    def test_repair_without_patrol_releases_only_individually_verified_names(self):
        self.gp.ensure_dirs()
        self.observe(HOLD)
        for name in (HOLD.name, "星见雅"):
            (self.gp.cards_dir / f"{name}.png").write_bytes(b"old")
        self.holds.write_bytes(b"{")
        good = CatalogEntry("6", "星见雅", is_preview=False)
        self.observe(good)
        self.assertFalse(self.paths.push_state_path.exists())
        self.assertEqual(len(list(self.holds.parent.glob("preview_holds.json.corrupt-*"))), 1)
        self.assertEqual(api_server.dispatch_api_request(
            "/card?game=zzz&name=星见雅", runtime_paths=self.paths)[0], 200)
        for rows in ((good,), (replace(HOLD, entry_id="9", is_preview=None),), (good, HOLD)):
            self.observe(*rows)
            reloaded = RuntimePaths.from_data_dir(self.paths.data_dir)
            self.assertTrue(self.adapter.allows_card_delivery(good.name, reloaded))
            for path in ("/card?game=zzz&name=卡妈", "/materials?game=zzz&name=卡妈"):
                self.assertEqual(api_server.dispatch_api_request(path, runtime_paths=reloaded)[0], 409)
        self.observe(replace(HOLD, entry_id="9", is_preview=False))
        self.assertEqual(api_server.dispatch_api_request(
            "/card?game=zzz&name=卡妈", runtime_paths=self.paths)[0], 200)
        self.observe(HOLD)
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.assertTrue(self.adapter.allows_card_delivery(good.name, self.paths))

    def test_repair_rejects_broken_confirmation_fields_and_never_overwrites_newer_evidence(self):
        self.observe(HOLD)
        original = json.loads(self.holds.read_text(encoding="utf8"))
        for bad in ({"verified": "卡芙卡"}, {"verified": ["卡芙卡"]}, {"verified": ["星见雅", "星见雅"]},
                    {"opened": {"星见雅": "bad"}}, {"opened": []}, {"origins": []},
                    {"origins": {"卡芙卡": ["1", "卡芙卡"]}},
                    {"opened": {"星见雅": NOW.isoformat()}, "origins": {"星见雅": ["2", "其他人"]}},
                    {"opened": {"星见雅": NOW.isoformat()}, "origins": {"星见雅": ["", "星见雅"]}}):
            self.holds.write_text(json.dumps({**original, **bad}), encoding="utf8")
            with self.assertRaises(CardDeliveryHeld):
                self.adapter.check_card_delivery("星见雅", self.paths)
        slow = PreviewCheck(self.paths, "zzz")
        self.observe(HOLD)
        with self.assertRaisesRegex(RuntimeError, "变动"):
            slow.publish([replace(HOLD, is_preview=False)], NOW, query=True)
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))

    def test_catalog_failures_use_only_known_identities_and_keep_other_errors(self):
        self.observe(HOLD)
        self.gp.ensure_dirs()
        with patch.object(api_server, "_CATALOG_CACHE", CatalogCache()), \
                patch.object(self.adapter, "probe_catalog", side_effect=TimeoutError("offline")) as probe, \
                patch.object(self.adapter, "sync_all") as sync, patch.object(api_server, "_reserve_online_sync") as reserve:
            def status(name, force=True):
                return api_server.dispatch_api_request(
                    f"/card?game=zzz&name={name}&sync={int(force)}", runtime_paths=self.paths,
                    allow_online_sync=True, sync_cooldown_seconds=60,
                )[0]

            for force in (False, True):
                self.assertEqual(status("卡妈", force), 409)
            self.assertEqual(status("卡芙"), 500)  # 无本地档案时，不能用受限名单猜前缀。
            (self.gp.cards_dir / "卡芙卡.png").write_bytes(b"old")
            self.assertEqual(status("卡芙"), 409)
            self.assertEqual(status("卡妈"), 409)
            self.assertEqual(status("星见雅"), 500)
            probe.side_effect = ValueError("目录冲突")
            self.assertEqual(status("卡妈"), 409)
            self.assertEqual(status("星见雅"), 400)
            sync.assert_not_called()
            reserve.assert_not_called()

    def test_legacy_damage_can_be_rechecked_without_overwriting_subscriptions(self):
        self.paths.push_state_path.write_text("broken", encoding="utf-8")
        with self.assertRaisesRegex(CardDeliveryHeld, "预告记录"):
            self.adapter.check_card_delivery(HOLD.name, self.paths)
        self.observe(HOLD, CatalogEntry("6", "星见雅", is_preview=False))
        self.assertTrue(self.adapter.allows_card_delivery("星见雅", self.paths))
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.assertEqual(self.paths.push_state_path.read_text(encoding="utf-8"), "broken")

    def test_repair_keeps_patrol_evidence_for_a_temporarily_missing_character(self):
        store = PushStateStore(self.paths.push_state_path)
        store.seed_baseline("zzz", [HOLD], now=NOW)
        before = self.paths.push_state_path.read_bytes()
        self.observe(HOLD)
        self.holds.write_text("broken", encoding="utf-8")
        self.observe(CatalogEntry("6", "星见雅", is_preview=False))
        self.assertTrue(self.adapter.allows_card_delivery("星见雅", self.paths))
        self.assertFalse(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.assertTrue(self.observe(replace(HOLD, is_preview=None))[0].is_preview)
        self.observe(replace(HOLD, is_preview=False))
        self.assertTrue(self.adapter.allows_card_delivery(HOLD.name, self.paths))
        self.assertEqual(before, self.paths.push_state_path.read_bytes())

    def test_a_missing_field_or_link_is_not_a_clear(self):
        self.observe(HOLD)
        original = self.holds.with_suffix(".original")
        self.holds.rename(original)
        try:
            self.holds.symlink_to(original)
        except OSError:
            self.skipTest("当前系统不支持创建符号链接")
        with self.assertRaises(CardDeliveryHeld):
            self.adapter.check_card_delivery(HOLD.name, self.paths)
        with self.assertRaises(ValueError):
            self.observe(replace(HOLD, is_preview=False))
        self.assertTrue(original.is_file())

    def test_redirected_patrol_file_does_not_create_a_new_baseline_on_repair(self):
        target = self.paths.push_state_path.with_suffix(".original")
        target.write_text("{}", encoding="utf-8")
        try:
            self.paths.push_state_path.symlink_to(target)
        except OSError:
            self.skipTest("当前系统不支持创建符号链接")
        with self.assertRaises(CardDeliveryHeld):
            self.adapter.check_card_delivery(HOLD.name, self.paths)
        with self.assertRaisesRegex(OSError, "巡检记录路径"):
            self.observe(replace(HOLD, is_preview=False))
        self.assertFalse(self.holds.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "{}")


class PreviewChatTests(PersonalCommandCase):
    async def test_new_hold_during_registration_stops_entire_batch(self):
        for name in (HOLD.name, "星见雅"):
            store_card(self.plugin.paths, profile(name, "zzz"))
        store = self.plugin._rosters
        read = store._read

        def read_with_hold(path):
            current = read(path)
            PreviewCheck(self.plugin.paths, "zzz").publish([HOLD], NOW, query=False)
            return current

        with patch.object(store, "_read", side_effect=read_with_hold):
            self.assertIn("预告", await self.cmd("添加 绝区零 星见雅 卡妈"))
        self.assertEqual(store.read(("g", "p")), {})

    async def test_new_hold_during_last_roster_read_invalidates_lineup_and_team_numbers(self):
        store = self.plugin._rosters
        store.update(("g", "p"), "添加", {"zzz": ["星见雅"]})
        row = Lineup("星见雅", ("星见雅", HOLD.name, "艾莲"), "样本配队", True)
        read = store.read

        def read_with_hold(scope):
            current = read(scope)
            if changed.call_count == 2:
                PreviewCheck(self.plugin.paths, "zzz").publish([HOLD], NOW, query=False)
            return current

        with patch.object(AtlasIndex, "lineups", return_value=([row], 0)), \
                patch.object(store, "read", side_effect=read_with_hold) as changed, \
                patch.object(self.plugin._team_materials, "publish") as publish:
            reply = await self.cmd("我的配队 绝区零 文字")
            self.assertNotIn("样本配队", reply)
            self.assertIn("预告", reply)
            publish.assert_not_called()

    async def test_manual_refresh_reports_new_preview_even_after_worker_failure(self):
        game = self.plugin._get_adapter("zzz")

        async def changed(*args, **kwargs):
            PreviewCheck(self.plugin.paths, "zzz").publish([HOLD], NOW, query=False)
            return False, "预告"

        with patch.object(game, "probe_catalog", return_value=[replace(HOLD, is_preview=False)]), \
                patch.object(self.plugin, "_sync_single_char_subprocess", side_effect=changed):
            with self.assertRaisesRegex(CardDeliveryHeld, "预告"):
                await self.plugin._single_sync_report("zzz", HOLD.name)
            self.assertIn("预告", await self.cmd("绝区零 卡妈"))

    async def test_patrol_release_supersedes_atlas_cache_without_extra_probe(self):
        game = self.plugin._get_adapter("zzz")
        store_card(self.plugin.paths, profile(HOLD.name, "zzz"))
        with patch.object(game, "probe_catalog", return_value=[HOLD]) as probe, \
                patch.object(self.plugin, "_sync_single_char_subprocess") as sync:
            self.assertIn("预告", await self.cmd("图鉴 绝区零 在线 文字"))
            PreviewCheck(self.plugin.paths, "zzz").publish([replace(HOLD, is_preview=False)], NOW, query=False)
            self.assertNotIn("预告", await self.cmd("图鉴 绝区零 在线 文字"))
            self.assertIn("贝币", await self.cmd("材料 绝区零 卡妈"))
            self.assertIn("添加 1 位", await self.cmd("添加 绝区零 卡妈"))
            probe.assert_called_once()
            sync.assert_not_called()

    async def test_direct_chat_alias_atlas_status_roster_and_materials_never_trigger_sync(self):
        game = self.plugin._get_adapter("zzz")
        with patch.object(game, "probe_catalog", return_value=[HOLD]) as probe, \
                patch.object(self.plugin, "_sync_single_char_subprocess") as sync:
            self.assertIn("预告", await self.cmd("绝区零 卡妈"))
            for query in ("材料 绝区零 卡妈", "绝区零 卡妈 状态"):
                self.assertIn("预告", await self.cmd(query))
            store_card(self.plugin.paths, profile(HOLD.name, "zzz"))
            gp = self.plugin.paths.for_game("zzz")
            (gp.cards_dir / "卡芙卡.png").write_bytes(b"old")
            page = await self.cmd("图鉴 绝区零 在线 预告 文字")
            self.assertIn("卡芙卡", page)
            self.assertIn("预告", await self.cmd("选 1"))
            for query in ("绝区零 卡芙卡", "卡芙卡", "绝区零 卡芙卡 状态", "材料 绝区零 卡妈", "添加 绝区零 卡妈"):
                with self.subTest(query=query):
                    self.assertIn("预告", await self.cmd(query, alias=True))
            self.assertIn("预告", await self.plugin._single_sync_report("zzz", "卡芙卡"))
            probe.assert_called_once()
            sync.assert_not_called()

    async def test_new_hold_blocks_cached_query_and_number_after_catalog_view(self):
        game = self.plugin._get_adapter("zzz")
        gp = self.plugin.paths.for_game("zzz")
        gp.ensure_dirs()
        (gp.cards_dir / "卡芙卡.png").write_bytes(b"old")
        with patch.object(game, "probe_catalog", return_value=[replace(HOLD, is_preview=False)]) as probe, \
                patch.object(self.plugin, "_sync_single_char_subprocess") as sync:
            self.assertIn("卡芙卡", await self.cmd("图鉴 绝区零 在线 文字"))
            PreviewCheck(self.plugin.paths, "zzz").publish([HOLD], NOW, query=False)
            self.assertIn("预告", await self.cmd("选 1"))
            self.assertIn("预告", await self.cmd("绝区零 卡妈"))
            probe.assert_called_once()
            sync.assert_not_called()

    async def test_old_profile_repair_rechecks_catalog_before_syncing(self):
        game = self.plugin._get_adapter("zzz")
        old = profile(HOLD.name, "zzz")
        old["meta"]["guide_pending"] = True
        store_card(self.plugin.paths, old)
        gp = self.plugin.paths.for_game("zzz")
        (gp.cards_dir / "卡芙卡.png").write_bytes(b"old")
        with patch.object(game, "probe_catalog", return_value=[HOLD]) as probe, \
                patch.object(self.plugin, "_sync_single_char_subprocess") as sync:
            self.assertIn("预告", await self.cmd("绝区零 卡芙卡"))
            probe.assert_called_once()
            sync.assert_not_called()
