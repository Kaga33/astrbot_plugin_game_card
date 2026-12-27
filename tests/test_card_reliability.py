"""跨入口、巡检与缓存的离线回归。只操作临时目录。"""

from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import api_server
from core import get_adapter
from core.dict_cache import AssetLocalizer, card_regressions, first_asset_url, resolve_rsc_value
from core.games.base import is_profile_query
from core.help_card import compute_help_cache_key, render_help_card_png
from core.models import CatalogEntry
from core.paths import LEGACY_PLUGIN_NAME, PLUGIN_NAME, RuntimePaths, get_runtime_paths
from core.quality import detect_english_leak, evaluate_card_quality
from core.renderer import (
    _inline_card_images, _offline_render, create_jinja_env, load_weapon_type_icon_uri, render_local_cards,
    render_single_json, rewrite_paths_for_render,
)
from core.scheduler import UpdateScheduler
from core.storage import staging_file
from core.subscriptions import PushStateStore, SubscriptionStore, parse_subscription_targets
from core.sync_result import SyncSnapshot
from core.syncer import main as legacy_main


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.paths = RuntimePaths.from_data_dir(self.root / "instance")
        self.gp = self.paths.for_game("zzz")
        self.gp.ensure_dirs()
        self.a = get_adapter("zzz")
        self.name = "测试角色"
        self.jp = self.gp.chars_dir / f"{self.name}.json"
        self.png = self.gp.cards_dir / f"{self.name}.png"
        self.entry = CatalogEntry("id", self.name, update_at="r2")
        self.cooldowns = patch.object(api_server, "_LAST_ONLINE_SYNC_AT", {})
        self.cooldowns.start()
        self.addCleanup(self.cooldowns.stop)

    def write_card(self, rev, stamp, name=None):
        n = name or self.name
        data = {"meta": {"game_id": "zzz", "catalog_update_at": rev, "fetched_at": stamp},
                "character": {"name": n, "element": "冰"}}
        (self.gp.chars_dir / f"{n}.json").write_text(json.dumps(data), encoding="utf-8")
        (self.gp.cards_dir / f"{n}.png").write_bytes(stamp.encode())

    def test_successful_exit_without_target_must_retry_even_after_offline_redraw(self):
        self.write_card("r1", "t1")
        scheduler = UpdateScheduler(runtime_paths=self.paths, adapters=[self.a])
        scheduler.push_state.seed_baseline("zzz", [CatalogEntry("id", self.name, update_at="r1")])
        with patch.object(self.a, "probe_catalog", return_value=[self.entry]):
            def render_only(*args, **kwargs):
                with _offline_render(self.jp, self.png, "zzz", "new") as (_, tmp):
                    tmp.write_bytes(b"style")
                return {"returncode": 0}

            for sync in (lambda *a, **k: {"returncode": 0, "total": 0}, render_only):
                scheduler.sync_executor = sync
                report = scheduler.run_game_cycle(self.a)
                self.assertEqual(report.synced_count, 0)
                self.assertEqual(report.failed_names, [self.name])
                self.assertEqual(scheduler.probe_game(self.a).silent_targets, [self.entry])
            def refresh(*args, **kwargs):
                self.write_card("r2", "t2")
                return {"returncode": 0}

            scheduler.sync_executor = refresh
            self.assertEqual(scheduler.run_game_cycle(self.a).synced_count, 1)
            self.assertEqual(scheduler.run_game_cycle(self.a).synced_count, 0)

    def test_catalog_revision_is_required_when_probed(self):
        self.write_card("r1", "before")
        old, _ = SyncSnapshot.read(self.gp, self.name)
        for rev in (None, "r1", "r2"):
            self.write_card(rev, "updated-" + str(rev))
            current, _ = SyncSnapshot.read(self.gp, self.name)
            self.assertEqual(current.refreshed(old, "r2"), rev == "r2")

    def test_new_watching_and_pending_share_one_push_limit(self):
        scheduler = UpdateScheduler(runtime_paths=self.paths, adapters=[self.a])
        state = scheduler.push_state
        t = datetime(2026, 12, 22, tzinfo=timezone.utc)
        entries = [CatalogEntry(str(i), "角色" + str(i)) for i in range(9)]
        state.seed_baseline("zzz", entries[:1], now=t)
        state.diff_catalog("zzz", entries[:5], now=t + timedelta(hours=1))
        state.record_sync_outcome("zzz", entries[1], ready=True, now=t + timedelta(hours=1))
        with patch.object(self.a, "probe_catalog", return_value=entries):
            plan = scheduler.probe_game(self.a, now=t + timedelta(hours=2), max_new_per_cycle=5)
            self.assertEqual(plan.push_targets, entries[5:])
            for entry in plan.push_targets:
                state.record_sync_outcome("zzz", entry, ready=True, now=t + timedelta(hours=2))
            self.assertEqual(state.sanitize_ready_backlog("zzz", max_ready=5), 0)
            for entry in [entries[1], *plan.push_targets]:
                state.mark_pushed("zzz", entry.entry_id, now=t + timedelta(hours=2))
            later = scheduler.probe_game(self.a, now=t + timedelta(hours=3), max_new_per_cycle=5)
            self.assertEqual(later.push_targets, entries[2:5])

    def test_partial_batch_counts_only_updated_character(self):
        other = "另一位"
        self.write_card("r1", "t1")
        self.write_card("r1", "t1", other)
        def partial(*args, **kwargs):
            self.write_card("r2", "t2")
            return {"returncode": 1}
        scheduler = UpdateScheduler(runtime_paths=self.paths, adapters=[self.a], sync_executor=partial)
        scheduler.push_state.seed_baseline("zzz", [CatalogEntry("id", self.name), CatalogEntry("b", other)])
        with patch.object(self.a, "probe_catalog", return_value=[self.entry, CatalogEntry("b", other, "r2")]):
            report = scheduler.run_game_cycle(self.a)
            self.assertEqual(report.failed_names, [other])
            self.assertEqual(report.synced_count, 1)
            self.assertEqual(report.ready_items, [])

    def test_on_demand_requires_unique_catalog_and_no_noise(self):
        args = {"data_dir": self.paths.data_dir}
        with patch.object(self.a, "probe_catalog", return_value=[self.entry]) as probe, \
             patch.object(self.a, "sync_all") as sync:
            for word in ("为什么", "攻略", "。", "x" * 21):
                self.assertFalse(is_profile_query(word))
                with self.assertRaises((FileNotFoundError, ValueError)):
                    self.a.ensure_character_card(word, **args)
            with self.assertRaises(FileNotFoundError):
                self.a.ensure_character_card(self.name, force_render=True, **args)
            probe.assert_not_called()
            with self.assertRaises(FileNotFoundError):
                self.a.ensure_character_card("未实装", **args)
            probe.return_value = [self.entry, CatalogEntry("2", self.name + "乙")]
            with self.assertRaises(ValueError):
                self.a.ensure_character_card("测试", **args)
            sync.assert_not_called()
            def write(**kwargs):
                self.assertEqual(kwargs["chars"], [self.name])
                self.write_card("r2", "new")
                return {"updated": 1}
            sync.side_effect = write
            self.assertEqual(self.a.ensure_character_card(self.name, **args), (self.name, self.png))

    def test_forced_sync_does_not_claim_old_file(self):
        self.write_card("r1", "original")
        query = "/card?game=zzz&name=" + self.name + "&sync=1"
        for stats in ({"failed": 1}, {"updated": 1}, {"total": 0, "failed": 0}):
            with patch.object(self.a, "probe_catalog", return_value=[self.entry]), \
                 patch.object(self.a, "sync_all", return_value=stats):
                response = api_server.dispatch_api_request(query, runtime_paths=self.paths, allow_online_sync=True)
                self.assertGreaterEqual(response[0], 400)
                self.assertEqual(self.png.read_bytes(), b"original")

    def test_forced_sync_reads_the_new_artifact(self):
        self.write_card("r1", "original")
        def refresh(**kwargs):
            self.assertTrue(kwargs["force"])
            self.write_card("r2", "refreshed")
            return {"updated": 1, "total": 1, "failed": 0}
        with patch.object(self.a, "probe_catalog", return_value=[self.entry]), \
             patch.object(self.a, "sync_all", side_effect=refresh):
            query = "/card?game=zzz&name=" + self.name + "&sync=1"
            code, _, body, _ = api_server.dispatch_api_request(query, runtime_paths=self.paths, allow_online_sync=True)
            self.assertEqual((code, body), (200, b"refreshed"))

    def test_real_http_handler_hides_query_and_preflights_without_sync(self):
        self.write_card("r1", "original")
        from uuid import uuid4
        secret = uuid4().hex
        class Handler(api_server.CardHttpHandler):
            api_token = secret
            runtime_paths = self.paths
            cors_origin = "https://example.test"
        log = io.StringIO()
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv, redirect_stdout(log):
            worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
            worker.start()
            conn = HTTPConnection(*srv.server_address, timeout=5)
            try:
                conn.request("OPTIONS", "/card")
                response = conn.getresponse()
                self.assertEqual(response.status, 204)
                self.assertIn("Authorization", response.getheader("Access-Control-Allow-Headers"))
                response.read()
                from urllib.parse import urlencode
                query = "/card?" + urlencode({"game": "zzz", "name": self.name, "token": secret})
                with patch.object(self.a, "ensure_character_card", return_value=(self.name, self.png)):
                    conn.request("GET", query)
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("Cache-Control"), "private, no-store")
                    self.assertEqual(response.read(), b"original")
            finally:
                conn.close()
                srv.shutdown()
                worker.join(timeout=3)
        self.assertNotIn(secret, log.getvalue())

    def test_asset_failures_are_isolated_and_not_fingerprinted(self):
        def fetch(url, path, force):
            if path.name == "err.png":
                raise OSError("模拟单图异常")
            if path.name == "good.png":
                path.write_bytes(b"asset")
            return True
        images = {}
        manifest = {}
        loader = AssetLocalizer(self.gp, url_manifest=manifest, download_fn=fetch)
        for name in ("err", "good", "empty"):
            loader.bind(images, name, f"https://example.org/{name}.png", f"assets/{name}.png")
        loader.bind(images, "outside", "https://example.org/x", "../bad.png")
        loader.flush()
        self.assertEqual(images, {"good": "assets/good.png", "err": "", "empty": "", "outside": ""})
        self.assertEqual(set(manifest), {"assets/good.png"})
        self.assertFalse(loader._jobs)
        self.assertEqual(first_asset_url("http://localhost/img", "//example.org/img"), "https://example.org/img")

    def test_equal_issue_count_and_lost_guide_fields(self):
        old = {"character": {"name": self.name, "portrait_stand_local": "p"},
               "materials": {"ascension_60": [{"name": "甲"}]}}
        new = deepcopy(old)
        new["materials"]["ascension_60"][0]["icon_local"] = "ok"
        new["meta"] = {"degraded": True}
        self.assertEqual(evaluate_card_quality("zzz", old), ["missing_material_icon"])
        self.assertIn("degraded_sync", card_regressions(old, new, game_id="zzz"))
        old = {"meta": {"zzz_guide_version": 1}, "character": {"name": self.name, "rarity_grade": "S"},
               "w_engines": {"items": [{"name": "音擎", "rarity_grade": "A"}]},
               "skills": {"priority_text": "核心技", "priority": [{"name": "核心技"}]}}
        new = deepcopy(old)
        new["skills"]["priority_text"] = ""
        new["character"]["rarity_grade"] = ""
        new["w_engines"]["items"][0]["rarity_grade"] = ""
        reasons = card_regressions(old, new, game_id="zzz")
        for field in ("skills:priority_text", "rarity_grade", "w_engine_rarity"):
            self.assertIn("coverage_lost:" + field, reasons)

    def test_two_flat_layouts_migrate_without_marker_collision(self):
        target = self.root / PLUGIN_NAME
        for directory, name in ((target, "现有"), (self.root / LEGACY_PLUGIN_NAME, "旧版")):
            (directory / "chars").mkdir(parents=True)
            (directory / "chars" / (name + ".json")).write_text("{}")
        for _ in range(2):
            chars = get_runtime_paths(target).for_game("wuthering_waves").chars_dir
            self.assertEqual({p.stem for p in chars.glob("*.json")}, {"现有", "旧版"})

    def test_serialized_stores_corrupt_backup_and_duplicate_catalog(self):
        subs = SubscriptionStore(self.paths.subscriptions_path)
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda n: subs.subscribe(str(n), ["zzz"]), range(32)))
        self.assertEqual(len(SubscriptionStore(subs.path).list_subscribers("zzz")), 32)
        subs.path.write_text('{"sessions": {"bad": 1}}')
        SubscriptionStore(subs.path)
        SubscriptionStore(subs.path)
        self.assertEqual(len(list(subs.path.parent.glob("subscriptions.json.corrupt-*"))), 1)
        state = PushStateStore(self.paths.push_state_path)
        state.seed_baseline("zzz", [CatalogEntry("0", "原角色")])
        diff = state.diff_catalog("zzz", [self.entry] * 7)
        self.assertEqual(diff.new_entries, [self.entry])
        self.assertFalse(parse_subscription_targets("绝" * 1200).game_ids)

    def test_atomic_rollback_and_bad_metadata(self):
        self.png.write_bytes(b"original")
        with self.assertRaises(ValueError):
            with staging_file(self.png) as tmp:
                tmp.write_bytes(b"broken")
                raise ValueError
        self.assertEqual(self.png.read_bytes(), b"original")
        self.assertFalse(tmp.exists())
        self.jp.write_text(json.dumps({"character": {"name": self.name}, "meta": None}))
        with self.assertRaises(ValueError):
            with _offline_render(self.jp, self.png, "zzz", "version"):
                self.fail("无效元数据不能进入重绘")
        self.assertEqual(self.png.read_bytes(), b"original")

    def test_reference_and_template_boundaries(self):
        self.assertEqual(resolve_rsc_value("$1", {"1": '"$2"', "2": '{"item": 3}'}), {"item": 3})
        self.assertIsNone(resolve_rsc_value("$1", {"1": "$undefined"}))
        self.assertIsNone(resolve_rsc_value("$1", {"1": "$2", "2": "$1"}))
        self.assertFalse(any(map(detect_english_leak, ("ATK%", "DEF%", "HP%"))))
        self.assertTrue(detect_english_leak("Attack"))
        self.assertNotEqual(compute_help_cache_key({"games": [{"display_name": "甲"}]}),
                            compute_help_cache_key({"games": [{"display_name": "乙"}]}))
        with self.assertRaises(ValueError):
            self.paths.for_game("not/a/game")
        self.assertFalse(load_weapon_type_icon_uri("../logo"))

    def test_templates_accept_missing_optional_sections(self):
        env = create_jinja_env()
        for gid in ("zzz", "endfield", "nte", "wuthering_waves"):
            with self.subTest(game=gid):
                template = env.get_template(get_adapter(gid).template_name)
                result = template.render(character={"name": self.name}, meta={"guide_pending": True})
                self.assertIn(self.name, result)
                self.assertNotIn("built-in method", result)

    def test_embedded_assets_are_scoped_to_current_card_and_keep_original_bytes(self):
        from PIL import Image
        f = self.gp.shared_assets_dir / "双重 #素材.png"
        Image.new("RGBA", (64, 55), (100, 10, 230, 32)).save(f, format="PNG")
        files = {}
        raw = {"items": [{"icon_local": f.relative_to(self.gp.data_dir).as_posix()}]}
        ctx = rewrite_paths_for_render(raw, self.gp.data_dir, local_files=files)
        uri = ctx["items"][0]["icon_local"]
        self.assertEqual(files, {uri: f})
        self.assertFalse(raw["items"][0]["icon_local"].startswith("file:"))
        html = _inline_card_images(f"""<img src="{uri}"><img src='{uri}'>""", files)
        self.assertEqual(html.count("data:image/png;base64," + base64.b64encode(f.read_bytes()).decode()), 2)
        self.assertNotIn("file:", html)
        with self.assertRaisesRegex(ValueError, "未核实"):
            _inline_card_images(f'<img src="{uri}">', {})
        f.write_bytes(b"not an image")
        with self.assertRaises(OSError):
            _inline_card_images(f'<img src="{uri}">', files)
        self.assertEqual(_inline_card_images("<p>没有显示的图片</p>", files), "<p>没有显示的图片</p>")

    def test_card_and_help_renderers_use_offline_pages_and_validate_cache(self):
        from PIL import Image
        self.write_card("r1", "t1")
        module = MagicMock()
        browser = module.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
        page = browser.new_page.return_value
        page.evaluate.side_effect = lambda code: 1400 if "Math.ceil" in code else []
        shoot = page.locator.return_value.screenshot
        def save_png(*, path):
            Image.new("RGB", (9, 12)).save(path, format="PNG")
        shoot.side_effect = save_png
        with patch.dict(sys.modules, {"playwright.sync_api": module}):
            target, size = render_single_json(self.jp, data_dir=self.paths.data_dir, game_id="zzz")
            self.assertEqual((target, size), (self.png, (9, 12)))
            stats = render_local_cards([self.name], data_dir=self.paths.data_dir, game_id="zzz")
            self.assertEqual(stats["updated"], 1)
            self.assertEqual(json.loads(self.jp.read_text(encoding="utf-8"))["meta"]["fetched_at"], "t1")
            cache, hit = render_help_card_png(runtime_paths=self.paths)
            self.assertFalse(hit)
            self.assertEqual(render_help_card_png(runtime_paths=self.paths), (cache, True))
            cache.write_bytes(b"broken-cache")
            self.assertEqual(render_help_card_png(runtime_paths=self.paths), (cache, False))
            self.assertEqual(shoot.call_count, 4)
            original = cache.read_bytes()
            shoot.side_effect = lambda **kw: Path(kw["path"]).write_bytes(b"invalid")
            with self.assertRaises(OSError):
                render_help_card_png(runtime_paths=self.paths, force=True)
            self.assertEqual(cache.read_bytes(), original)
        self.assertTrue(all(c.kwargs["offline"] for c in browser.new_page.call_args_list))
        page.goto.assert_not_called()
        self.assertEqual(page.set_content.call_count, 5)
        self.assertTrue(all("file:" not in c.args[0] and 'id="card-root"' in c.args[0]
                            for c in page.set_content.call_args_list))
        self.assertFalse(list(self.gp.output_dir.glob("_render_tmp*")))
        self.assertFalse(list(self.paths.output_dir.glob("_help_tmp*")))

    def test_legacy_cli_returns_status_and_forwards_proxy(self):
        with patch("core.syncer.sync_wiki", return_value={"failed": 1}) as sync:
            self.assertEqual(legacy_main(["--proxy", "test-proxy"]), 1)
            self.assertEqual(sync.call_args.kwargs["proxy"], "test-proxy")
