"""同步必须服从最新目录和本地预告。上游、浏览器均使用替身，保留真实选择和状态落盘。"""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from unittest.mock import patch

import api_server
import cli
from core import RuntimePaths, get_adapter
from core.card_transaction import card_guard
from core.catalog import CatalogCache
from core.games.base import CardDeliveryHeld, _PROFILE_BACKOFF
from core.games.wuthering_waves import adapter as ww
from core.games.zzz import adapter as zzz
from core.preview_state import PreviewCheck
from core.renderer import _offline_render, render_and_commit_character
from tests.test_materials import WW, profile, store_card
from tests.test_preview_delivery import HOLD, NOW
from tests.test_ww_preview import _entry, _tree


def agent(marker="Forward", name=HOLD.name, eid=HOLD.entry_id):
    return {"content_id": eid, "name": name, "corner_mark": marker, "update_at": "v1"}


class PreviewSyncTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.paths = RuntimePaths.from_data_dir(stack.enter_context(tempfile.TemporaryDirectory()))
        self.gp = self.paths.for_game("zzz")
        self.gp.ensure_dirs()
        self.game = get_adapter("zzz")
        self.catalog = stack.enter_context(patch.object(zzz, "fetch_obc_catalog", return_value={"agents": [agent()]}))
        self.browser = stack.enter_context(patch("playwright.sync_api.sync_playwright"))
        self.dictionaries = stack.enter_context(patch.object(zzz, "fetch_hoyowiki_dictionaries", return_value={}))
        self.cooldowns = stack.enter_context(patch.object(api_server, "_LAST_ONLINE_SYNC_AT", {}))
        stack.enter_context(patch.object(api_server, "_CATALOG_CACHE", CatalogCache()))
        self.out = stack.enter_context(redirect_stdout(io.StringIO()))
        self.err = stack.enter_context(redirect_stderr(io.StringIO()))
        for func in ("build_en_zh_dictionaries", "fetch_prydwen_catalog_slugs", "fetch_bwiki_agent_fallback",
                     "fetch_prydwen_character", "fetch_obc_profile", "fetch_hoyowiki_agent_detail"):
            stack.enter_context(patch.object(zzz, func, return_value={}))

    def command(self, *args):
        return cli.main(["--data-dir", str(self.paths.data_dir), "--game", "zzz", "--sync", *args])

    def request(self, *, force=False, online=False, name="卡妈"):
        return api_server.dispatch_api_request(
            f"/card?game=zzz&name={name}&sync={int(force)}", runtime_paths=self.paths,
            allow_online_sync=online, sync_cooldown_seconds=60,
        )[0]

    def old_card(self):
        data = profile(HOLD.name, "zzz")
        data["meta"]["guide_pending"] = True
        jp = store_card(self.paths, data)
        png = self.gp.cards_dir / "卡芙卡.png"
        md = self.gp.kb_docs_dir / "卡芙卡.md"
        png.write_bytes(b"old-png")
        md.write_bytes(b"old-md")
        return {p: p.read_bytes() for p in (jp, md, png)}

    def test_first_forced_sync_records_forward_before_dictionaries_and_blocks_alias(self):
        self.assertEqual(self.command("--force", "--char", HOLD.name), 1)
        self.assertIn("预告", self.err.getvalue())
        self.assertEqual(self.request(), 409)
        self.assertFalse(self.paths.push_state_path.exists())
        for folder, ext in ((self.gp.chars_dir, "json"), (self.gp.kb_docs_dir, "md"), (self.gp.cards_dir, "png")):
            self.assertFalse((folder / f"{HOLD.name}.{ext}").exists())
        self.catalog.assert_called_once()
        self.dictionaries.assert_not_called()
        self.browser.assert_not_called()

    def test_segment_prefix_repeat_alias_and_exact_worker_cannot_overwrite_a_held_card(self):
        old = self.old_card()
        self.catalog.return_value = {"agents": [agent("Pre"), agent("Pre", "休琪·赫蒙德", "2354")]}
        self.game.query_catalog(runtime_paths=self.paths)
        for args in (("--char", "卡芙"), ("--char", "赫蒙德"), ("--char", "卡芙", "卡妈", "卡芙卡"),
                     ("--char", HOLD.name, HOLD.name), ("--exact-char=" + HOLD.name,), ("卡妈",)):
            with self.subTest(args=args):
                self.assertEqual(self.command("--force", *args), 1)
        self.assertEqual(self.request(), 409)
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.dictionaries.assert_not_called()
        self.browser.assert_not_called()

    def test_mixed_batch_updates_only_open_targets_and_full_sync_skips_previews(self):
        old = self.old_card()
        self.catalog.return_value = {"agents": [agent(), agent("None", "星见雅", "9")]}
        with patch.object(zzz, "assemble_zzz_character", return_value=(profile("星见雅", "zzz"), "kb")) as build, \
                patch.object(zzz, "render_and_commit_character", return_value=(1800, 2000)) as commit:
            for chars in (["卡芙", "星见", "卡芙卡"], None):
                result = self.game.sync_all(chars=chars, force=True, data_dir=self.paths.data_dir)
                self.assertEqual(result, {"total": 2, "updated": 1, "skipped": int(not chars), "failed": int(bool(chars))})
                self.assertEqual({p: p.read_bytes() for p in old}, old)
            self.assertEqual([c.args[0]["name"] for c in build.call_args_list], ["星见雅", "星见雅"])
            self.assertEqual([c.args[4].stem for c in commit.call_args_list], ["星见雅", "星见雅"])
        self.assertEqual(self.request(), 409)

    def test_missing_marker_and_conflicting_catalog_never_drop_previous_hold(self):
        self.game.query_catalog(runtime_paths=self.paths)
        for rows in ([agent(None)], [agent("None"), agent("Pre")]):
            self.catalog.return_value = {"agents": rows}
            self.assertEqual(self.command("--force", "--char", "卡芙"), 1)
            self.assertEqual(self.request(), 409)
        self.browser.assert_not_called()

    def test_fix_missing_reports_new_hold_even_when_old_profile_is_complete(self):
        old = self.old_card()
        with patch.object(zzz, "is_zzz_char_missing_data", return_value=False) as missing:
            self.assertEqual(self.command("--fix-missing", "--char", "卡芙"), 1)
            missing.assert_not_called()
        self.assertEqual(self.request(), 409)
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.dictionaries.assert_not_called()
        self.browser.assert_not_called()

    def test_offline_batch_skips_held_card_and_explicit_prefix_reports_failure_without_browser(self):
        old = self.old_card()
        self.game.query_catalog(runtime_paths=self.paths)
        self.assertEqual(self.command("--render-only", "--char", "卡芙"), 1)
        self.assertEqual(self.command("--render-only"), 0)
        self.assertIn("skipped=1, failed=0", self.out.getvalue())
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.catalog.assert_called_once()
        self.browser.assert_not_called()

    def test_automatic_limit_counts_only_eligible_missing_profiles(self):
        self.catalog.return_value = {"agents": [agent(), agent("None", "星见雅", "9"), agent("None", "艾莲", "8")]}
        with patch.object(zzz, "is_zzz_char_missing_data", return_value=True) as missing, \
                patch.object(zzz, "assemble_zzz_character", return_value=(profile("星见雅", "zzz"), "kb")), \
                patch.object(zzz, "render_and_commit_character", return_value=(1800, 2000)) as commit:
            stats = self.game.sync_all(limit=1, fix_missing=True, data_dir=self.paths.data_dir)
        self.assertEqual(stats, {"total": 2, "skipped": 1, "failed": 0, "updated": 1})
        self.assertEqual([c.args[0].stem for c in missing.call_args_list], ["星见雅"])
        self.assertEqual([c.args[4].stem for c in commit.call_args_list], ["星见雅"])

    def test_http_stage_two_detects_new_preview_and_refunds_this_cooldown(self):
        self.catalog.side_effect = [{"agents": [agent("None")]}, {"agents": [agent()]}]
        self.assertEqual(self.request(online=True, force=True), 409)
        self.assertEqual(self.request(), 409)
        self.assertEqual(self.catalog.call_count, 2)
        self.assertFalse(self.cooldowns)
        self.browser.assert_not_called()
        self.dictionaries.assert_not_called()

    def test_repair_does_not_return_old_png_after_new_marker_in_stage_two(self):
        old = self.old_card()
        self.catalog.side_effect = [{"agents": [agent("None")]}, {"agents": [agent("Pre")]}]
        self.assertEqual(self.request(online=True), 409)
        self.assertEqual(self.request(), 409)
        self.assertEqual(self.catalog.call_count, 2)
        self.assertFalse(self.cooldowns)
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.browser.assert_not_called()

    def test_late_held_response_does_not_remove_someone_elses_reservation(self):
        self.catalog.return_value = {"agents": [agent("None")]}

        def held(**kwargs):
            key, = self.cooldowns
            self.cooldowns[key] += 65
            raise CardDeliveryHeld("预告")

        with patch.object(self.game, "sync_all", side_effect=held):
            self.assertEqual(self.request(online=True, force=True), 409)
        self.assertEqual(len(self.cooldowns), 1)

    def test_concurrent_hold_wins_over_stale_sync_catalog(self):
        def fetch(**kwargs):
            if self.catalog.call_count == 2:
                PreviewCheck(self.paths, "zzz").publish([HOLD], NOW, query=False)
            return {"agents": [agent("None")]}

        self.catalog.side_effect = fetch
        self.assertEqual(self.request(online=True, force=True), 409)
        self.assertEqual(self.request(), 409)
        self.assertFalse(self.cooldowns)
        self.browser.assert_not_called()

    def test_concurrent_unrelated_hold_keeps_both_restrictions_and_no_backoff(self):
        old = self.old_card()
        other = replace(HOLD, entry_id="9", name="星见雅")

        def fetch(**kwargs):
            if self.catalog.call_count == 2:
                PreviewCheck(self.paths, "zzz").publish([other], NOW, query=False)
                return {"agents": [agent(), agent("None", other.name, other.entry_id)]}
            return {"agents": [agent("None")]}

        self.catalog.side_effect = fetch
        self.assertEqual(self.request(online=True), 409)
        self.assertEqual(self.request(), 409)
        check = PreviewCheck(self.paths, "zzz")
        self.assertCountEqual(json.loads(check.path.read_text(encoding="utf-8"))["holds"], [HOLD.name, other.name])
        self.assertNotIn(self.gp.cards_dir / f"{HOLD.name}.png", _PROFILE_BACKOFF)
        self.assertFalse(self.cooldowns)
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.browser.assert_not_called()

    def test_failed_preview_save_blocks_old_card_and_flushes_on_next_valid_check(self):
        self.old_card()
        before = PreviewCheck(self.paths, "zzz")
        with patch("core.preview_state.durable_write_text", side_effect=OSError("磁盘已满")):
            self.assertEqual(self.request(online=True), 409)
            self.assertEqual(self.request(), 409)
        self.assertFalse(before.path.exists())
        with self.assertRaisesRegex(RuntimeError, "变动"):
            before.publish([replace(HOLD, is_preview=False)], NOW, query=True)
        PreviewCheck(self.paths, "zzz").publish([replace(HOLD, name="星见雅", entry_id="9", is_preview=False)],
                                              NOW, query=True)
        self.assertIn(HOLD.name, json.loads(before.path.read_text(encoding="utf-8"))["holds"])
        self.assertEqual(self.request(), 409)
        PreviewCheck(self.paths, "zzz").publish([replace(HOLD, is_preview=False)], NOW, query=True)
        self.assertTrue(self.game.allows_card_delivery(HOLD.name, self.paths))
        self.assertFalse(self.cooldowns)

    def test_failed_stage_two_save_does_not_send_png_or_consume_cooldown(self):
        self.old_card()
        self.catalog.side_effect = [{"agents": [agent("None")]}, {"agents": [agent()]}]
        with patch("core.preview_state.durable_write_text", side_effect=OSError("磁盘已满")):
            self.assertEqual(self.request(online=True), 409)
        self.assertEqual(self.request(), 409)
        self.assertFalse(self.cooldowns)
        self.assertNotIn(self.gp.cards_dir / f"{HOLD.name}.png", _PROFILE_BACKOFF)
        PreviewCheck(self.paths, "zzz").publish([HOLD], NOW, query=False)
        self.assertEqual(self.request(), 409)
        self.browser.assert_not_called()

    def test_hold_confirmed_while_waiting_for_card_lock_prevents_read(self):
        self.old_card()
        waiting = threading.Event()

        def notify(game):
            waiting.set()
            return card_guard(game)

        with ThreadPoolExecutor(max_workers=1) as pool, patch("core.games.base.card_guard", side_effect=notify):
            with card_guard(self.gp):
                work = pool.submit(self.game.load_card_image, self.gp, self.gp.cards_dir / f"{HOLD.name}.png")
                self.assertTrue(waiting.wait(3))
                PreviewCheck(self.paths, "zzz").publish([HOLD], NOW, query=False)
            with self.assertRaises(CardDeliveryHeld):
                work.result(timeout=3)

    def test_hold_arriving_during_render_preserves_all_three_files(self):
        old = self.old_card()
        jp, md, png = old

        def draw(_page, _env, _payload, target, **kwargs):
            target.write_bytes(b"new")
            PreviewCheck(self.paths, "zzz").publish([HOLD], NOW, query=False)
            return 1800, 3000

        with patch("core.renderer.render_card_png", side_effect=draw), self.assertRaises(CardDeliveryHeld):
            render_and_commit_character(None, None, json.loads(old[jp]), "new", jp, md, png,
                                        game_id="zzz", runtime_paths=self.gp, adapter=self.game)
        PreviewCheck(self.paths, "zzz").publish([replace(HOLD, is_preview=False)], NOW, query=True)
        with self.assertRaises(CardDeliveryHeld), _offline_render(jp, png, "zzz", "new-version") as (_, tmp):
            draw(None, None, None, tmp)
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.assertFalse(list(self.gp.cards_dir.glob("*.tmp.png")))
        self.assertEqual(self.command("--render-only", "--char", "卡芙卡"), 1)
        self.browser.assert_not_called()

    def test_ww_sync_uses_current_catalog_and_existing_topic_tree_without_extra_requests(self):
        game = get_adapter(WW)
        row = _entry("345", "预告样本")
        row.raw["content"]["teaserDateRange"] = ["2000-01-01 00:00:00", "2099-01-01 00:00:00"]
        rec = dict(row.raw, name=row.name)
        home = {"catalogue/config/getTree": [json.load(_tree())]}
        with patch.object(ww, "fetch_api_on_goto", return_value=home), \
                patch.object(ww, "fetch_catalogue_records", side_effect=[[rec], [rec], []]), \
                patch.object(ww, "parse_character_bundle", return_value=(profile(row.name), "kb")) as parse, \
                patch.object(ww, "render_and_commit_character", return_value=(1800, 3000)), \
                patch("urllib.request.build_opener") as opener:
            with self.assertRaises(CardDeliveryHeld):
                game.sync_all(chars=["预告"], data_dir=self.paths.data_dir, force=True)
            self.assertFalse(game.allows_card_delivery(row.name, self.paths))
            parse.assert_not_called()
            home["catalogue/config/getTree"] = [json.load(_tree([row.name]))]
            result = game.sync_all(chars=[row.name], data_dir=self.paths.data_dir, force=True)
            self.assertEqual(result["updated"], 1)
            self.assertTrue(game.allows_card_delivery(row.name, self.paths))
            parse.assert_called_once()
            opener.assert_not_called()
