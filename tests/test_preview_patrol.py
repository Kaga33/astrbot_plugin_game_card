"""首轮预告、同修订补齐、跨版本状态与低频复查。只使用临时目录。"""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from core import CatalogEntry, PushStateStore, RuntimePaths, SubscriptionStore, UpdateScheduler, get_adapter
from tests.card_fixture import publish_card
from tests.test_phase4_scheduler import _FakeAdapter


START = datetime(2026, 12, 1, tzinfo=timezone.utc)
OLD = CatalogEntry("1", "已收录")
NEW = CatalogEntry("2", "新角色", update_at="v1")
WW_LAUNCH = datetime(2027, 1, 14, 2, tzinfo=timezone.utc)
WW_PREVIEW = CatalogEntry("1575575456906248192", "露希尔", update_at="v1",
                          review_after="2027-01-14T10:00:00+08:00")


class TestPreviewPatrol(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = RuntimePaths.from_data_dir(tmp.name)
        self.game = _FakeAdapter("zzz", "绝区零")
        self.calls = []
        self.pending = False
        self.reload()

    def reload(self):
        self.scheduler = UpdateScheduler(runtime_paths=self.root, adapters=[self.game], sync_executor=self.sync)
        self.store = self.scheduler.push_state

    def sync(self, adapter, names, **kwargs):
        self.calls.append(names)
        gp = self.root.for_game(adapter.game_id)
        gp.ensure_dirs()
        for name in names:
            rev = next(e.update_at for e in self.game.catalog if e.name == name)
            card = {"character": {"name": name}, "meta": {"catalog_update_at": rev,
                    "fetched_at": str(len(self.calls)), "guide_pending": self.pending}}
            publish_card(gp, name, card)
        return {"returncode": 0}

    def cycle(self, day, *entries):
        self.game.catalog = [OLD, *entries]
        result = self.scheduler.run_game_cycle(
            self.game, now=START + timedelta(days=day), push_readiness_required=False,
        )
        self.assertFalse(result.failed_names)
        return [i.char_name for i in result.ready_items]

    def test_obc_preserves_preview_and_unknown_without_changing_revision(self):
        rows = [{"content_id": 2, "title": "卡芙卡"}]
        payload = {"data": {"list": [{"children": [{"id": 43, "list": rows}]}]}}
        with patch("core.games.zzz.sources.http_get_json", return_value=payload):
            entries = []
            for mark in ("Pre", "Forward", "Unknown", None, "None"):
                rows[0]["corner_mark"] = mark
                entries.append(get_adapter("zzz").probe_catalog()[0])
        self.assertEqual([e.is_preview for e in entries], [True, True, None, None, False])
        self.assertEqual(len({e.update_at for e in entries}), 1)

    def test_late_preview_never_uses_silent_quota_or_repair_slot(self):
        self.game = get_adapter("zzz")
        first = replace(OLD, update_at="v1", is_preview=False)
        second = replace(NEW, is_preview=False)

        def probe(hour, *entries):
            self.reload()
            self.scheduler.profile_repairs["zzz"] = first.name
            with patch.object(self.game, "probe_catalog", return_value=entries):
                result = self.scheduler.probe_game(
                    self.game, now=START + timedelta(hours=hour), max_silent_updates_per_cycle=1,
                )
            self.assertFalse(getattr(result, "push_targets", []))
            self.assertFalse(self.scheduler.deferred_profile_repairs)
            return getattr(result, "silent_targets", [])

        self.assertFalse(probe(0, first, second))
        held = replace(first, update_at="v2", is_preview=True)
        changed = replace(second, update_at="v2")
        self.assertEqual(probe(4, held, changed), [changed])
        self.store.record_sync_outcome("zzz", changed, ready=True, is_new_or_watching=False,
                                       now=START + timedelta(hours=4))
        with patch.object(self.game, "cached_card_state") as check:
            self.assertFalse(probe(8, replace(held, is_preview=None), changed))
            check.assert_not_called()
        released = replace(held, is_preview=False)
        self.assertEqual(probe(12, released, changed), [released])

    def test_previously_pushed_role_waits_for_schedule_before_silent_update(self):
        self.game = get_adapter("wuthering_waves")
        self.reload()
        gid = self.game.game_id
        self.store.seed_baseline(gid, [replace(WW_PREVIEW, review_after="")], now=START)
        self.store.mark_pushed(gid, WW_PREVIEW.entry_id, now=START)
        changed = replace(WW_PREVIEW, update_at="v2", is_preview=False)
        with patch.object(self.game, "probe_catalog", return_value=[changed]):
            waiting = self.scheduler.probe_game(self.game, now=START)
            self.assertFalse(getattr(waiting, "silent_targets", []))
            self.assertFalse(waiting.ready_items)
            self.reload()
            result = self.scheduler.probe_game(self.game, now=WW_LAUNCH)
        self.assertEqual(result.silent_targets, [changed])
        self.assertFalse(result.push_targets)

    def test_baseline_preview_outlasts_window_and_waits_for_real_guide(self):
        preview = replace(NEW, is_preview=True)
        self.assertFalse(self.cycle(0, preview))
        self.assertFalse(self.cycle(120, preview))
        self.reload()
        self.assertFalse(self.cycle(121, NEW))  # 标记丢失不证明解除
        self.assertEqual(self.calls, [])
        released = replace(NEW, entry_id="3", is_preview=False)
        self.pending = True
        self.assertFalse(self.cycle(122, released))
        self.pending = False
        self.assertEqual(self.cycle(123, released), [NEW.name])
        self.store.mark_pushed("zzz", "3")
        self.assertFalse(self.cycle(124, preview))
        self.assertFalse(self.cycle(125, released))
        self.assertEqual(self.calls, [[NEW.name], [NEW.name]])

    def test_ww_first_patrol_between_teaser_end_and_banner_keeps_same_revision(self):
        self.game = get_adapter("wuthering_waves")
        entry, launch = WW_PREVIEW, WW_LAUNCH
        with patch.object(self.game, "probe_catalog", return_value=[OLD, entry]):
            for now in (launch - timedelta(days=10), launch - timedelta(seconds=1)):
                self.reload()
                report = self.scheduler.probe_game(self.game, now=now)
                self.assertFalse(report.ready_items)
                record = self.store.reload()["games"][self.game.game_id]["entries"][entry.entry_id]
                self.assertEqual(record["status"], "preview")
            self.assertFalse(self.scheduler.probe_game(self.game, now=launch).ready_items)
            with patch.object(self.game, "probe_previews", return_value={entry.entry_id: False}):
                plan = self.scheduler.probe_game(self.game, now=launch)
            self.assertEqual(plan.push_targets, [replace(entry, is_preview=False)])
            self.assertFalse(self.store.get_pending_ready_items(self.game.game_id))
            self.assertFalse(self.calls)

    def test_schedule_survives_auxiliary_failure_restart_and_id_change(self):
        self.game = get_adapter("wuthering_waves")
        self.reload()
        moved = replace(WW_PREVIEW, entry_id="3", review_after="")
        with patch.object(self.game, "probe_catalog", side_effect=[[OLD, WW_PREVIEW], [OLD, moved], [OLD, moved]]), \
                patch.object(self.game, "probe_previews", side_effect=[RuntimeError(), set(), set()]):
            self.scheduler.probe_game(self.game, now=START)
            self.reload()
            report = self.scheduler.probe_game(self.game, now=WW_LAUNCH - timedelta(seconds=1))
            self.assertFalse(report.ready_items)
            plan = self.scheduler.probe_game(self.game, now=WW_LAUNCH)
            self.assertEqual(plan.push_targets, [replace(moved, is_preview=False)])

    def test_schedule_applies_to_old_ready_and_watching_without_auxiliary_review(self):
        self.game = get_adapter("wuthering_waves")
        self.reload()
        gid = self.game.game_id
        legacy = replace(WW_PREVIEW, review_after="")
        self.store.seed_baseline(gid, [OLD], now=START)
        self.store.diff_catalog(gid, [OLD, legacy], now=START)
        with patch.object(self.game, "probe_catalog", return_value=[OLD, WW_PREVIEW]), \
                patch.object(self.game, "probe_previews", side_effect=RuntimeError()) as review:
            for status in ("watching", "ready"):
                node = self.store.reload()["games"][gid]
                node["entries"][legacy.entry_id]["status"] = status
                self.store.save()
                report = self.scheduler.probe_game(self.game, now=WW_LAUNCH - timedelta(days=1))
                self.assertFalse(report.ready_items)
                self.assertEqual(self.store.reload()["games"][gid]["entries"][legacy.entry_id]["status"],
                                 "preview")
            review.assert_not_called()

    def test_upgrade_after_first_banner_rechecks_only_preexisting_preview(self):
        self.game = get_adapter("wuthering_waves")
        self.reload()
        gid = self.game.game_id
        legacy = replace(WW_PREVIEW, review_after="")
        with patch.object(self.game, "probe_catalog", return_value=[OLD, WW_PREVIEW]), \
                patch.object(self.game, "probe_previews", return_value={OLD.entry_id: False, WW_PREVIEW.entry_id: False}):
            for first in (START, WW_LAUNCH):
                self.store.seed_baseline(gid, [OLD, legacy], now=first, preview_reviewed=False)
                result = self.scheduler.probe_game(self.game, now=WW_LAUNCH + timedelta(hours=4))
                if first < WW_LAUNCH:
                    self.assertEqual(result.push_targets, [replace(WW_PREVIEW, is_preview=False)])
                else:
                    self.assertFalse(result.ready_items)

    def test_upgrade_with_id_change_recovers_schedule_from_exact_prior_identity(self):
        self.game = get_adapter("wuthering_waves")
        self.reload()
        gid = self.game.game_id
        legacy = replace(WW_PREVIEW, review_after="")
        moved = replace(legacy, entry_id="3")
        self.store.seed_baseline(gid, [OLD], now=START, preview_reviewed=False)
        self.store.diff_catalog(gid, [OLD, legacy], now=START, preview_reviewed=False)
        node = self.store.reload()["games"][gid]
        node["entries"][legacy.entry_id]["status"] = "ready"
        self.store.save()
        self.reload()
        with patch.object(self.game, "probe_catalog", return_value=[OLD, moved]):
            report = self.scheduler.probe_game(self.game, now=WW_LAUNCH - timedelta(hours=12))
            self.assertFalse(report.ready_items)
            record = self.store.reload()["games"][gid]["entries"][moved.entry_id]
            self.assertEqual((record["status"], record["review_after"]), ("preview", WW_PREVIEW.review_after))
            self.assertFalse(self.scheduler.probe_game(self.game, now=WW_LAUNCH).ready_items)
            with patch.object(self.game, "probe_previews", return_value={moved.entry_id: False}):
                plan = self.scheduler.probe_game(self.game, now=WW_LAUNCH)
            self.assertEqual(plan.push_targets, [replace(moved, is_preview=False)])

    def test_auxiliary_failure_keeps_silent_baseline_and_rechecks_only_preview(self):
        self.game.probe_previews = Mock(side_effect=[
            RuntimeError(), {"2"}, RuntimeError(), {"2"}, set(),
        ])
        for day in range(4):
            self.assertFalse(self.cycle(day, NEW))
        self.assertFalse(self.calls)
        self.assertEqual(self.cycle(4, NEW), [NEW.name])
        self.assertEqual(self.game.probe_previews.call_args.args[0], [NEW])
        self.store.mark_pushed("zzz", NEW.entry_id)
        self.assertFalse(self.cycle(5, NEW))
        self.assertEqual(self.game.probe_previews.call_count, 5)

    def test_release_after_baseline_only_and_timezone_is_respected(self):
        self.assertFalse(self.cycle(0, NEW))
        for stamp in ("2026-12-01T07:59:59+08:00", "2026-12-04T08:00:00+08:00"):
            self.assertFalse(self.cycle(1, replace(NEW, released_at=stamp)))
        self.assertFalse(self.calls)
        self.assertEqual(self.cycle(3, replace(NEW, released_at=stamp)), [NEW.name])

    def test_historical_additions_do_not_count_as_new_or_trip_surge(self):
        self.cycle(0)
        release = "2026-12-01T08:00:00+08:00"
        historical = [CatalogEntry(str(i), f"补录{i}", released_at=release) for i in range(3, 9)]
        recent = replace(NEW, released_at="2026-12-01T08:01:00+08:00", raw={"cn_historical": True})
        self.assertEqual(self.cycle(1, *historical, recent), [NEW.name])
        self.store.mark_pushed(self.game.game_id, NEW.entry_id)
        self.reload()
        self.assertFalse(self.cycle(2, *historical, recent))
        self.assertEqual(self.store.get_game_summary("zzz")["counts"]["seeded"], 7)
        self.assertEqual(self.calls, [[NEW.name]])

    def test_late_discovery_respects_observation_window_and_legacy_seed(self):
        self.cycle(0)
        old = replace(NEW, released_at=(START + timedelta(days=1)).isoformat())
        within = CatalogEntry("3", "仍可观察", released_at=(START + timedelta(days=2)).isoformat())
        self.assertEqual(self.cycle(92, old, within), [within.name])
        self.store.mark_pushed("zzz", "3")
        node = self.store.reload()["games"]["zzz"]
        node.pop("seeded_at")
        self.store.save()
        self.reload()
        historical = CatalogEntry("4", "补录", released_at=(START + timedelta(days=92)).isoformat(),
                                  raw={"cn_historical": True})
        normal = CatalogEntry("5", "新登场", released_at=historical.released_at)
        self.assertEqual(self.cycle(93, historical, normal), [normal.name])
        self.assertEqual(self.store.reload()["games"]["zzz"]["entries"]["4"]["status"], "seeded")

    def test_historical_evidence_on_catalog_switch_preserves_existing_delivery(self):
        self.cycle(0)
        self.assertEqual(self.cycle(1, NEW), [NEW.name])
        self.store.pending_deliveries("zzz", NEW.entry_id, ["a", "b"], enabled=True)
        self.store.record_delivery("zzz", NEW.entry_id, "a", result="sent")
        moved = replace(NEW, entry_id="3", released_at=START.isoformat(), raw={"cn_historical": True})
        self.reload()
        self.assertEqual(self.cycle(2, moved), [NEW.name])
        self.assertEqual(self.store.pending_deliveries("zzz", "3", ["a", "b"], enabled=True), ["b"])
        self.assertEqual(self.calls, [[NEW.name]])

    def test_new_candidate_waits_after_auxiliary_failure(self):
        self.game.probe_previews = Mock(side_effect=[set(), RuntimeError(), {"2"}, set()])
        self.cycle(0)
        self.assertFalse(self.cycle(1, NEW))
        self.assertFalse(self.cycle(2, NEW))
        self.assertFalse(self.calls)
        self.assertEqual(self.cycle(3, NEW), [NEW.name])

    def test_legacy_expired_missing_topic_recovers_but_not_unrelated_gaps(self):
        self.game = _FakeAdapter("wuthering_waves", "鸣潮")
        self.reload()
        self.cycle(0)
        node = self.store.reload()["games"][self.game.game_id]
        node.pop("preview_reviewed")
        for eid, gaps in (("2", ["weapons", "teams", "echoes", "skills"]), ("3", ["materials"])):
            node["entries"][eid] = dict(node["entries"]["1"], entry_id=eid, name="角色" + eid,
                                        status="expired", missing_fields=gaps)
        self.store.save()
        self.reload()
        self.assertEqual(self.cycle(25, CatalogEntry("2", "角色2"), CatalogEntry("3", "角色3")), ["角色2"])

    def test_legacy_baseline_and_recent_expiry_recover_only_with_evidence(self):
        self.cycle(0, NEW)
        data = self.store.reload()
        node = data["games"]["zzz"]
        node.pop("preview_reviewed")
        old = node["entries"]["1"]
        for eid, status, missing in [("3", "expired", ["guide_pending"]), ("4", "expired", ["teams"]),
                                     ("5", "pushed", []), ("6", "skipped", [])]:
            node["entries"][eid] = dict(old, entry_id=eid, name="角色" + eid, status=status,
                                        missing_fields=missing)
        self.store.save()
        self.reload()
        entries = [CatalogEntry(eid, "角色" + eid, is_preview=eid in ("5", "6")) for eid in "3456"]
        self.assertEqual(self.cycle(20, replace(NEW, is_preview=True), *entries), ["角色3"])
        self.store.mark_pushed("zzz", "3")
        self.assertEqual(self.cycle(21, replace(NEW, is_preview=False), *entries), [NEW.name])
        self.assertEqual(self.calls, [["角色3"], [NEW.name]])

    def test_old_baseline_missing_on_upgrade_is_reviewed_when_it_returns(self):
        self.cycle(0, NEW)
        node = self.store.reload()["games"]["zzz"]
        node.pop("preview_reviewed")
        for rec in node["entries"].values():
            rec.pop("preview_unknown", None)
        self.store.save()
        self.game.probe_previews = Mock(side_effect=[set(), {"2"}, set()])
        self.assertFalse(self.cycle(1))
        self.reload()
        self.assertFalse(self.cycle(2, NEW))
        self.assertEqual(self.cycle(3, NEW), [NEW.name])
        self.assertEqual(self.calls, [[NEW.name]])
        self.store.mark_pushed("zzz", NEW.entry_id)
        self.assertFalse(self.cycle(4, NEW))

    def test_missing_ready_entries_do_not_block_new_cards_and_resume_on_return(self):
        batch = [CatalogEntry(str(i), f"角色{i}") for i in range(3, 8)]
        self.cycle(0)
        self.assertEqual(len(self.cycle(1, *batch)), 5)
        self.reload()
        self.assertEqual(self.cycle(2, NEW), [NEW.name])
        self.store.mark_pushed("zzz", NEW.entry_id)
        self.reload()
        self.assertEqual(self.cycle(3, NEW, *batch), [e.name for e in batch])
        self.assertEqual(self.calls, [[e.name for e in batch], [NEW.name]])

    def test_returning_backlog_still_trips_limit_after_slow_guide_check(self):
        batch = [CatalogEntry(str(i), f"角色{i}") for i in range(3, 8)]
        self.cycle(0)
        self.pending = True
        self.assertFalse(self.cycle(1, NEW))
        self.pending = False
        self.assertEqual(len(self.cycle(2, *batch)), 5)
        self.assertEqual(self.cycle(18, NEW), [NEW.name])
        self.reload()
        self.assertFalse(self.cycle(19, NEW, *batch))
        self.assertFalse(self.store.get_pending_ready_items("zzz"))

    def test_low_frequency_checks_rotate_and_revision_change_wakes_up(self):
        second = CatalogEntry("3", "另一人")
        self.cycle(0)
        self.pending = True
        self.cycle(1, NEW, second)
        self.assertFalse(self.cycle(16, NEW, second))
        self.assertFalse(self.cycle(16.2, NEW, second))
        self.assertFalse(self.cycle(16.4, NEW, second))
        self.assertEqual(self.calls, [[NEW.name, second.name], [NEW.name], [second.name]])
        self.pending = False
        self.assertEqual(self.cycle(16.5, replace(NEW, update_at="v2"), second), [NEW.name])
        self.store.mark_pushed("zzz", "2")
        self.assertEqual(self.cycle(18, replace(NEW, update_at="v2"), second), [second.name])

    def test_preview_flood_does_not_revive_after_release(self):
        batch = [CatalogEntry(str(i), "角色" + str(i), is_preview=True) for i in range(2, 8)]
        self.cycle(0, *batch)
        self.assertFalse(self.cycle(1, *(replace(e, is_preview=False) for e in batch)))
        self.assertFalse(self.calls)

    def test_unknown_first_mark_can_be_rechecked_but_established_role_stays_silent(self):
        older = CatalogEntry("3", "旧角色", is_preview=False)
        self.cycle(0, NEW, older)
        self.assertFalse(self.cycle(1, replace(NEW, is_preview=True), replace(older, is_preview=True)))
        self.assertEqual(self.cycle(24, replace(NEW, is_preview=False), older), [NEW.name])
        self.assertEqual(self.calls, [[NEW.name]])

    def test_slow_entries_do_not_trigger_flood_protection_for_later_batch(self):
        entries = [CatalogEntry(str(i), f"角色{i}") for i in range(2, 8)]
        self.cycle(0)
        self.pending = True
        self.cycle(1, *entries[:3])
        self.cycle(22, *entries)
        self.assertEqual(len(self.calls[-1]), 4)
        self.reload()
        self.pending = False
        self.assertEqual(len(self.cycle(23, *entries)), 4)
        self.assertEqual(self.store.get_game_summary("zzz")["counts"]["seeded"], 1)

    def test_pending_revision_changes_require_a_new_card_before_retry(self):
        self.cycle(0)
        self.assertEqual(self.cycle(1, NEW), [NEW.name])
        self.store.pending_deliveries("zzz", "2", ["a", "b"], enabled=True)
        self.store.record_delivery("zzz", "2", "a", result="sent")
        self.store.record_delivery("zzz", "2", "b", result="failed")
        changed = replace(NEW, update_at="v2")
        self.game.catalog = [OLD, changed]
        with patch.object(self.scheduler, "sync_executor", return_value={"returncode": 1}):
            report = self.scheduler.run_game_cycle(self.game, now=START + timedelta(days=2))
            self.assertFalse(report.ready_items)
            self.assertEqual(report.failed_names, [NEW.name])
        self.reload()
        self.assertEqual(self.cycle(3, changed), [NEW.name])
        self.assertEqual(self.store.pending_deliveries("zzz", "2", ["a", "b"], enabled=True), ["b"])
        # 目录未变、磁盘却回到了旧修订，同样不能发。
        path = self.root.for_game("zzz").chars_dir / f"{NEW.name}.json"
        path.write_text(path.read_text(encoding="utf-8").replace("v2", "v1"), encoding="utf-8")
        self.assertFalse(self.cycle(4, changed))
        self.assertEqual(self.cycle(5, changed), [NEW.name])
        self.assertEqual(self.store.pending_deliveries("zzz", "2", ["a", "b"], enabled=True), ["b"])

    def test_abandoned_retry_is_no_longer_counted_as_pending(self):
        self.cycle(0)
        self.cycle(1, NEW)
        self.store.pending_deliveries("zzz", "2", ["a", "b"], enabled=True)
        self.store.record_delivery("zzz", "2", "a", result="sent")
        self.store.record_sync_outcome("zzz", NEW, ready=False, now=START + timedelta(days=2))
        self.assertFalse(self.cycle(95, NEW))
        self.assertEqual(self.store.delivery_counts("zzz", "a")["sent"], 1)
        self.assertEqual(self.store.delivery_counts("zzz", "b")["skipped"], 1)
        self.assertEqual(self.store.delivery_counts("zzz", "b")["pending"], 0)

    def test_bad_nested_state_is_backed_up_before_reset(self):
        for cls, path, data in [
            (SubscriptionStore, self.root.subscriptions_path, {"sessions": {"g": {"ids": []}}}),
            (PushStateStore, self.root.push_state_path,
             {"games": {"zzz": {"entries": {"2": {"deliveries": {"s": {"status": "invalid"}}}}}}}),
            (PushStateStore, self.root.push_state_path,
             {"games": {"wuthering_waves": {"entries": {}, "pending_previews": [None]}}}),
        ]:
            path.write_text(json.dumps(data), encoding="utf-8")
            backup = cls(path).last_corrupt_backup
            self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), data)
            self.assertIsNone(cls(path).last_corrupt_backup)
