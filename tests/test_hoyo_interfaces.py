"""离线检验新游戏的补档、复用、查询入口和推送复核。"""
from __future__ import annotations

import asyncio
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import cli
from api_server import dispatch_api_request
from core import CatalogEntry, RuntimePaths, UpdateScheduler, get_adapter, get_template_hash
from core.games import hoyo_card as cards
from core.games.hoyo_quality import SECTIONS
from core.renderer import _offline_render
from tests.test_hoyo_cards import _test_card
from tests.test_phase4_scheduler import _FakeContext, _restore_modules
from tests.test_phase7_reliability import _StopTrackingEvent, _load_main_module


CASES = (("genshin", "原神", "雷电将军", "雷神"), ("hsr", "星铁", "黄泉", "Acheron"))


class HoyoInterfaces(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.paths.ensure_dirs()

    def save(self, data, image=b"existing"):
        gp = self.paths.for_game(data["meta"]["game_id"])
        gp.ensure_dirs()
        stem = data["character"]["name"]
        doc, png, md = gp.chars_dir / (stem + ".json"), gp.cards_dir / (stem + ".png"), gp.kb_docs_dir / (stem + ".md")
        doc.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        png.write_bytes(image)
        md.write_text("旧知识库", "utf-8")
        return doc, png, md

    def test_complete_profiles_only_redraw_hit_and_cli_uses_api_version(self):
        for gid, token, name, alias in CASES:
            ad, data = get_adapter(gid), _test_card(gid)
            version = data["meta"]["template_hash"]
            data["meta"]["template_hash"] = "old"
            doc, png, md = self.save(data)
            other = png.with_name("旁人.png")
            other.write_bytes(b"untouched")

            def draw(jp, target, **kw):
                self.assertEqual((jp, target, kw["game_id"], kw["template_name"]), (doc, png, gid, ad.template_name))
                with _offline_render(jp, target, gid, version) as (_, temp):
                    temp.write_bytes(b"redrawn")

            with patch.object(ad, "probe_catalog") as probe, patch.object(ad, "sync_all") as sync, \
                    patch("core.games.base.render_single_json", side_effect=draw) as render:
                status, ctype, raw, _ = dispatch_api_request("/card?" + urlencode({"game": token, "name": alias}),
                                                           runtime_paths=self.paths, allow_online_sync=True)
                self.assertEqual((status, ctype, raw), (200, "image/png", b"redrawn"))
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(["--data-dir", str(self.paths.data_dir), "--game", gid, name]), 0)
                render.assert_called_once()
                probe.assert_not_called()
                sync.assert_not_called()
            data["meta"]["template_hash"] = version
            self.assertEqual(json.loads(doc.read_text("utf8")), data)
            self.assertEqual(md.read_text("utf8"), "旧知识库")
            self.assertEqual(other.read_bytes(), b"untouched")
            self.assertTrue(ad.can_skip_sync(doc, png, md, entry_id=data["meta"]["entry_id"],
                                             update_at="rev1", template_hash=version))

    def test_missing_profiles_are_repaired_even_with_current_template_and_exact_alias(self):
        for gid, _, name, alias in CASES:
            ad = get_adapter(gid)
            complete = _test_card(gid)
            version = complete["meta"]["template_hash"]
            for old_hash in ("old", version):
                with self.subTest(gid=gid, old_hash=old_hash):
                    data = deepcopy(complete)
                    data["meta"]["template_hash"] = old_hash
                    data["character"].pop(SECTIONS[gid][0])
                    doc, png, md = self.save(data)
                    self.assertFalse(ad.can_skip_sync(doc, png, md, entry_id=data["meta"]["entry_id"],
                                                      update_at="rev1", template_hash=old_hash))

                    def update(**kwargs):
                        self.assertEqual(kwargs["chars"], [name])
                        self.save(complete, b"fixed")
                        return {"total": 1, "updated": 1}

                    rows = [CatalogEntry("999", "旁人", is_preview=False),
                            CatalogEntry(data["meta"]["entry_id"], name, "rev1", is_preview=False)]
                    with patch.object(ad, "probe_catalog", return_value=rows) as probe, \
                            patch.object(ad, "sync_all", side_effect=update) as sync, \
                            patch("core.games.base.render_single_json") as local:
                        for _ in range(2):
                            _, path = ad.ensure_character_card(alias, data_dir=self.paths.data_dir)
                            self.assertEqual(path.read_bytes(), b"fixed")
                        probe.assert_called_once()
                        sync.assert_called_once()
                        local.assert_not_called()

    def test_sync_exit_without_new_data_does_not_prove_a_repair_or_advance_fingerprint(self):
        for gid, _, name, alias in CASES:
            ad, doc = get_adapter(gid), _test_card(gid)
            doc["meta"]["template_hash"] = "old"
            doc["materials"].pop("steps")
            jp, png, _ = self.save(doc)
            entry = CatalogEntry(doc["meta"]["entry_id"], name, "rev1", is_preview=False)
            with patch.object(ad, "probe_catalog", return_value=[entry]), \
                    patch.object(ad, "sync_all", return_value={"total": 1, "updated": 1}), \
                    patch("core.games.base.render_single_json") as render:
                self.assertEqual(ad.ensure_character_card(alias, data_dir=self.paths.data_dir), (name, png))
                render.assert_not_called()
            self.assertEqual(png.read_bytes(), b"existing")
            self.assertEqual(json.loads(jp.read_text("utf8"))["meta"]["template_hash"], "old")
            doc["character"]["avatar_id"] = "999"
            self.save(doc)
            with patch.object(ad, "probe_catalog") as probe, self.assertRaisesRegex(ValueError, "不符"):
                ad.ensure_character_card(name, data_dir=self.paths.data_dir)
            probe.assert_not_called()

    def test_ambiguous_heroes_and_partial_cache_never_select_another_form(self):
        for game, query, names in (
            ("genshin", "风主", ["旅行者·风（女）", "旅行者·风（男）"]),
            ("hsr", "同谐主", ["开拓者·同谐（女）", "开拓者·同谐（男）"]),
        ):
            resolver = get_adapter(game).get_resolver()
            self.assertCountEqual(resolver.match_candidates(query, names).ambiguous, names)
            self.assertIsNone(resolver.match_candidates(query, names[:1]).canonical)
            self.assertEqual(resolver.match_candidates(names[1], names).canonical, names[1])
        resolver = get_adapter("hsr").get_resolver()
        for query, other in (("三月七", "仙舟三月七"), ("丹恒", "丹恒·饮月"), ("流萤", "流萤·末光")):
            self.assertFalse(resolver.match_candidates(query, [other], allow_substring=True).canonical)
            self.assertEqual(resolver.match_candidates(query, [other, query]).canonical, query)

    def test_api_and_cli_cost_ranges_do_not_start_a_browser(self):
        for gid, token, name, alias in CASES:
            self.save(_test_card(gid))
            target = "元素爆发 6-9" if gid == "genshin" else "普攻 1-6"
            with patch.object(get_adapter(gid), "probe_catalog") as probe, patch("subprocess.Popen") as browser:
                code, _, raw, _ = dispatch_api_request("/materials?" + urlencode({
                    "game": token, "name": alias, "target": target,
                }), runtime_paths=self.paths, allow_online_sync=True)
                self.assertEqual(code, 200, raw)
                result = json.loads(raw)
                self.assertEqual(result["items"][0]["need"], 3 if gid == "genshin" else 5)
                output = io.StringIO()
                with redirect_stdout(output):
                    code = cli.main(["--data-dir", str(self.paths.data_dir), "--game", gid, "--json",
                                     "--materials", name, *target.split()])
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(output.getvalue()), result)
                browser.assert_not_called()
                probe.assert_not_called()

    def test_pending_push_revalidated_after_restart_in_relaxed_mode(self):
        for gid, _, name, _ in CASES:
            ad, doc = get_adapter(gid), _test_card(gid)
            self.save(doc)
            entry = CatalogEntry(doc["meta"]["entry_id"], name, "rev1", is_preview=False)
            seed = CatalogEntry("1", "旧角色", "rev1", is_preview=False)
            scheduler = UpdateScheduler(runtime_paths=self.paths, adapters=[ad])
            scheduler.push_state.seed_baseline(gid, [seed])
            scheduler.push_state.diff_catalog(gid, [seed, entry])
            scheduler.push_state.record_sync_outcome(gid, entry, ready=True)
            scheduler = UpdateScheduler(runtime_paths=self.paths, adapters=[ad])
            self.assertFalse(scheduler._collect_pending_ready(ad, require_ready=False,
                                                              entries=[replace(entry, is_preview=True)]))
            item, = scheduler._collect_pending_ready(ad, require_ready=False, entries=[entry])
            self.assertIn("长柄武器" if gid == "genshin" else "虚无", item.summary_text)
            doc["teams"]["items"] = []
            self.save(doc)
            self.assertFalse(scheduler._collect_pending_ready(ad, require_ready=False, entries=[entry]))
            self.assertFalse(scheduler.push_state.get_pending_ready_items(gid))

    def test_exact_sync_commit_skip_and_regression_keep_all_three_files(self):
        for gid, _, name, alias in CASES:
            ad, data = get_adapter(gid), _test_card(gid)
            gp = self.paths.for_game(gid)
            entry = CatalogEntry(data["meta"]["entry_id"], name, "rev1", is_preview=False)
            fake = MagicMock()
            fake.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value.new_page.return_value = object()

            def render(_page, _env, _data, png, **opts):
                self.assertIs(opts["adapter"], ad)
                png.write_bytes(b"rendered")
                return 1800, 3000

            args = dict(data_dir=self.paths.data_dir, chars=[name], exact_char=True)
            with patch.object(ad, "probe_catalog", return_value=[entry]), \
                    patch("core.games.hoyo.assemble", return_value=data) as assemble, \
                    patch.dict(sys.modules, {"playwright": MagicMock(), "playwright.sync_api": fake}), \
                    patch("core.renderer.render_card_png", side_effect=render) as draw:
                with self.assertRaises(ValueError):
                    ad.sync_all(**{**args, "chars": [alias]})
                draw.assert_not_called()
                self.assertEqual(ad.sync_all(**args), {"total": 1, "updated": 1, "failed": 0, "skipped": 0})
                paths = [gp.chars_dir / f"{name}.json", gp.cards_dir / f"{name}.png", gp.kb_docs_dir / f"{name}.md"]
                before = [p.read_bytes() for p in paths]
                self.assertIn(name, before[2].decode("utf-8"))
                self.assertEqual(ad.sync_all(**args)["skipped"], 1)
                self.assertEqual(ad.sync_all(**args, fix_missing=True)["updated"], 0)
                assemble.assert_called_once()
                broken = deepcopy(data)
                broken["materials"] = {}
                cards.refresh_status(gid, broken)
                assemble.return_value = broken
                self.assertEqual(ad.sync_all(**args, force=True)["failed"], 1)
                self.assertEqual([p.read_bytes() for p in paths], before)
                draw.assert_called_once()

    def test_stale_template_references_common_hoyo_file_but_preserves_other_games(self):
        folder = self.paths.data_dir / "templates"
        folder.mkdir()
        for key in ("card_genshin.html", "card_hsr.html", "card_hoyo.html", "base.html", "card_ww.html"):
            (folder / key).write_bytes((get_adapter("hsr").get_template_path().parent / key).read_bytes())
        files = [folder / f"card_{g}.html" for g in ("genshin", "hsr", "ww")]
        previous = list(map(get_template_hash, files))
        with (folder / "card_hoyo.html").open("a", encoding="utf8") as f:
            f.write("<!-- local test -->")
        self.assertEqual([get_template_hash(f) != old for f, old in zip(files, previous)], [True, True, False])

    def test_natural_commands_observe_noise_disabled_and_directory_gates(self):
        mod, saved = _load_main_module(self.paths.data_dir, "main_hoyo_interfaces")
        self.addCleanup(_restore_modules, saved)
        self.addCleanup(sys.modules.pop, "main_hoyo_interfaces", None)
        plugin = mod.GameCardPlugin(_FakeContext(), config={"enable_auto_sync": False,
                                                           "enabled_games": ["genshin", "hsr"]})

        async def request(text):
            ev = _StopTrackingEvent(umo="group:mock", message_str=text)
            handler = plugin.on_card_direct_query if text.startswith("/card") else plugin.on_game_card_query
            return [reply async for reply in handler(ev)]

        self.assertFalse(mod._build_multi_query_pattern([]).search("原神雷神一图流"))
        for gid, token, name, alias in CASES:
            adapter = plugin._get_adapter(gid)
            with patch.object(adapter, "probe_catalog", return_value=[CatalogEntry("2", name, is_preview=False)]) as probe, \
                    patch.object(plugin, "_sync_single_char_subprocess", return_value=(False, "")) as sync:
                asyncio.run(request(token + "怎么一图流"))
                probe.assert_not_called()
                asyncio.run(request(token + "不存在的角色一图流"))
                sync.assert_not_called()
                asyncio.run(request(token + alias + "一图流"))
                sync.assert_awaited_once_with(gid, name)
                probe.assert_called_once()
                plugin.enabled_games = [g for g in plugin.enabled_games if g != gid]
                sync.reset_mock()
                refused = asyncio.run(request(f"/card {token} {name}"))
                self.assertIn("未启用", refused[0][1])
                sync.assert_not_called()
