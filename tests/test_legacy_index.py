"""老目录里的姓名索引只能参与匹配，不能用来重建或替换 PNG。"""

import asyncio
import json
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from core import CatalogEntry, RuntimePaths, discover_adapters, get_adapter
from core.models import deep_merge_override
from core.renderer import (
    create_jinja_env, get_template_hash, render_and_commit_character, render_local_cards, render_single_json,
)
from core.storage import atomic_write_text
from tests.test_phase4_scheduler import _FakeContext, _FakeEvent, _restore_modules
from tests.test_phase7_reliability import _load_main_module


class LegacyIndexTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = RuntimePaths.from_data_dir(folder.name)

    def index(self, game, name="测试角色", **extra):
        gp = self.paths.for_game(game.game_id)
        gp.ensure_dirs()
        jp = gp.chars_dir / f"{name}.json"
        jp.write_text(json.dumps({"character": {"name": name}, **extra}), encoding="utf-8")
        return gp, jp, gp.cards_dir / f"{name}.png"

    def test_index_never_replaces_an_existing_png_even_on_forced_or_bulk_render(self):
        for game in discover_adapters():
            with self.subTest(game=game.game_id), patch.object(game, "probe_catalog") as probe, \
                    patch.object(game, "sync_all") as sync, \
                    patch.dict("sys.modules", {"playwright.sync_api": MagicMock()}), \
                    patch("core.renderer.render_card_png") as render:
                gp, jp, png = self.index(game)
                old = jp.read_bytes()
                png.write_bytes(b"old")
                kwargs = dict(data_dir=self.paths.data_dir)
                self.assertEqual(game.ensure_character_card(jp.stem, **kwargs)[1], png)
                with self.assertRaisesRegex(FileNotFoundError, "姓名索引"):
                    game.ensure_character_card(jp.stem, force_render=True, **kwargs)
                with self.assertRaisesRegex(ValueError, "姓名索引"):
                    render_single_json(jp, game_id=game.game_id, **kwargs)
                stats = render_local_cards([jp.stem], game_id=game.game_id, **kwargs)
                self.assertEqual((stats["failed"], stats["updated"]), (1, 0))
                render.assert_not_called()
                probe.assert_not_called()
                sync.assert_not_called()
                self.assertEqual((png.read_bytes(), jp.read_bytes()), (b"old", old))

    def test_nested_empty_lists_and_identifiers_cannot_enable_empty_redraws(self):
        for gid, extra in (
            ("wuthering_waves", {"skills": {"priority": [], "passives": [None]}, "materials": {"note": " "}}),
            ("zzz", {"character": {"name": "测试角色", "id": "type-123"}, "meta": {"game_id": "zzz"}}),
            ("nte", {"character": {"name": "测试角色", "en_name": "Foo"}, "version": "v1"}),
        ):
            game = get_adapter(gid)
            gp, jp, png = self.index(game, **extra)
            png.write_bytes(b"old")
            self.assertTrue(game.cached_card_state(gp, png).index_only)
            with patch("core.games.base.render_single_json") as draw:
                game.ensure_character_card(jp.stem, allow_online_sync=False, data_dir=self.paths.data_dir)
                draw.assert_not_called()
            self.assertEqual(png.read_bytes(), b"old")

    def test_failed_md_or_json_write_restores_old_artifacts_or_leaves_no_new_png(self):
        game = get_adapter("zzz")
        gp, jp, png = self.index(game)
        md = gp.kb_docs_dir / (jp.stem + ".md")
        old = jp.read_bytes()
        card = {"character": {"name": jp.stem, "element": "冰"}}

        def render(_page, _env, _card, dest, **kw):
            dest.write_bytes(b"new")
            return 900, 1200

        def save(path, value):
            if path == fail_at:
                raise OSError("写入失败")
            atomic_write_text(path, value)

        for has_old in (False, True):
            if has_old:
                png.write_bytes(b"old")
                md.write_bytes(b"old-md")
            for fail_at in (md, jp):
                with self.subTest(has_old=has_old, fail_at=fail_at.suffix), \
                        patch("core.renderer.render_card_png", side_effect=render), \
                        patch("core.renderer.atomic_write_text", side_effect=save):
                    with self.assertRaisesRegex(OSError, "写入失败"):
                        render_and_commit_character(None, None, card, "new-md", jp, md, png,
                                                    runtime_paths=gp, game_id=game.game_id)
                    self.assertEqual(jp.read_bytes(), old)
                    self.assertEqual(png.read_bytes() if png.exists() else None, b"old" if has_old else None)
                    self.assertEqual(md.read_bytes() if md.exists() else None, b"old-md" if has_old else None)
                    self.assertEqual(game.cached_card_state(gp, png).needs_profile, not has_old)
                    self.assertFalse(list(gp.data_dir.rglob("*.bak")))

    def test_missing_png_needs_an_exact_online_repair_and_never_falls_back_to_index(self):
        for game in discover_adapters():
            with self.subTest(game=game.game_id), patch.object(game, "probe_catalog_for_runtime") as probe, \
                    patch.object(game, "sync_all") as sync, patch("core.games.base.render_single_json") as draw:
                gp, jp, png = self.index(game)
                kwargs = dict(data_dir=self.paths.data_dir)
                self.assertTrue(game.cached_card_state(gp, png).repair_on_query)
                with self.assertRaisesRegex(FileNotFoundError, "姓名索引"):
                    game.ensure_character_card(jp.stem, allow_online_sync=False, **kwargs)
                probe.assert_not_called()
                probe.return_value = [CatalogEntry("2", jp.stem + "乙")]
                with self.assertRaisesRegex(FileNotFoundError, "姓名索引"):
                    game.ensure_character_card(jp.stem, **kwargs)
                sync.assert_not_called()
                self.assertFalse(png.exists())
                _, jp, png = self.index(game, "同名修复", meta={"template_hash": "stale"})
                png.write_bytes(b"")
                probe.return_value = [CatalogEntry("3", jp.stem)]
                sync.side_effect = OSError("暂时离线")
                for _ in range(2):
                    with self.assertRaisesRegex(FileNotFoundError, "姓名索引"):
                        game.ensure_character_card(jp.stem, **kwargs)
                self.assertEqual(sync.call_count, 1)
                self.assertEqual(sync.call_args.kwargs["chars"], [jp.stem])
                self.assertFalse(png.read_bytes())
                draw.assert_not_called()

    def test_astrbot_index_repair_is_gated_and_reuses_verified_result(self):
        module, saved = _load_main_module(self.paths.data_dir, "main_legacy_index")
        self.addCleanup(_restore_modules, saved)
        plugin = module.GameCardPlugin(_FakeContext(), config={"enable_auto_sync": False})
        game = plugin._get_adapter("zzz")
        _, jp, png = self.index(game, "星见雅")

        async def query():
            event = _FakeEvent(umo="group:mock", message_str="绝区零雅一图流")
            return [row async for row in plugin.on_game_card_query(event)]

        async def repair(gid, name):
            self.assertEqual((gid, name), ("zzz", jp.stem))
            jp.write_text(json.dumps({"character": {"name": name, "element": "冰"},
                                      "meta": {"template_hash": get_template_hash(game.get_template_path())}}),
                          encoding="utf-8")
            png.write_bytes(b"repaired")
            return True, ""

        with patch.object(game, "probe_catalog", return_value=[CatalogEntry("1", "星见雅")]) as probe, \
                patch.object(plugin, "_sync_single_char_subprocess", side_effect=repair) as sync, \
                patch.object(module, "render_single_json") as draw, patch.object(plugin, "_run_card_subprocess") as run:
            plugin.enable_on_demand_sync = False
            result = asyncio.run(query())
            self.assertIn("姓名索引", result[0][1])
            probe.assert_not_called()
            plugin.enable_on_demand_sync = True
            for _ in range(2):
                self.assertEqual(asyncio.run(query()), [("image", str(png))])
            probe.assert_called_once()
            sync.assert_awaited_once()
            draw.assert_not_called()
            run.assert_not_called()

    def test_real_template_keeps_verified_fields_when_meta_missing_and_lists_are_null(self):
        env = create_jinja_env()
        for gid, field in (("zzz", "mindscapes"), ("endfield", "potentials"), ("nte", "awakenings")):
            with self.subTest(game=gid):
                game = get_adapter(gid)
                source = {"character": {"name": "测试角色", "element": "冰", "role_tags": ["旧标签"],
                                        field: [{"title": "旧节点"}], "resonances": [{"title": "已核实共鸣"}]}}
                override = {"character": {field: None, "role_tags": None}}
                data = deep_merge_override(source, override)
                body = env.get_template(game.template_name).render(**game.prepare_render_context(data)).split("<body>")[-1]
                self.assertIn("测试角色", body)
                self.assertNotIn("旧标签", body)
                self.assertNotIn("旧节点", body)
                self.assertNotIn("None", body)
                if gid == "nte":
                    self.assertIn("已核实共鸣", body)
                self.assertIsNone(data["character"][field])
