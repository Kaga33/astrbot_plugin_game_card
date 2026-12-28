"""鸣潮首巡预告的纯 HTTP 核对，覆盖攻略滞后和图标滞后。"""

import io
import json
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from core import RuntimePaths, UpdateScheduler
from core.games.base import CardDeliveryHeld
from core.games.wuthering_waves import WutheringWavesAdapter
from core.games.wuthering_waves import adapter as ww_adapter
from core.models import CatalogEntry
from core.preview_state import PreviewCheck
from tests.test_materials import profile


NOW = datetime(2026, 12, 21, 16, tzinfo=timezone.utc)


def _entry(eid="1", name="露希尔", number=2):
    return CatalogEntry(eid, name, raw={"entryId": int(eid), "content": {
        "title": name, "linkConfig": {"entryId": eid}, "showTeaserIcon": True,
        "showTeaserIconNum": number, "teaserDateRange": ["2026-12-22 00:00:00", "2026-12-23 00:00:00"],
    }})


def _response(data, *, code=200):
    return io.BytesIO(json.dumps({"code": code, "success": True, "data": data}).encode())


def _tree(extra=()):
    rows = [{"id": i + 1, "name": f"角色{i}"} for i in range(50)] + [{"id": 51, "name": "安娜"}]
    rows.extend({"id": i, "name": name} for i, name in enumerate(extra, 52))
    return _response({"children": [{"children": [{"name": "角色攻略", "children": rows}]}]})


def _detail(name="露希尔", eid="1", title="露希尔", link="", group="共鸣者前瞻"):
    return _response({
        "id": eid, "name": name, "orgFullName": f"角色组 > {group}",
        "content": {"modules": [{"components": [
            {"type": "role-component", "role": {"title": title, "subtitle": "Lucielle"}},
            {"type": "text-component", "content": link},
        ]}]},
    })


class TestWWPreview(unittest.TestCase):
    def setUp(self):
        self.ww = WutheringWavesAdapter()
        opener = patch("urllib.request.build_opener")
        self.open = opener.start().return_value.open
        self.addCleanup(opener.stop)

    def test_only_same_identity_preview_without_guide_is_observed(self):
        self.open.side_effect = [_tree(), _detail()]
        entries = [_entry("2", "安娜", 1), _entry()]
        self.assertEqual(self.ww.probe_previews(entries, now=NOW), {"1": True, "2": False})
        self.assertEqual(self.open.call_count, 2)
        requests = [call.args[0] for call in self.open.call_args_list]
        self.assertTrue(requests[0].full_url.endswith("/catalogue/config/getTree"))
        self.assertTrue(requests[1].full_url.endswith("/catalogue/item/getEntryDetail"))
        self.assertEqual(requests[1].data, b"id=1")

    def test_first_banner_requires_same_id_and_name_without_teaser(self):
        eid = "1575575456906248192"
        for number, name, expected in (
            (eid, "露希尔", "2027-01-14T10:00:00+08:00"), ("12345", "露希尔", ""), (eid, "其他人", ""),
        ):
            row = {"entryId": int(number), "name": name, "content": {"updateAt": "v1"}}
            self.open.return_value = _response({"results": {"total": 1, "records": [row]}})
            entry, = self.ww.probe_catalog()
            self.assertEqual(entry.review_after, expected)
            self.assertEqual((entry.released_at, entry.update_at), ("", "v1"))

    def test_stale_bad_and_unmarked_teasers_are_distinct_without_requests(self):
        bad = _entry()
        bad.raw["content"]["linkConfig"]["entryId"] = "9"
        for item, now, expected in [
            (_entry(), NOW - timedelta(seconds=1), None),
            (_entry(), NOW + timedelta(days=1), False),
            (_entry(number=3), NOW, None),
            (_entry(number=True), NOW, None),
            (bad, NOW, None),
            (CatalogEntry("1", "未标注"), NOW, False),
            (CatalogEntry("1", "未标注", raw={"entryId": 1, "content": {
                "showTeaserIcon": None, "teaserDateRange": [], "showTeaserIconNum": 0,
            }}), NOW, False),
        ]:
            self.assertEqual(self.ww.probe_previews([item], now=now), {"1": expected})
        self.open.assert_not_called()

    def test_existing_topic_or_non_preview_is_silent(self):
        for replies in [
            [_tree(), _detail(group="共鸣者")],
            [_tree(), _detail(link="攻略 https://wiki.kurobbs.com/mc/item/777")],
        ]:
            self.open.side_effect = replies
            self.assertEqual(self.ww.probe_previews([_entry(number=1)], now=NOW), {"1": False})
        self.open.side_effect = [_tree()]
        self.assertEqual(self.ww.probe_previews([_entry("2", "安娜", 1)], now=NOW), {"2": False})

    def test_unreliable_tree_or_wrong_identity_defers_review(self):
        for replies in [
            [TimeoutError()], [_response({}, code=503)], [_response({"children": []})],
            [_tree(), OSError()], [_tree(), _detail(name="露希尔2")],
            [_tree(), _detail(eid="3")], [_tree(), _detail(title="安娜")], [_tree(), _detail(group="")],
            [_tree(), _response({"id": "1", "name": "露希尔"})],
        ]:
            with self.subTest(replies=replies):
                self.open.side_effect = replies
                self.assertEqual(self.ww.probe_previews([_entry(number=1)], now=NOW), {"1": None})

    def test_one_bad_detail_does_not_cancel_other_checks(self):
        self.open.side_effect = [_tree(), _detail(name="其他角色"), _detail("乙", "2", "乙")]
        rows = [_entry(), _entry("2", "乙"), _entry("3", "安娜"), CatalogEntry("4", "新角色")]
        self.assertEqual(self.ww.probe_previews(rows, now=NOW),
                         {"1": None, "2": True, "3": False, "4": False})
        self.assertEqual(self.open.call_count, 3)


