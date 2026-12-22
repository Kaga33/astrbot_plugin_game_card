"""鸣潮首巡预告的纯 HTTP 核对，覆盖攻略滞后和图标滞后。"""

import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from core.games.wuthering_waves import WutheringWavesAdapter
from core.models import CatalogEntry


NOW = datetime(2026, 12, 21, 16, tzinfo=timezone.utc)


def _entry(eid="1", name="露希尔", number=2):
    return CatalogEntry(eid, name, raw={"entryId": int(eid), "content": {
        "title": name, "linkConfig": {"entryId": eid}, "showTeaserIcon": True,
        "showTeaserIconNum": number, "teaserDateRange": ["2026-12-22 00:00:00", "2026-12-23 00:00:00"],
    }})


def _response(data, *, code=200):
    return io.BytesIO(json.dumps({"code": code, "success": True, "data": data}).encode())


def _tree():
    rows = [{"id": i + 1, "name": f"角色{i}"} for i in range(50)] + [{"id": 51, "name": "安娜"}]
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
        self.assertEqual(self.ww.probe_previews(entries, now=NOW), {"1"})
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

    def test_stale_bad_or_excessive_teasers_skip_requests(self):
        bad = _entry()
        bad.raw["content"]["linkConfig"]["entryId"] = "9"
        for entries, now in [
            ([_entry()], NOW - timedelta(seconds=1)),
            ([_entry()], NOW + timedelta(days=1)),
            ([_entry(number=3), bad], NOW),
            ([_entry(), _entry("2", "安娜"), _entry("3", "第三人")], NOW),
        ]:
            self.assertFalse(self.ww.probe_previews(entries, now=now))
        self.open.assert_not_called()

    def test_existing_topic_or_non_preview_is_silent(self):
        for replies in [
            [_tree(), _detail(group="共鸣者")],
            [_tree(), _detail(link="攻略 https://wiki.kurobbs.com/mc/item/777")],
        ]:
            self.open.side_effect = replies
            self.assertFalse(self.ww.probe_previews([_entry(number=1)], now=NOW))
        self.open.side_effect = [_tree()]
        self.assertFalse(self.ww.probe_previews([_entry("2", "安娜", 1)], now=NOW))

    def test_unreliable_tree_or_wrong_identity_defers_review(self):
        for replies in [
            [TimeoutError()], [_response({}, code=503)], [_response({"children": []})],
            [_tree(), OSError()], [_tree(), _detail(name="露希尔2")],
            [_tree(), _detail(eid="3")], [_tree(), _detail(title="安娜")],
            [_tree(), _response({"id": "1", "name": "露希尔"})],
        ]:
            with self.subTest(replies=replies), self.assertRaises(RuntimeError):
                self.open.side_effect = replies
                self.ww.probe_previews([_entry(number=1)], now=NOW)
