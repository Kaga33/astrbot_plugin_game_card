"""命令行与 HTTP 仅从选中的本地角色导出全量需求，不触碰用户记录。"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import urlencode

import api_server
from cli import main
from core import RuntimePaths, get_adapter
from core.card_transaction import CardRecoveryError
from core.material_export import plan_payload
from core.materials import MaterialMenu, build_plan
from tests.test_materials import WW, profile, query, store_card


class MaterialExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)

    def api(self, query_string, status=200, **kwargs):
        code, mime, body, headers = api_server.dispatch_api_request(
            "/materials?" + query_string, runtime_paths=self.paths, **kwargs,
        )
        data = json.loads(body)
        self.assertEqual(code, status, data)
        self.assertEqual(mime, "application/json; charset=utf-8")
        if status != 401:
            self.assertEqual(headers.get("Cache-Control"), "no-store")
        if status != 200:
            self.assertEqual(set(data), {"error"})
            self.assertNotIn(str(self.paths.data_dir), data["error"])
        return data

    def cli(self, args, code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            rc = main(["--data-dir", str(self.paths.data_dir), "--json", *args])
        self.assertEqual(rc, code, err.getvalue())
        if rc:
            self.assertEqual(out.getvalue(), "")
            self.assertIn("[ERROR]", err.getvalue())
            return None
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    def test_both_interfaces_share_resolved_names_costs_and_no_private_fields(self):
        store_card(self.paths, profile())
        store_card(self.paths, profile("安娜"))
        game = get_adapter(WW)
        qs = urlencode([("game", "ww"), ("name", "安娜"), ("name", "长离"), ("target", "突破 2-4 3-5")])
        with patch("core.user_records.UserRecords.read", side_effect=AssertionError), \
                patch.object(game, "probe_catalog", side_effect=AssertionError), \
                patch.object(game, "ensure_character_card", side_effect=AssertionError):
            api = self.api(qs, allow_online_sync=True)
            cli = self.cli(["--game", "鸣潮", "--materials", "安娜", "长离", "突破", "2-4", "3-5"])
        self.assertEqual(api, cli)
        self.assertEqual(api["members"], [{"name": "安娜", "range": [2, 4]}, {"name": "长离", "range": [3, 5]}])
        self.assertEqual((api["game_id"], api["group"], api["slot"]), (WW, "突破", None))
        self.assertEqual(api["warnings"], [])
        self.assertEqual(len(api["items"]), 1)
        item = api["items"][0]
        self.assertEqual((item["name"], item["need"], item["partial"], item["estimated"]), ("贝币", 36, False, False))
        self.assertEqual([c["need"] for c in item["contributions"]], [12, 24])
        self.assertEqual(api["format"], 1)
        for folder in ("rosters", "inventories", "material_plans", "help_cache"):
            self.assertFalse((self.paths.data_dir / folder).exists())

    def test_all_pages_exported_without_exposing_stock_plan_or_path(self):
        card = profile(extra=18)
        card["materials"]["ascension_90"][0]["icon_local"] = "assets/shared/mat_abc012abc012.png"
        store_card(self.paths, card)
        api = self.api("name=长离")
        self.assertEqual(api, self.cli(["--materials", "长离"]))
        self.assertEqual(len(api["items"]), 20)
        self.assertEqual(api["items"][-1]["name"], "材料18")
        self.assertIsNone(api["members"][0]["range"])
        self.assertIsNone(api["group"])
        private_plan = build_plan(query("ww 长离 缺口 第2页"), "鸣潮", [card], {"贝币": 93201})
        payload = plan_payload(replace(private_plan, saved_name="私人目标", trial=True))
        self.assertEqual(payload, api)
        for key in ("93201", "私人目标", "held", "missing", "saved_name", "stock", "icon", "assets/"):
            self.assertNotIn(key, json.dumps(payload, ensure_ascii=False))

    def test_legacy_counts_null_and_known_bounds_are_distinct(self):
        raw = profile()
        raw["materials"]["ascension_90"][0].pop("count")
        raw["materials"]["ascension_90"][1]["count"] = "5"
        store_card(self.paths, raw)
        api = self.api("name=长离")
        currency, unknown = api["items"]
        self.assertTrue(api["warnings"])
        self.assertTrue(currency["partial"])
        self.assertEqual(currency["need"], 100)
        self.assertIsNone(currency["contributions"][0]["need"])
        self.assertEqual(currency["contributions"][1]["need"], 100)
        self.assertTrue(unknown["partial"])
        self.assertIsNone(unknown["need"])
        self.api("game=ww&name=长离&target=突破+2-4", 422)
        self.cli(["--materials", "长离", "突破", "2-4"], 1)
        store_card(self.paths, profile("星见雅", "zzz"))
        api = self.api("game=zzz&name=雅")
        self.assertEqual(api["members"][0]["name"], "星见雅")
        currency, material = api["items"]
        self.assertTrue(currency["estimated"])
        self.assertFalse(material["estimated"])
        self.assertEqual([p["estimated"] for p in currency["contributions"]], [False, True])

    def test_refuses_invalid_targets_excess_names_and_unrelated_options(self):
        store_card(self.paths, profile())
        store_card(self.paths, profile("安娜"))
        store_card(self.paths, profile("星见雅", "zzz"))
        for invalid in (
            "", "name=", "name=长离&name=", "name=长离&game=", "game=other&name=长离", "name=../角色",
            "name=长离&target=", "name=长离&target=，，", "name=长离&target=安娜", "name=长离&target=1-2",
            "name=长离&target=突破+0-7", "name=长离&target=图片", "name=长离&target=文字", "name=长离&target=缺口",
            "name=长离&target=第1页", "name=长离&target=突破&target=2-4", "name=长离&game=ww&game=ww",
            "name=长离&name=长离", "name=长离&sync=1", "name=长离&refresh=1", "name=长离&sender=p",
            "name=长离&stock=99", "name=长离&name=安娜&name=甲&name=乙&name=丙", "name=" + "长" * 129,
            "game=zzz&name=雅&name=星见雅",
        ):
            with self.subTest(qs=invalid):
                self.api(invalid, 400, allow_online_sync=True)
        for args in ([], ["--sync"], ["--materials", "长离", "缺口"], ["--materials", "长离", "第1页"],
                     ["--materials", "长离", "--refresh"], ["--materials", "长离", "--force"]):
            self.cli(args, 1)

    def test_existing_authorization_policy_runs_before_reading_cards(self):
        store_card(self.paths, profile())
        with patch("api_server.local_plan", side_effect=AssertionError):
            self.api("name=长离", 401, api_token="example")
            self.api("name=长离&token=无效", 401, api_token="example")
        rows = self.api("name=长离", api_token="example", headers={"Authorization": "Bearer example"})
        self.assertEqual(rows, self.api("name=长离", api_token="example", headers={"X-API-Token": "example"}))
        self.assertEqual(rows, self.api("name=长离&token=example", api_token="example"))

    def test_unknown_ambiguous_changed_held_and_recovery_fail_closed(self):
        for name in ("测试甲", "测试乙"):
            store_card(self.paths, profile(name))
        self.api("name=测试丙", 404)
        self.api("name=测试", 409)
        self.api("name=角色", 404)  # 泛称不做前缀匹配。
        self.api("name=测试甲&name=未命中", 404)
        with patch.object(get_adapter(WW), "allows_card_delivery", return_value=False):
            self.api("name=测试甲", 409)
        with patch.object(MaterialMenu, "current", return_value=False):
            self.api("name=测试甲", 409)
        for failure in (CardRecoveryError("local error"), OSError("private path")):
            with patch("api_server.local_plan", side_effect=failure):
                error = self.api("name=测试甲", 503)
                self.assertNotIn(str(failure), error["error"])

    def test_repeated_queries_and_concurrent_clients_keep_target_order(self):
        store_card(self.paths, profile())
        second = profile("安娜")
        second["materials"]["steps"]["ascension_90"]["突破"][0]["贝币"] = 11
        second["materials"]["ascension_90"][0]["count"] = 73
        store_card(self.paths, second)

        def request(i):
            names = ["安娜", "长离"] if i % 2 else ["长离", "安娜"]
            api = self.api(f"name={names[0]}&name={names[1]}&target=突破+0-1+1-2")
            self.assertEqual([m["name"] for m in api["members"]], names)
            return api["items"][0]["need"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(request, range(12))), [3, 13] * 6)