class TestWWSyncReview(unittest.TestCase):
    """复用同步会话中的专题树和角色详情，替换网络、资料组装和渲染。"""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.paths = RuntimePaths.from_data_dir(stack.enter_context(tempfile.TemporaryDirectory()))
        self.ww = WutheringWavesAdapter()
        self.rows = [_entry(str(i), f"候选{i}") for i in range(1, 4)]
        self.home = {"catalogue/config/getTree": [json.load(_tree())]}
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch("core.games.base.datetime", wraps=datetime)).now.return_value = NOW
        self.open = stack.enter_context(patch("urllib.request.build_opener")).return_value.open
        browser = stack.enter_context(patch("playwright.sync_api.sync_playwright"))
        context = browser.return_value.__enter__.return_value.chromium.launch.return_value.new_context.return_value
        self.post = context.request.post
        self.tree = stack.enter_context(patch.object(ww_adapter, "fetch_api_on_goto", return_value=self.home))
        self.catalog = stack.enter_context(patch.object(ww_adapter, "fetch_catalogue_records"))
        self.parse = stack.enter_context(patch.object(
            ww_adapter, "parse_character_bundle", side_effect=lambda *a, **kw: (profile(a[2]["name"]), "kb")))
        stack.enter_context(patch.object(ww_adapter, "render_and_commit_character", return_value=(1800, 3000)))

    def sync(self, *targets, fix_missing=False):
        self.catalog.side_effect = [[dict(r.raw, name=r.name) for r in self.rows], []]
        return self.ww.sync_all(chars=list(targets), force=not fix_missing, fix_missing=fix_missing,
                                data_dir=self.paths.data_dir, min_delay=0, max_delay=0)

    def test_same_formal_detail_releases_both_stages_even_without_a_topic(self):
        row = self.rows[-1]  # 两个无关角标不能用掉所选角色的详情预算。
        PreviewCheck(self.paths, self.ww.game_id).publish([replace(row, is_preview=True)], NOW, query=True)
        args = row.name, row.entry_id, row.name
        self.open.side_effect = [_tree(), _detail(*args, group="共鸣者")]
        with patch.object(self.ww, "probe_catalog", return_value=[row]):
            self.assertFalse(self.ww.query_catalog(runtime_paths=self.paths)[0].is_preview)
        self.assertEqual(self.open.call_count, 2)
        self.open.reset_mock()
        detail = json.load(_detail(*args, group="共鸣者"))
        self.post.return_value.json.return_value = detail
        self.assertEqual(self.sync(row.name)["updated"], 1)
        self.assertTrue(self.ww.allows_card_delivery(row.name, self.paths))
        self.assertFalse(self.ww.allows_card_delivery(self.rows[0].name, self.paths))
        self.open.assert_not_called()
        self.tree.assert_called_once()
        self.post.assert_called_once()
        self.assertTrue(self.post.call_args.args[0].endswith("/catalogue/item/getEntryDetail"))
        self.assertEqual(self.post.call_args.kwargs["data"], "id=3")
        self.assertEqual(self.post.call_args.kwargs["timeout"], 5000)
        self.assertEqual(self.parse.call_args.args[7], {"3": detail["data"]})

    def test_unverified_or_new_preview_in_second_stage_preserves_hold(self):
        row = self.rows[0]
        args = row.name, row.entry_id, row.name
        for body in (TimeoutError(), {"code": 503, "success": False}, json.load(_detail(*args)),
                     json.load(_detail(*args, link="攻略 https://wiki.kurobbs.com/mc/item/777")),
                     json.load(_detail(*args, group="故事")),
                     json.load(_detail(row.name, "2", row.name, group="共鸣者")),
                     json.load(_detail(row.name, "1", "其他人", group="共鸣者"))):
            with self.subTest(body=body):
                self.post.side_effect = [body if isinstance(body, Exception) else Mock(ok=True, json=lambda: body)]
                with self.assertRaises(CardDeliveryHeld):
                    self.sync(row.name)
                self.assertFalse(self.ww.allows_card_delivery(row.name, self.paths))
        self.post.reset_mock()
        self.home["catalogue/config/getTree"] = [json.load(_response({"children": []}))]
        with self.assertRaises(CardDeliveryHeld):
            self.sync(row.name)
        self.post.assert_not_called()
        self.open.assert_not_called()
        self.parse.assert_not_called()

    def test_sync_uses_at_most_two_details_and_defers_unchecked_targets(self):
        answers = [json.load(_detail(r.name, r.entry_id, r.name, group="共鸣者")) for r in self.rows]
        self.post.return_value.json.side_effect = answers
        result = self.sync(*(r.name for r in self.rows))
        self.assertEqual((result["total"], result["updated"], result["failed"]), (3, 2, 1))
        self.assertEqual(self.post.call_count, 2)
        self.assertFalse(self.ww.allows_card_delivery(self.rows[2].name, self.paths))
        self.open.assert_not_called()

    def test_explicit_fix_missing_reports_held_complete_target_and_repairs_the_other(self):
        held, opened = self.rows[:2]
        self.home["catalogue/config/getTree"] = [json.load(_tree([opened.name]))]
        self.post.return_value.json.return_value = json.load(_detail(held.name, held.entry_id, held.name))
        with patch.object(ww_adapter, "is_char_missing_data", side_effect=lambda p, _: p.stem == opened.name) as missing:
            with self.assertRaises(CardDeliveryHeld):
                self.sync(held.name, fix_missing=True)
            missing.assert_not_called()
            result = self.sync(held.name, opened.name, fix_missing=True)
            missing.assert_called_once()
        self.assertEqual(result, {"total": 2, "updated": 1, "skipped": 0, "failed": 1})
        self.parse.assert_called_once()
        self.assertEqual(self.parse.call_args.args[2]["name"], opened.name)
        self.assertFalse(self.ww.allows_card_delivery(held.name, self.paths))


