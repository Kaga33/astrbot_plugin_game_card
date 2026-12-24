"""离线换版、资料补齐与缓存保护的跨入口回归。全部使用隔离数据与模拟渲染器。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from unittest import mock

import cli
from api_server import dispatch_api_request
from core import AliasResolver, CatalogEntry, RuntimePaths, UpdateScheduler, discover_adapters, get_adapter
from core.dict_cache import should_preserve_existing_card
from core.quality import has_profile_mismatch
from core.scheduler import ReadyPushItem
from core.renderer import (
    _offline_render, get_template_hash, render_and_commit_character, rewrite_paths_for_render,
)
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _StopTrackingEvent, _load_main_module


class TestCardRefresh(unittest.TestCase):
    def setUp(self):
        cooldowns = mock.patch("api_server._LAST_ONLINE_SYNC_AT", {})
        cooldowns.start()
        self.addCleanup(cooldowns.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = RuntimePaths.from_data_dir(tmp.name)
        self.gp = self.root.for_game("zzz")
        self.gp.ensure_dirs()
        self.adapter = get_adapter("zzz")
        self.version = get_template_hash(self.adapter.get_template_path())
        self.name = "合成角色"
        self.png = self.gp.cards_dir / f"{self.name}.png"
        self.jp = self.gp.chars_dir / f"{self.name}.json"
        self.png.write_bytes(b"old")
        self.data = {
            "character": {"name": self.name, "element": "冰"},
            "meta": {"game_id": "zzz", "template_hash": "old", "fetched_at": "2026-01-01 00:00:00"},
        }
        self.save()

    def save(self):
        self.jp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")

    def test_incremental_skip_requires_matching_identity_revision_and_complete_files(self):
        for game in discover_adapters():
            with self.subTest(game=game.game_id), \
                    mock.patch.object(game, "needs_profile_update", return_value=False) as gaps, \
                    mock.patch.object(game, "evaluate_quality", return_value=[]) as issues:
                gp = self.root.for_game(game.game_id)
                gp.ensure_dirs()
                jp = gp.chars_dir / "测试角色.json"
                png = gp.cards_dir / "测试角色.png"
                md = gp.kb_docs_dir / "测试角色.md"
                png.write_bytes(b"image")
                md.write_bytes(b"kb")
                data = {"character": {"name": jp.stem, "element": "冰"}, "meta": {
                    "entry_id": "721", "catalog_update_at": "", "template_hash": "layout",
                    "schema_version": game.schema_version, "game_id": game.game_id,
                }}

                def skip(eid=721, rev=""):
                    jp.write_text(json.dumps(data), encoding="utf-8")
                    return game.can_skip_sync(jp, png, md, entry_id=eid, update_at=rev, template_hash="layout")

                self.assertTrue(skip())
                self.assertFalse(skip(None))
                self.assertFalse(skip("721", "new"))
                for old_id in ("prydwen:old", "cn:测试角色", "", "720"):
                    data["meta"]["entry_id"] = old_id
                    self.assertFalse(skip())
                data["meta"]["entry_id"] = "721"
                data["meta"]["schema_version"] -= 1
                self.assertFalse(skip())
                data["meta"]["schema_version"] = game.schema_version
                data["character"]["name"] = "其他角色"
                self.assertFalse(skip())
                data["character"]["name"] = jp.stem
                issues.return_value = ["missing_materials"]
                self.assertFalse(skip())
                issues.return_value = []
                gaps.return_value = True
                self.assertFalse(skip())
                gaps.return_value = False
                self.assertTrue(skip())
                for path in (png, md):
                    path.write_bytes(b"")
                    self.assertFalse(skip())
                    path.write_bytes(b"ok")

    def local_render(self, jp, target, **_kwargs):
        self.assertEqual((jp, target), (self.jp, self.png))
        with _offline_render(jp, target, "zzz", self.version) as (_, tmp):
            tmp.write_bytes(b"new")

    def plugin(self):
        module, saved = _load_main_module(self.root.data_dir, "main_refresh_test")
        self.addCleanup(_restore_modules, saved)
        return module.GameCardPlugin(_FakeContext(), config={
            "enabled_games": ["zzz", "nte"], "enable_auto_sync": False,
            "enable_on_demand_sync": False,
        })

    async def query(self, plugin, text):
        event = _StopTrackingEvent(umo="group:mock", message_str=text)
        if text.startswith("/card"):
            result = plugin.on_card_direct_query(event)
        elif text.startswith("/一图流"):
            result = plugin.cmd_yituliu_alias(event)
        else:
            result = plugin.on_game_card_query(event)
        return [item async for item in result]

    def test_template_hash_tracks_shared_and_game_files_only(self):
        base, current, other = (self.root.data_dir / p for p in ("base.html", "card_x.html", "card_y.html"))
        for file in (base, current, other):
            file.write_text("v1")
        first = get_template_hash(current)
        other.write_text("v2")
        self.assertEqual(get_template_hash(current), first)
        current.write_text("v2")
        second = get_template_hash(current)
        self.assertNotEqual(second, first)
        base.write_text("v3")
        self.assertNotEqual(get_template_hash(current), second)
        base.write_text("{% include 'shared.html' %}")
        shared = base.with_name("shared.html")
        shared.write_text("{% import 'icons.html' as icons %}")
        icons = base.with_name("icons.html")
        icons.write_bytes(b"v1\r\nnext\r\n")
        nested = get_template_hash(current)
        icons.write_bytes(b"v1\nnext\n")
        self.assertEqual(nested, get_template_hash(current))
        icons.write_text("v2")
        self.assertNotEqual(nested, get_template_hash(current))
        icons.write_text("{% broken-template %}")
        with mock.patch.object(type(self.adapter), "get_template_path", return_value=current), \
             mock.patch("core.games.base.render_single_json", side_effect=ValueError("模板不可用")):
            self.assertTrue(self.adapter.cached_card_state(self.gp, self.png).needs_render)
            _, hit = self.adapter.ensure_character_card(self.name, data_dir=self.root.data_dir, allow_online_sync=False)
        self.assertEqual(hit.read_bytes(), b"old")

    def test_api_auto_refresh_then_cli_hit_without_changing_data(self):
        with mock.patch("core.games.base.render_single_json", side_effect=self.local_render) as draw, \
             mock.patch.object(type(self.adapter), "sync_all") as online:
            status, _, payload, _ = dispatch_api_request(
                "/card?game=zzz&name=" + self.name, runtime_paths=self.root, allow_online_sync=True,
            )
            self.assertEqual((status, payload), (200, b"new"))
            self.assertEqual(cli.main(["--game", "zzz", "--offline", "--data-dir", str(self.root.data_dir), self.name]), 0)
            draw.assert_called_once()
            online.assert_not_called()
        self.data["meta"]["template_hash"] = self.version
        self.assertEqual(json.loads(self.jp.read_text(encoding="utf-8")), self.data)

    def test_exact_stem_cannot_follow_alias_or_escape(self):
        with mock.patch.object(AliasResolver, "resolve_name", side_effect=AssertionError("二次解析")), \
             mock.patch("core.games.base.render_single_json", side_effect=self.local_render):
            self.assertEqual(cli.main(["--game", "zzz", "--offline", "--data-dir", str(self.root.data_dir),
                                       f"--render-cached={self.name}"]), 0)
        self.assertEqual(self.png.read_bytes(), b"new")
        for bad in ("", "../x", "x/y", r"x\y", ".a.tmp", "NUL"):
            with self.assertRaises(ValueError):
                self.adapter.render_cached_stem(self.gp, bad)

    def test_all_chat_entries_deduplicate_offline_upgrade(self):
        plugin = self.plugin()
        plugin.enable_auto_sync = True
        calls = []

        async def run(game_id, stem, *, offline):
            calls.append((game_id, stem, offline))
            await asyncio.sleep(0)
            self.local_render(self.jp, self.png)
            return True, ""

        async def exercise():
            with mock.patch.object(plugin, "_run_card_subprocess", side_effect=run), \
                 mock.patch.object(plugin, "_lookup_catalog_entry_match") as lookup:
                replies = await asyncio.gather(*(self.query(plugin, text) for text in [
                    "绝区零合成角色一图流", "/card zzz 合成角色", "/card 合成角色", "/一图流 绝区零 合成角色",
                ]))
                self.assertEqual(replies, [[("image", str(self.png))]] * 4)
                lookup.assert_not_called()
        asyncio.run(exercise())
        self.assertEqual(calls, [("zzz", self.name, True)])
        self.assertFalse(plugin._profile_repairs)
        self.assertFalse(plugin._sync_lock.locked())

    def test_failed_style_refresh_keeps_old_card_with_backoff(self):
        plugin = self.plugin()
        plugin.enable_on_demand_sync = True

        async def exercise():
            with mock.patch.object(plugin, "_run_card_subprocess", return_value=(False, "no browser")) as run, \
                 mock.patch.object(plugin, "_lookup_catalog_entry_match") as lookup:
                for _ in range(2):
                    result = await self.query(plugin, "/card 合成角色")
                    self.assertEqual(result, [("image", str(self.png))])
                run.assert_awaited_once_with("zzz", self.name, offline=True)
                lookup.assert_not_called()
        asyncio.run(exercise())
        self.assertEqual(self.png.read_bytes(), b"old")
        self.assertEqual(json.loads(self.jp.read_text(encoding="utf-8")), self.data)
        with mock.patch("core.games.base.render_single_json", side_effect=OSError("no browser")):
            _, result = self.adapter.ensure_character_card(self.name, data_dir=self.root.data_dir)
            self.assertEqual(result.read_bytes(), b"old")

    def test_png_only_or_broken_json_never_starts_a_browser(self):
        plugin = self.plugin()
        with mock.patch.object(plugin, "_run_card_subprocess") as run:
            self.jp.unlink()
            self.assertEqual(asyncio.run(self.query(plugin, "/card 合成角色")), [("image", str(self.png))])
            self.jp.write_text("{", encoding="utf-8")
            self.assertEqual(asyncio.run(self.query(plugin, "/card 合成角色")), [("image", str(self.png))])
            run.assert_not_called()

    def test_exact_json_beats_partial_png_and_temporary_file(self):
        self.png.unlink()
        (self.gp.cards_dir / "合成角色·长名.png").write_bytes(b"wrong")
        (self.gp.cards_dir / ".合成角色.1.2.tmp.png").write_bytes(b"partial")
        self.assertEqual(AliasResolver.list_available_cards(self.gp.cards_dir), ["合成角色·长名"])
        plugin = self.plugin()
        plugin.sync_python_path = "configured"

        async def draw(*args, **kwargs):
            self.local_render(self.jp, self.png)
            return True, ""

        with mock.patch.object(plugin, "_run_card_subprocess", side_effect=draw) as run:
            self.assertEqual(asyncio.run(self.query(plugin, "/card 合成角色")), [("image", str(self.png))])
            run.assert_awaited_once_with("zzz", self.name, offline=True)
        self.png.unlink()
        with mock.patch("core.games.base.render_single_json", side_effect=self.local_render):
            _, result = self.adapter.ensure_character_card(self.name, data_dir=self.root.data_dir)
            self.assertEqual(result, self.png)

    def test_mismatched_profile_never_sent_or_redrawn(self):
        self.data["meta"]["profile_name"] = "其他角色"
        self.save()
        plugin = self.plugin()
        with mock.patch.object(plugin, "_run_card_subprocess") as run:
            reply = asyncio.run(self.query(plugin, "/card 合成角色"))
            self.assertEqual(reply[0][0], "plain")
            self.assertIn("不符", reply[0][1])
            run.assert_not_called()
        with self.assertRaises(ValueError):
            self.adapter.ensure_character_card(self.name, data_dir=self.root.data_dir)
        with self.assertRaises(ValueError):
            with _offline_render(self.jp, self.png, "zzz", self.version):
                self.fail("不应进入渲染")
        self.assertTrue(should_preserve_existing_card(None, self.data, game_id="zzz"))
        self.assertTrue(has_profile_mismatch("nte", {
            "character": {"name": "残虹", "resonance_note": "进入「超异科王牌」状态"},
        }))
        self.assertFalse(has_profile_mismatch("nte", {
            "character": {"name": "残虹"}, "teams": {"items": [{"name": "残虹 · 哈尼娅"}]},
        }))
        plugin.enable_on_demand_sync = True
        with mock.patch.object(plugin, "_lookup_catalog_entry_match", return_value=(self.name + "二号", [])), \
             mock.patch.object(plugin, "_sync_single_char_subprocess") as sync:
            self.assertIn("不符", asyncio.run(self.query(plugin, "/card 合成角色"))[0][1])
            sync.assert_not_called()

    def test_ready_push_uses_same_refresh_path_and_suppresses_wrong_identity(self):
        plugin = self.plugin()
        plugin.enable_push = True
        item = ReadyPushItem("zzz", "绝区零", "001", self.name, self.png, self.jp, True)

        async def redraw(*args, **kwargs):
            self.assertTrue(kwargs["offline"])
            self.local_render(self.jp, self.png)
            return True, ""

        plugin.sub_store.subscribe("group:mock", ["zzz"])
        plugin.push_state.record_sync_outcome("zzz", CatalogEntry("001", self.name), ready=True)
        with mock.patch.object(plugin, "_run_card_subprocess", side_effect=redraw) as proc, \
             mock.patch("asyncio.sleep", new_callable=mock.AsyncMock):
            self.assertEqual(asyncio.run(plugin._push_ready_items([item])), 1)
            self.assertEqual(self.png.read_bytes(), b"new")
            self.assertEqual(plugin.push_state.get_game_summary("zzz")["counts"]["pushed"], 1)
            self.data["meta"]["profile_name"] = "错配"
            self.save()
            plugin.push_state.record_sync_outcome("zzz", CatalogEntry("002", self.name), ready=True)
            item = ReadyPushItem("zzz", "绝区零", "002", self.name, self.png, self.jp, True)
            self.assertEqual(asyncio.run(plugin._push_ready_items([item])), 0)
            self.assertEqual(len(plugin.push_state.get_pending_ready_items("zzz")), 1)
            proc.assert_called_once()

    def test_same_revision_missing_item_or_partial_group_preserves_old_card(self):
        mats = [{"name": name, "icon_local": "local.png", "count": 2} for name in ("甲", "乙")]
        old = {**self.data, "materials": {"skill_upgrade": mats}, "meta": {"catalog_update_at": "v1"}}
        new = {**old, "materials": {"skill_upgrade": mats[:1]}}
        self.assertTrue(should_preserve_existing_card(old, new, game_id="zzz"))
        new["meta"] = {"catalog_update_at": "v2", "hoyowiki_materials_partial": ["skill_upgrade"]}
        self.assertTrue(should_preserve_existing_card(old, new, game_id="zzz"))
        self.assertFalse(should_preserve_existing_card({"character": "坏记录"}, self.data, game_id="zzz"))

    def test_profile_repair_waits_for_silent_quota(self):
        plugin = self.plugin()
        entries = [CatalogEntry(entry_id=str(i), name=name, update_at="1")
                   for i, name in enumerate(["变更角色", self.name])]
        sched = UpdateScheduler(runtime_paths=self.root, push_state=plugin.push_state,
                                adapters=[self.adapter], profile_repairs={"zzz": self.name})
        with mock.patch.object(self.adapter, "probe_catalog", return_value=entries):
            self.assertEqual(sched.probe_game(self.adapter).baseline_seeded_count, 2)
            entries[0] = CatalogEntry(entry_id="0", name="变更角色", update_at="2")
            plan = sched.probe_game(self.adapter, max_silent_updates_per_cycle=1)
            self.assertEqual([e.name for e in plan.silent_targets], ["变更角色"])
            self.assertIn("zzz", sched.deferred_profile_repairs)

    def test_explicit_query_blocks_conflicting_ids_noise_and_nearby_png(self):
        plugin = self.plugin()
        plugin.enable_on_demand_sync = True
        a = plugin._get_adapter("zzz")
        entries = [CatalogEntry("1", "双生", raw={"en_name": "Alpha"}), CatalogEntry("2", "双生")]
        with mock.patch.object(a, "probe_catalog", return_value=entries) as probe, \
             mock.patch.object(plugin, "_sync_single_char_subprocess", return_value=(True, "")) as sync:
            asyncio.run(self.query(plugin, "/card zzz 为什么"))
            probe.assert_not_called()
            asyncio.run(self.query(plugin, "/card zzz 双生"))
            sync.assert_not_called()
            entries.pop()
            (self.gp.cards_dir / "双生姐.png").write_bytes(b"near")
            result = asyncio.run(self.query(plugin, "/card zzz Alpha"))
            sync.assert_called_once_with("zzz", "双生")
            self.assertFalse(any(kind == "image" for kind, _ in result))

    def test_long_english_alias_only_probes_its_own_game(self):
        plugin = self.plugin()
        plugin.enable_on_demand_sync = True
        slug = "anby-demara-soldier-0"
        target = "零号·安比"
        with mock.patch.object(plugin._get_adapter("zzz"), "probe_catalog",
                               return_value=[CatalogEntry("1", target)]) as probe, \
             mock.patch.object(plugin._get_adapter("nte"), "probe_catalog") as other, \
             mock.patch.object(plugin, "_sync_single_char_subprocess", return_value=(False, "")) as sync:
            for text in ("/card " + slug + "-x", "/card zzz " + slug + "/",
                         "绝区零 " + slug + "-x 一图流", "/card nte " + slug):
                asyncio.run(self.query(plugin, text))
            probe.assert_not_called()
            sync.assert_not_called()
            for text in ("/card " + slug, "/card zzz " + slug.upper(), "绝区零 " + slug + " 一图流"):
                asyncio.run(self.query(plugin, text))
                sync.assert_awaited_once_with("zzz", target)
                sync.reset_mock()
            probe.assert_called_once()
            other.assert_not_called()

    def test_long_english_alias_cli_creation_and_api_repair(self):
        slug = "anby-demara-soldier-0"
        self.name = "零号·安比"
        self.data["character"]["name"] = self.name
        self.jp = self.gp.chars_dir / f"{self.name}.json"
        self.png = self.gp.cards_dir / f"{self.name}.png"

        def finish(**kw):
            self.assertEqual(kw["chars"], [self.name])
            if not self.png.exists():
                self.set_legacy_profile()
                self.png.write_bytes(b"old")
            else:
                self.finish_profile()
            return {"total": 1, "updated": 1}

        with mock.patch.object(self.adapter, "probe_catalog", return_value=[CatalogEntry("1", "安比")]) as probe, \
             mock.patch.object(self.adapter, "sync_all", side_effect=finish) as sync:
            with self.assertRaises(FileNotFoundError):
                self.adapter.ensure_character_card(slug, data_dir=self.root.data_dir)
            sync.assert_not_called()
            probe.return_value = [CatalogEntry("1", "安比"), CatalogEntry("2", self.name)]
            self.assertEqual(cli.main(["--data-dir", str(self.root.data_dir), "--game", "zzz", slug]), 0)
            self.assertEqual(self.png.read_bytes(), b"old")
            reply = dispatch_api_request("/card?game=zzz&name=" + slug, allow_online_sync=True,
                                         runtime_paths=self.root)
            self.assertEqual((reply[0], reply[2]), (200, b"complete"))
            self.assertEqual(sync.call_count, 2)

    def test_pending_ready_is_revalidated_after_reload(self):
        sched = UpdateScheduler(runtime_paths=self.root, adapters=[self.adapter])
        entry = CatalogEntry(entry_id="17", name=self.name)
        store = sched.push_state
        store.record_sync_outcome("zzz", entry, ready=True)
        self.assertFalse(sched._collect_pending_ready(self.adapter))
        self.assertFalse(store.get_pending_ready_items("zzz"))
        store.record_sync_outcome("zzz", entry, ready=True)
        self.assertFalse(sched._collect_pending_ready(self.adapter, require_ready=False))
        self.assertFalse(store.get_pending_ready_items("zzz"))
        self.data["meta"]["zzz_guide_version"] = 1
        self.data.update(
            skills={"priority": [{"name": "核心技", "rank": 1}], "priority_text": "核心技"},
            w_engines={"items": [{"name": "音擎"}]},
            drive_discs={"four_pc": [{"name": "驱动盘"}]},
            teams={"items": [{"members": [{"name": name} for name in (self.name, "队友甲", "队友乙")]}]},
        )
        self.save()
        store.record_sync_outcome("zzz", entry, ready=True)
        self.assertFalse(sched._collect_pending_ready(self.adapter, entries=[CatalogEntry("17", "其他人")]))
        self.assertFalse(sched._collect_pending_ready(self.adapter, entries=[]))
        self.assertEqual(len(sched._collect_pending_ready(self.adapter, require_ready=False, entries=[entry])), 1)
        self.data["meta"]["profile_name"] = "错人"
        self.save()
        self.assertFalse(sched._collect_pending_ready(self.adapter, require_ready=False))
        self.assertFalse(store.get_pending_ready_items("zzz"))

    def test_render_failure_and_concurrent_sync_do_not_advance_hash(self):
        original = self.jp.read_bytes()
        with self.assertRaises(FileNotFoundError):
            with _offline_render(self.jp, self.png, "zzz", self.version) as (_, tmp):
                tmp.write_bytes(b"partial")
                rewrite_paths_for_render({"icon_local": "absent.png"}, self.gp.data_dir, require_assets=True)
        self.assertEqual((self.png.read_bytes(), self.jp.read_bytes()), (b"old", original))
        with self.assertRaisesRegex(RuntimeError, "数据已更新"):
            with _offline_render(self.jp, self.png, "zzz", self.version) as (_, tmp):
                tmp.write_bytes(b"obsolete")
                self.data["meta"]["fetched_at"] = "2026-01-02 00:00:00"
                self.save()
                self.png.write_bytes(b"synced")
        self.assertEqual(self.png.read_bytes(), b"synced")
        self.assertEqual(json.loads(self.jp.read_text(encoding="utf-8")), self.data)
        self.assertFalse(list(self.gp.cards_dir.glob("*.tmp.png")))

    def test_online_commit_rechecks_completeness_under_lock(self):
        def concurrent(_page, _env, _data, tmp, **_kw):
            self.data["teams"] = {"items": [{"name": "完整配队"}]}
            self.save()
            tmp.write_bytes(b"obsolete")
            return 900, 1000

        with mock.patch("core.renderer.render_card_png", side_effect=concurrent) as render, \
                self.assertRaisesRegex(ValueError, "资料更完整"):
            render_and_commit_character(None, None, self.data.copy(), "test", self.jp,
                                        self.gp.kb_docs_dir / f"{self.name}.md", self.png, game_id="zzz")
        render.assert_called_once()
        self.assertEqual(self.png.read_bytes(), b"old")
        self.assertFalse(should_preserve_existing_card(
            {"character": {"name": "错人", "portrait_local": "other.png"}}, self.data, game_id="zzz",
        ))

    def test_profile_repair_is_opt_in_silent_and_catalog_gated(self):
        self.data["character"]["mindscapes"] = [{"title": "意象影画 1"}]
        self.data["meta"]["template_hash"] = self.version
        self.save()
        plugin = self.plugin()
        asyncio.run(self.query(plugin, "/card 合成角色"))
        self.assertFalse(plugin._profile_repairs)
        plugin.enable_auto_sync = True
        asyncio.run(self.query(plugin, "/card 合成角色"))
        self.assertIn(self.name, plugin._profile_repairs["zzz"])
        entry = CatalogEntry(entry_id="old", name=self.name, update_at="u1")
        adapter = plugin._get_adapter("zzz")
        with mock.patch.object(adapter, "probe_catalog", return_value=[entry]), \
             mock.patch.object(plugin, "_subprocess_sync_executor", return_value={"returncode": 0}) as sync:
            plugin.enabled_games = ["zzz"]
            first = asyncio.run(plugin.run_patrol_once())
            self.assertFalse(first["ready"])
            sync.assert_not_called()
            second = asyncio.run(plugin.run_patrol_once())
            self.assertEqual((second["ready"], second["pushed"]), (0, 0))
            self.assertEqual(sync.call_args.args[1], [self.name])
            asyncio.run(plugin.run_patrol_once())
            sync.assert_called_once()

    def set_legacy_profile(self, *, current_style=True):
        self.data["meta"].update(template_hash=self.version if current_style else "old", schema_version=2)
        self.data["character"]["mindscapes"] = [
            {"title": f"意象影画 {n}", "node_num": n} for n in range(1, 7)
        ]
        self.save()

    def finish_profile(self):
        self.data["meta"].update(template_hash=self.version, schema_version=self.adapter.schema_version)
        for node in self.data["character"]["mindscapes"]:
            node["title"] = f"乐章{node['node_num']}"
        self.save()
        self.png.write_bytes(b"complete")

    def test_query_repairs_legacy_profile_before_sending_even_after_an_offline_redraw(self):
        plugin = self.plugin()
        plugin.enable_on_demand_sync = True
        entry = CatalogEntry(entry_id="old", name=self.name, update_at="u1")

        async def run(game_id, name, *, offline):
            self.assertTrue(plugin._sync_lock.locked())
            self.assertEqual((game_id, name, offline), ("zzz", self.name, False))
            await asyncio.sleep(0)
            self.finish_profile()
            return True, ""

        async def exercise():
            adapter = plugin._get_adapter("zzz")
            with mock.patch.object(adapter, "probe_catalog", return_value=[entry]) as probe, \
                 mock.patch.object(plugin, "_run_card_subprocess", side_effect=run) as sync:
                replies = await asyncio.gather(*(self.query(plugin, text) for text in (
                    "绝区零合成角色一图流", "/card zzz 合成角色", "/card 合成角色", "/一图流 绝区零 合成角色",
                )))
                self.assertEqual(replies, [[("image", str(self.png))]] * 4)
                self.assertEqual(self.png.read_bytes(), b"complete")
                self.assertFalse(plugin._profile_tasks or plugin._profile_repairs or plugin._in_flight_chars)
                self.assertFalse(plugin._sync_lock.locked())
                self.assertEqual(await self.query(plugin, "/card 合成角色"), replies[0])
                sync.assert_awaited_once()
                probe.assert_called_once()

        for current_style in (False, True):
            with self.subTest(current=current_style):
                plugin._catalog_name_cache.clear()
                self.png.write_bytes(b"old")
                self.set_legacy_profile(current_style=current_style)
                asyncio.run(exercise())

    def test_failed_or_noop_repair_preserves_old_card_and_backs_off(self):
        self.set_legacy_profile(current_style=False)
        for result in ((False, "超时"), (True, "")):
            plugin = self.plugin()
            plugin.enable_on_demand_sync = True
            with mock.patch.object(plugin, "_lookup_catalog_entry_match", return_value=(self.name, [])) as lookup, \
                 mock.patch.object(plugin, "_run_card_subprocess", return_value=result) as sync:
                for _ in range(2):
                    self.assertEqual(asyncio.run(self.query(plugin, "/card 合成角色")), [("image", str(self.png))])
                lookup.assert_awaited_once_with("zzz", self.name, allow_prefix=False, allow_substring=False)
                sync.assert_awaited_once_with("zzz", self.name, offline=False)
            self.assertEqual(self.png.read_bytes(), b"old")
            self.assertEqual(json.loads(self.jp.read_text(encoding="utf-8")), self.data)

    def test_query_repair_requires_enabled_game_unambiguous_name_and_non_noise(self):
        self.set_legacy_profile()
        for matched in [(None, []), (None, [self.name, "另一位"]), ("合成角色·另一形态", [])]:
            plugin = self.plugin()
            plugin.enable_on_demand_sync = True
            with mock.patch.object(plugin, "_lookup_catalog_entry_match", return_value=matched) as lookup, \
                 mock.patch.object(plugin, "_run_card_subprocess") as sync:
                event = _StopTrackingEvent(umo="group:mock", message_str="")

                async def noise():
                    return [x async for x in plugin._reply_card_with_on_demand(
                        event, "zzz", "有没有合成角色", not_found_text="", hit=(self.name, str(self.png)),
                    )]

                self.assertEqual(asyncio.run(noise()), [("image", str(self.png))])
                plugin.enabled_games = ["nte"]
                asyncio.run(self.query(plugin, "/card zzz 合成角色"))
                lookup.assert_not_called()
                plugin.enabled_games = ["zzz"]
                self.assertEqual(asyncio.run(self.query(plugin, "/card zzz 合成角色")), [("image", str(self.png))])
                lookup.assert_awaited_once()
                sync.assert_not_called()

    def test_repair_termination_cancels_the_shared_sync_and_releases_lock(self):
        self.set_legacy_profile()
        plugin = self.plugin()
        plugin.enable_on_demand_sync = True

        async def exercise():
            started = asyncio.Event()

            async def block(*args, **kwargs):
                started.set()
                await asyncio.Future()

            with mock.patch.object(plugin, "_lookup_catalog_entry_match", return_value=(self.name, [])), \
                 mock.patch.object(plugin, "_run_card_subprocess", side_effect=block):
                request = asyncio.create_task(self.query(plugin, "/card 合成角色"))
                await asyncio.wait_for(started.wait(), timeout=1)
                await plugin.terminate()
                with self.assertRaises(asyncio.CancelledError):
                    await request
            self.assertFalse(plugin._profile_tasks or plugin._in_flight_chars)
            self.assertFalse(plugin._sync_lock.locked())
            self.assertEqual(self.png.read_bytes(), b"old")

        asyncio.run(exercise())

    def test_cli_and_api_only_repair_the_exact_local_character_when_online(self):
        entry = CatalogEntry(entry_id="old", name=self.name, update_at="u1")
        query = "/card?game=zzz&name=" + self.name

        def finish(**kw):
            self.assertEqual(kw["chars"], [self.name])
            self.assertEqual(kw["data_dir"], self.root.data_dir)
            self.finish_profile()
            return {"total": 1, "updated": 1, "failed": 0}

        for mode in ("api", "cli"):
            self.set_legacy_profile()
            self.png.write_bytes(b"old")
            with mock.patch.object(self.adapter, "probe_catalog", return_value=[entry]) as probe, \
                 mock.patch.object(self.adapter, "sync_all", side_effect=finish) as sync:
                self.assertEqual(dispatch_api_request(query, runtime_paths=self.root)[2], b"old")
                self.assertEqual(cli.main(["--data-dir", str(self.root.data_dir), "--game", "zzz",
                                           "--offline", self.name]), 0)
                probe.assert_not_called()
                if mode == "api":
                    reply = dispatch_api_request(query, allow_online_sync=True, runtime_paths=self.root,
                                                 sync_cooldown_seconds=30)
                    self.assertEqual((reply[0], reply[2]), (200, b"complete"))
                else:
                    self.assertEqual(cli.main(["--data-dir", str(self.root.data_dir), "--game", "zzz", self.name]), 0)
                self.assertEqual(self.adapter.ensure_character_card(self.name, data_dir=self.root.data_dir)[1], self.png)
                probe.assert_called_once()
                sync.assert_called_once()
                self.assertEqual(self.png.read_bytes(), b"complete")

    def test_api_unavailable_profile_origin_uses_local_png_and_keeps_old_hash(self):
        self.set_legacy_profile(current_style=False)
        with mock.patch.object(self.adapter, "probe_catalog", side_effect=OSError("offline")) as probe, \
             mock.patch.object(self.adapter, "sync_all") as sync, \
             mock.patch("core.games.base.render_single_json") as draw:
            for _ in range(2):
                result = dispatch_api_request("/card?game=zzz&name=" + self.name, runtime_paths=self.root,
                                              allow_online_sync=True, sync_cooldown_seconds=10)
                self.assertEqual((result[0], result[2]), (200, b"old"))
            probe.assert_called_once()
            sync.assert_not_called()
            draw.assert_not_called()
        self.assertEqual(json.loads(self.jp.read_text(encoding="utf-8")), self.data)

    def test_api_explicit_sync_and_cached_profile_repair_share_cooldown(self):
        query = "/card?game=zzz&name=" + self.name
        opts = dict(runtime_paths=self.root, allow_online_sync=True, sync_cooldown_seconds=60)
        self.set_legacy_profile(current_style=False)
        with mock.patch.object(self.adapter, "probe_catalog", return_value=[CatalogEntry("1", self.name)]) as probe, \
             mock.patch.object(self.adapter, "sync_all", return_value={"failed": 1}) as sync, \
             mock.patch("core.games.base.render_single_json") as draw:
            self.assertEqual(dispatch_api_request(query + "&sync=1", **opts)[0], 500)
            self.assertEqual(dispatch_api_request(query, **opts)[2], b"old")
            sync.assert_called_once()
            sync.reset_mock()
            probe.assert_called_once()
            draw.assert_not_called()
            with mock.patch("api_server._LAST_ONLINE_SYNC_AT", {}):
                self.assertEqual(dispatch_api_request(query, **opts)[2], b"old")
                probe.assert_called_once()
                self.assertEqual(dispatch_api_request(query + "&sync=1", **opts)[0], 429)
                sync.assert_called_once()

    def test_online_partial_check_expires_and_is_never_renewed_by_rendering(self):
        self.set_legacy_profile(current_style=False)
        checked = int(time.time()) - 60
        self.data["meta"]["profile_checked_at"] = checked
        self.save()
        state = self.adapter.cached_card_state(self.gp, self.png)
        self.assertTrue(state.needs_profile and state.needs_render)
        self.assertFalse(state.repair_on_query)
        self.local_render(self.jp, self.png)
        self.assertEqual(json.loads(self.jp.read_text(encoding="utf-8"))["meta"]["profile_checked_at"], checked)
        with mock.patch("core.games.base.time.time", return_value=checked + 14401):
            self.assertTrue(self.adapter.cached_card_state(self.gp, self.png).repair_on_query)

    def test_all_games_check_actual_legacy_data_even_with_current_template(self):
        for game, section in [
            ("wuthering_waves", {"materials": {"ascension_90": [{}]}}),
            ("zzz", {"character": {"name": self.name, "mindscapes": [{"title": "意象影画 1"}]}}),
            ("endfield", {"skills": {"priority": [{"name": "战技", "slot": "战技"}]}}),
            ("nte", {"character": {"name": self.name, "awakenings": [{"node_num": 1}]}}),
        ]:
            with self.subTest(game=game):
                adapter = get_adapter(game)
                gp = self.root.for_game(game)
                gp.ensure_dirs()
                data = {"character": {"name": self.name}, **section, "meta": {
                    "game_id": game, "template_hash": get_template_hash(adapter.get_template_path()),
                }}
                (gp.chars_dir / self.jp.name).write_text(json.dumps(data), encoding="utf-8")
                state = adapter.cached_card_state(gp, gp.cards_dir / self.png.name)
                self.assertFalse(state.needs_render)
                self.assertTrue(state.repair_on_query)

    def test_failed_patrol_does_not_claim_a_concurrent_style_change(self):
        entries = [CatalogEntry(entry_id="a", name=self.name, update_at="u1")]
        self.data["meta"]["catalog_update_at"] = "u1"
        self.save()

        def failed(*_args, **_kwargs):
            self.local_render(self.jp, self.png)
            return {"returncode": 1}

        sched = UpdateScheduler(runtime_paths=self.root, adapters=[self.adapter], sync_executor=failed)
        with mock.patch.object(self.adapter, "probe_catalog", side_effect=lambda **kw: entries):
            sched.run_cycle()
            entries[0] = CatalogEntry(entry_id="a", name=self.name, update_at="u2")
            report = sched.run_cycle().game_reports[0]
            self.assertEqual(report.failed_names, [self.name])
            self.assertEqual(sched.probe_game(self.adapter).silent_targets, entries)