class TestWWPreviewPatrol(unittest.TestCase):
    """串联真实的适配器、调度器和落盘状态。每轮重启，始终截断在阶段二之前。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.ww = WutheringWavesAdapter()
        self.old = CatalogEntry("99", "老角色")
        self.rows = [_entry(str(i), f"新角色{i}") for i in range(1, 7)]
        self.details = []
        self.broken = set()
        self.tree_broken = False
        self.topics = []
        opener = patch("urllib.request.build_opener")
        self.open = opener.start().return_value.open
        self.addCleanup(opener.stop)

    def check(self, hour, *entries, repair=None):
        catalog = [self.old, *entries]

        def read(req, timeout):
            if req.full_url.endswith("config/getTree"):
                if self.tree_broken:
                    raise TimeoutError()
                return _tree(self.topics)
            self.assertTrue(req.full_url.endswith("item/getEntryDetail"))
            eid = req.data.decode().split("=")[1]
            self.details.append(eid)
            if eid in self.broken:
                raise OSError()
            name = next(e.name for e in entries if e.entry_id == eid)
            return _detail(name, eid, name)

        self.open.reset_mock()
        self.open.side_effect = read
        scheduler = UpdateScheduler(runtime_paths=self.paths, adapters=[self.ww],
                                    profile_repairs={self.ww.game_id: repair})
        with patch.object(self.ww, "probe_catalog", return_value=catalog):
            result = scheduler.probe_game(self.ww, now=NOW + timedelta(hours=hour))
        self.assertLessEqual(self.open.call_count, 3)
        self.records = scheduler.push_state.reload()["games"][self.ww.game_id]["entries"]
        self.assertFalse(getattr(result, "silent_targets", []))
        self.assertFalse(getattr(result, "ready_items", []))
        return [e.entry_id for e in getattr(result, "push_targets", [])]

    def publish_topics(self, hour, *entries):
        """同一时刻、同一份目录，只有补上正式专题才允许进入阶段二。"""
        self.assertFalse(self.check(hour, *entries))
        self.topics = [e.name for e in entries]
        return self.check(hour, *entries)

    def test_changed_schedule_and_id_are_applied_before_releasing_old_preview(self):
        old = replace(self.rows[0], review_after=(NOW + timedelta(hours=1)).isoformat())
        new = _entry("11", old.name)
        self.ww.review_schedule = {(old.entry_id, old.name): old.review_after}
        self.assertFalse(self.check(0, old))
        later = (NOW + timedelta(hours=15)).isoformat()
        self.ww.review_schedule[(old.entry_id, old.name)] = later
        self.topics = [new.name]
        self.assertFalse(self.check(2, new))
        self.assertEqual(self.records[new.entry_id]["review_after"], later)
        self.assertEqual(self.records[new.entry_id]["status"], "preview")
        self.assertEqual(self.ww.catalog_hold(new.name, self.paths).after, later)
        self.assertFalse(self.ww.allows_card_delivery(new.name, self.paths))
        self.topics = []
        self.assertFalse(self.check(15, new))
        self.assertFalse(self.ww.allows_card_delivery(new.name, self.paths))
        self.topics = [new.name]
        self.assertEqual(self.check(15, new), [new.entry_id])
        self.assertTrue(self.ww.allows_card_delivery(new.name, self.paths))

    def test_large_baseline_rotates_with_same_catalog_revision_and_restarts(self):
        batch = self.rows[:5]
        self.assertFalse(self.check(0, *batch))
        self.assertEqual(self.details, ["1", "2"])
        self.assertTrue(all(self.records[e.entry_id].get("preview_unknown") for e in batch[2:]))
        for hour in (4, 8):
            self.assertFalse(self.check(hour, *batch))
        self.assertCountEqual(self.details[:5], ["1", "2", "3", "4", "5"])
        self.assertTrue(all(self.records[e.entry_id]["status"] == "preview" for e in batch))
        self.assertCountEqual(self.publish_topics(24, *batch), ["1", "2", "3", "4", "5"])

    def test_new_candidates_wait_individually_and_explicit_release_is_observed(self):
        self.assertFalse(self.check(0, self.rows[0]))
        batch = self.rows[:3]
        self.assertEqual(self.check(4, *batch, CatalogEntry("80", "正常新增")), ["80"])
        self.assertTrue(all(self.records[e.entry_id]["status"] == "preview" for e in batch))
        self.assertFalse(self.check(8, *batch))
        cleared = _entry("3", batch[-1].name)
        cleared.raw["content"]["showTeaserIcon"] = False
        self.assertFalse(self.check(12, *batch[:2], cleared))
        self.topics = [cleared.name]
        self.assertEqual(self.check(12, *batch[:2], cleared), ["3"])

    def test_confirmed_preview_survives_missing_fields_and_id_switch(self):
        row = self.rows[0]
        self.assertFalse(self.check(0, row))
        for hour, key in enumerate(("showTeaserIcon", "teaserDateRange", "showTeaserIconNum", "linkConfig"), 1):
            broken = _entry("1", row.name)
            del broken.raw["content"][key]
            self.assertFalse(self.check(hour, broken))
            self.assertEqual(self.records["1"]["status"], "preview")
        moved = CatalogEntry("21", row.name, raw={"entryId": 21, "content": {"title": row.name}})
        self.assertFalse(self.check(6, moved))
        self.assertFalse(self.check(8, _entry("21", row.name)))
        self.assertEqual(self.records["21"]["status"], "preview")
        self.assertEqual(self.publish_topics(24, _entry("21", row.name)), ["21"])

    def test_removed_marker_requires_verified_identity_and_published_topic(self):
        row, scheduled = self.rows[:2]
        scheduled = replace(scheduled, review_after=(NOW + timedelta(hours=27)).isoformat())
        self.assertFalse(self.check(0, row, scheduled))
        for item in (row, scheduled):
            item.raw["content"].update(showTeaserIcon=None, teaserDateRange=[], showTeaserIconNum=0)
        self.assertFalse(self.check(25, row, scheduled))
        self.assertEqual(self.open.call_count, 1)
        self.topics = [row.name, scheduled.name]
        row.raw["content"]["linkConfig"]["entryId"] = "9"
        self.assertFalse(self.check(26, row, scheduled))
        self.assertEqual(self.records["1"]["status"], "preview")
        row.raw["content"]["linkConfig"]["entryId"] = row.entry_id
        self.assertCountEqual(self.check(28, row, scheduled), ["1", "2"])
        self.assertEqual(self.details, ["1", "2"])

    def test_unknown_retries_without_silent_sync_and_failure_does_not_starve_others(self):
        self.assertFalse(self.check(0))
        self.tree_broken = True
        self.assertEqual(self.check(1, *self.rows[:4], CatalogEntry("73", "已核实名字")), ["73"])
        self.tree_broken = False
        self.broken = {"1", "2"}
        batch = [replace(e, update_at="changed") for e in self.rows[:4]]
        self.assertFalse(self.check(2, *batch))
        self.assertFalse(self.check(3, *batch))
        self.assertCountEqual(self.details, ["1", "2", "3", "4"])
        self.assertTrue(all(self.records[e.entry_id]["status"] == "preview" for e in batch))
        self.broken.clear()
        self.assertFalse(self.check(6, *batch))
        self.assertEqual(self.publish_topics(24, *batch), ["1", "2", "3", "4"])

    def start_retry(self, *baseline):
        plain = [replace(e, raw={"entryId": int(e.entry_id), "content": {"title": e.name}})
                 for e in self.rows[:2]]
        self.assertFalse(self.check(0, *baseline))
        for hour in (1, 2):
            self.assertEqual(self.check(hour, *baseline, *plain), ["1", "2"])
            self.open.assert_not_called()
        store = UpdateScheduler(runtime_paths=self.paths).push_state
        gid = self.ww.game_id
        store.record_sync_outcome(gid, plain[1], ready=True)
        store.pending_deliveries(gid, "2", ["a", "b"], enabled=True)
        store.record_delivery(gid, "2", "a", result="sent")
        store.record_delivery(gid, "2", "b", result="failed")
        return store, plain

    def test_late_marker_pauses_watching_and_moved_retry_without_resending(self):
        store, _ = self.start_retry()
        moved = _entry("12", self.rows[1].name)
        for hour in (3, 4):
            self.tree_broken = hour == 3
            self.assertFalse(self.check(hour, self.rows[0], moved))
            self.assertTrue(all(self.records[eid]["status"] == "preview" for eid in ("1", "12")))
        self.assertEqual(self.details, ["1", "12"])
        self.assertEqual(self.publish_topics(24, self.rows[0], moved), ["1", "12"])
        store.reload()
        gid = self.ww.game_id
        store.record_sync_outcome(gid, moved, ready=True)
        self.assertEqual(store.pending_deliveries(gid, "12", ["a", "b", "c"], enabled=True), ["b"])
        self.assertEqual(self.records["12"]["deliveries"]["b"]["failures"], 1)

    def test_failed_upgrade_holds_active_retries_without_suppressing_ordinary_baseline(self):
        old = [CatalogEntry(str(i), f"旧角色{i}", raw={"entryId": i}) for i in range(30, 40)]
        store, plain = self.start_retry(*old)
        gid = self.ww.game_id
        store.reload()["games"][gid].pop("preview_revision")
        store.save()
        with patch.object(self.ww, "probe_previews", side_effect=RuntimeError()):
            self.assertFalse(self.check(3, *old, *plain))
        store.reload()
        self.assertFalse(store.get_pending_ready_items(gid))
        self.assertFalse(store.pending_deliveries(gid, "2", ["a", "b"], enabled=True))
        self.assertEqual(self.records["2"]["status"], "ready")
        self.assertEqual(self.check(4, *old, plain[0], self.rows[1]), ["1"])
        self.assertEqual(self.details, ["2"])
        self.assertTrue(all(not self.records[e.entry_id].get("suppressed") for e in old))

    def test_failed_round_does_not_reopen_baseline_or_strand_unmarked_addition(self):
        old, new = [replace(e, raw={"entryId": int(e.entry_id)}) for e in self.rows[:2]]
        self.assertFalse(self.check(0, old))
        with patch.object(self.ww, "probe_previews", side_effect=RuntimeError()):
            self.assertFalse(self.check(1, old, new))
        self.assertEqual(self.check(2, self.rows[0], new), ["2"])
        self.open.assert_not_called()
        self.assertEqual(self.records["1"]["status"], "seeded")

    def test_surge_stays_suppressed_after_deferred_checks(self):
        self.assertFalse(self.check(0))
        self.assertFalse(self.check(4, *self.rows))
        self.assertTrue(all(self.records[e.entry_id].get("suppressed") for e in self.rows))
        self.assertFalse(self.publish_topics(24, *self.rows))

    def test_baseline_surge_counts_waiting_candidates_before_any_release(self):
        self.assertFalse(self.check(0, *self.rows))
        self.assertFalse(self.publish_topics(24, *self.rows))
        self.assertTrue(all(self.records[e.entry_id].get("suppressed") for e in self.rows))

    def test_upgrade_rechecks_old_mistaken_states_only_while_evidence_exists(self):
        old = UpdateScheduler(runtime_paths=self.paths).push_state
        old.seed_baseline(self.ww.game_id, [self.old, *self.rows], now=NOW)
        node = old.reload()["games"][self.ww.game_id]
        node.pop("preview_revision", None)
        for rec in node["entries"].values():
            rec.pop("preview_unknown", None)
        node["entries"]["2"]["status"] = "watching"
        node["entries"]["3"]["status"] = "ready"
        node["entries"]["3"]["deliveries"] = {"a": {"status": "sent", "failures": 0}}
        node["entries"]["4"]["status"] = "pushed"
        node["entries"]["5"]["suppressed"] = True
        old.save()
        visible = [*self.rows[:5], replace(self.rows[5], raw={"entryId": 6, "content": {}})]
        self.assertFalse(self.check(4, *visible))
        self.assertFalse(self.check(8, *self.rows))
        self.assertNotIn("6", self.details)
        self.assertEqual(self.records["3"]["deliveries"]["a"]["status"], "sent")
        self.assertEqual(self.records["4"]["status"], "pushed")
        self.assertEqual(self.records["5"]["status"], "seeded")
        self.assertEqual(self.publish_topics(24, *self.rows), ["1", "2", "3"])

    def test_confirmed_preview_does_not_disappear_at_scheduled_time_when_evidence_is_missing(self):
        row = replace(self.rows[0], review_after=(NOW + timedelta(hours=2)).isoformat())
        self.assertFalse(self.check(0, row))
        self.assertFalse(self.check(4, replace(row, raw={})))
        self.assertEqual(self.publish_topics(24, row), ["1"])

    def test_missing_row_does_not_lose_unverified_baseline_or_upgrade_recheck(self):
        self.assertFalse(self.check(0, *self.rows[:3]))
        self.assertFalse(self.check(1))
        third = self.rows[2]
        self.assertFalse(self.check(2, replace(third, raw={"entryId": 3, "content": {}})))
        self.assertTrue(self.records["3"].get("preview_unknown"))
        self.assertFalse(self.check(3, third))
        self.assertEqual(self.records["3"]["status"], "preview")
        old = UpdateScheduler(runtime_paths=self.paths).push_state
        node = old.reload()["games"][self.ww.game_id]
        node.pop("preview_revision")
        node["entries"]["3"]["status"] = "watching"
        old.save()
        self.assertFalse(self.check(4))
        self.assertFalse(self.check(5, third))
        self.assertEqual(self.publish_topics(24, third), ["3"])

    def test_profile_repair_never_bypasses_scheduled_or_unchecked_preview(self):
        timed = CatalogEntry("8", "待开放", review_after=(NOW + timedelta(hours=20)).isoformat())
        self.assertFalse(self.check(0, timed))
        with patch.object(self.ww, "cached_card_state", side_effect=AssertionError("预告不应进入静默补档")):
            self.assertFalse(self.check(1, timed, repair=timed.name))
            self.assertFalse(self.check(2, *self.rows[:3], repair=self.rows[2].name))
            self.assertFalse(self.check(3, *self.rows[:3], repair=self.rows[0].name))
