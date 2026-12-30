"""原神、星铁的入口、升级和图鉴。全部使用隔离数据目录和模拟宿主。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import CatalogEntry, RuntimePaths, SubscriptionStore, get_adapter
from core.atlas import AtlasIndex, AtlasQuery, catalog_rows
from core.atlas_view import _online_avatar
from core.help_card import build_help_context, build_help_html, build_help_text
from core.paths import GAME_ICONS_DIR, ROOT_DIR
from core.registry import list_game_ids, resolve_game_id
from core.subscriptions import parse_subscription_targets, reconcile_game_list_config
from tests.test_phase4_scheduler import _FakeContext, _collect_async_gen, _restore_modules
from tests.test_phase7_reliability import _load_main_module, _StopTrackingEvent

_OLD = ["wuthering_waves", "zzz", "endfield", "nte"]


class _Config(dict):
    saves = 0

    def save_config(self):
        self.saves += 1


class HoyoDiscovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(Path(tmp.name) / "plugin_data")

    def test_registry_defaults_and_help(self):
        games = list_game_ids()
        self.assertTrue({"genshin", "hsr"} <= set(games))
        schema = json.loads((ROOT_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        for key in ("enabled_games", "default_games"):
            self.assertEqual(schema[key]["default"], games)
        options = dict(runtime_paths=self.paths, enabled_games=["hsr"], session_subscriptions=["hsr"])
        context = build_help_context(**options)
        self.assertEqual([g["game_id"] for g in context["games"]], games)
        html, _ = build_help_html(**options)
        text = build_help_text(**options)
        for sample in ("原神 雷电将军 一图流", "星铁 黄泉 一图流"):
            self.assertIn(sample, html)
            self.assertIn(sample.replace(" ", ""), text)
        self.assertIn("原神 (genshin) [未启用]", text)
        self.assertIn("崩坏：星穹铁道 (hsr) [已订阅推送]", text)

    def test_subscription_aliases_and_disabled_games(self):
        for token in ("原神", "ys", "gi", "Genshin Impact"):
            self.assertEqual(resolve_game_id(token), "genshin")
        for token in ("崩坏星穹铁道", "崩坏：星穹铁道", "星穹铁道", "崩铁", "星铁", "hsr", "Honkai Star Rail"):
            self.assertEqual(resolve_game_id(token), "hsr")
        for command in ("原神星铁", "ys，hsr/原神", "Genshin Impact Honkai Star Rail", "gi, honkai  star rail"):
            result = parse_subscription_targets(command)
            self.assertEqual(result.game_ids, ["genshin", "hsr"])
            self.assertEqual(result.unknown_tokens, [])
        result = parse_subscription_targets("原神 星铁 未知游戏", enabled_games=["hsr"])
        self.assertEqual(result.game_ids, ["hsr"])
        self.assertEqual(result.disabled_games, ["genshin"])
        self.assertEqual(result.unknown_tokens, ["未知游戏"])
        self.assertEqual(parse_subscription_targets("全部").game_ids, list_game_ids())

    def test_upgrade_four_defaults_without_saved_state_and_manual_disable(self):
        mod, saved = _load_main_module(self.paths.data_dir, "game_card_main_hoyo_upgrade")
        self.addCleanup(_restore_modules, saved)
        cfg = _Config(enabled_games=_OLD.copy(), default_games=_OLD.copy(), enable_auto_sync=False)
        plugin = mod.GameCardPlugin(_FakeContext(), config=cfg)
        self.assertEqual(cfg.saves, 1)
        for key in ("enabled_games", "default_games"):
            self.assertEqual(cfg[key], list_game_ids())
            self.assertEqual(getattr(plugin, key), cfg[key])
        state = json.loads(self.paths.config_state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["known_games"], list_game_ids())

        disabled = _Config(enabled_games=_OLD.copy(), default_games=_OLD.copy(), enable_auto_sync=False)
        plugin = mod.GameCardPlugin(_FakeContext(), config=disabled)
        self.assertEqual(disabled.saves, 0)
        self.assertEqual(plugin.enabled_games, _OLD)
        self.assertEqual(plugin.default_games, _OLD)
        for game, message in (("genshin", "原神雷电将军一图流"), ("hsr", "星铁黄泉一图流")):
            with patch.object(plugin._get_adapter(game), "probe_catalog") as probe:
                event = _StopTrackingEvent(umo="group:1", message_str=message)
                replies = _collect_async_gen(plugin.on_game_card_query(event))
                self.assertIn("当前未启用", replies[-1][1])
                self.assertIn(game, replies[-1][1])
                probe.assert_not_called()

    def test_upgrade_keeps_custom_defaults_and_existing_session_subscriptions(self):
        self.paths.ensure_dirs()
        self.paths.config_state_path.write_text(json.dumps({"known_games": _OLD}), encoding="utf-8")
        store = SubscriptionStore(self.paths.subscriptions_path)
        store.subscribe("group:1", ["zzz"])
        before = self.paths.subscriptions_path.read_bytes()
        mod, saved = _load_main_module(self.paths.data_dir, "game_card_main_hoyo_custom")
        self.addCleanup(_restore_modules, saved)
        cfg = _Config(enabled_games=["zzz", "nte"], default_games=["nte"], enable_auto_sync=False)
        plugin = mod.GameCardPlugin(_FakeContext(), config=cfg)
        self.assertEqual(cfg.saves, 1)
        self.assertEqual(cfg["enabled_games"], ["zzz", "nte", "genshin", "hsr"])
        self.assertEqual(cfg["default_games"], ["nte"])
        self.assertEqual(plugin.sub_store.get_session_games("group:1"), ["zzz"])
        self.assertEqual(self.paths.subscriptions_path.read_bytes(), before)

    def test_absent_or_empty_lists_are_not_written_back(self):
        for value in (None, []):
            result = reconcile_game_list_config(
                registered_ids=list_game_ids(), configured_enabled=value, configured_default=value,
                state_path=self.paths.config_state_path,
            )
            self.assertEqual(result.enabled_games, list_game_ids())
            self.assertEqual(result.default_games, list_game_ids())
            self.assertFalse(result.enabled_mutated or result.default_mutated)

    def test_previous_all_defaults_follow_implicit_enabled_once(self):
        self.paths.ensure_dirs()
        mod, saved = _load_main_module(self.paths.data_dir, "game_card_main_hoyo_implicit")
        self.addCleanup(_restore_modules, saved)
        for options in ({}, {"enabled_games": []}):
            with self.subTest(options=options):
                self.paths.config_state_path.write_text(json.dumps({"known_games": _OLD}), encoding="utf-8")
                cfg = _Config(default_games=_OLD.copy(), enable_auto_sync=False, **options)
                plugin = mod.GameCardPlugin(_FakeContext(), config=cfg)
                self.assertEqual(plugin.enabled_games, list_game_ids())
                self.assertEqual(plugin.default_games, list_game_ids())
                self.assertEqual(cfg["default_games"], list_game_ids())
                self.assertEqual(cfg.get("enabled_games"), options.get("enabled_games"))
                self.assertEqual(cfg.saves, 1)
                cfg["default_games"] = _OLD.copy()
                restarted = mod.GameCardPlugin(_FakeContext(), config=cfg)
                self.assertEqual(restarted.default_games, _OLD)
                self.assertEqual(cfg.saves, 1)

    def test_implicit_enabled_does_not_expand_custom_or_unsaved_defaults(self):
        self.paths.ensure_dirs()
        for index, (known, enabled, defaults) in enumerate((
            (_OLD, [], ["zzz"]), (_OLD, None, []), (None, [], _OLD),
            ([], [], _OLD), (["retired"], None, _OLD), ([], ["zzz"], ["zzz"]),
        )):
            with self.subTest(known=known, enabled=enabled, defaults=defaults):
                path = self.paths.data_dir / f"config-{index}.json"
                if known is not None:
                    path.write_text(json.dumps({"known_games": known}), encoding="utf-8")
                result = reconcile_game_list_config(
                    registered_ids=list_game_ids(), configured_enabled=enabled, configured_default=defaults,
                    state_path=path, has_existing_runtime_data=True,
                )
                self.assertEqual(result.enabled_games, enabled or list_game_ids())
                self.assertEqual(result.default_games, defaults or list_game_ids())
                self.assertFalse(result.enabled_mutated or result.default_mutated)
                if known != _OLD:
                    self.assertFalse(result.newly_added_games)

    def test_upgrade_does_not_fill_empty_default_setting(self):
        mod, saved = _load_main_module(self.paths.data_dir, "game_card_main_hoyo_empty_default")
        self.addCleanup(_restore_modules, saved)
        cfg = _Config(enabled_games=_OLD.copy(), default_games=[], enable_auto_sync=False)
        plugin = mod.GameCardPlugin(_FakeContext(), config=cfg)
        self.assertEqual(cfg.saves, 1)
        self.assertEqual(cfg["enabled_games"], list_game_ids())
        self.assertEqual(cfg["default_games"], [])
        self.assertEqual(plugin.default_games, list_game_ids())

    def test_online_and_local_atlas_filters(self):
        for game, name, attributes, tag in (
            ("genshin", "雷电将军", {"weapon_type": "长柄武器"}, "长柄武器"),
            ("hsr", "黄泉", {"path": "虚无"}, "虚无"),
        ):
            index = AtlasIndex(get_adapter(game), self.paths)
            data = {"element": "雷", "rarity": 5, **attributes}
            catalog = catalog_rows([CatalogEntry("1", name, raw=data, element="雷", rarity=5)])
            online = index.page(AtlasQuery.parse(game, ["雷", tag, "五星", "在线"]), catalog)
            self.assertEqual([entry.name for entry in online.entries], [name])
            self.assertIn(tag, online.facets)
            self.assertFalse(index.page(AtlasQuery.parse(game, ["火", tag, "在线"]), catalog).entries)

            gp = self.paths.for_game(game)
            gp.ensure_dirs()
            profile = {"character": {"name": name, **data}, "meta": {"game_id": game, "build_role": "主输出"}}
            path = gp.chars_dir / f"{name}.json"
            query = AtlasQuery.parse(game, ["雷", tag, "5星", "主输出"])
            path.write_text(json.dumps(profile), encoding="utf-8")
            self.assertFalse(index.page(query).entries)
            profile["meta"]["guide_sources"] = [{"name": "示例攻略"}]
            path.write_text(json.dumps(profile), encoding="utf-8")
            local = index.page(query)
            self.assertEqual([entry.name for entry in local.entries], [name])
            self.assertIn(f"雷 · {tag} · 主输出", local.text())

    def test_online_avatar_domains_paths_and_game_binding(self):
        _online_avatar.cache_clear()
        self.addCleanup(_online_avatar.cache_clear)
        act = "https://act-upload.mihoyo.com"
        static = "https://uploadstatic.mihoyo.com"
        suffix = "/2026/12/01/123/abc_456.png"
        with patch("core.atlas_view.build_opener") as network:
            for url in (
                act + "/ys-obc" + suffix, act + "/sr-wiki-other" + suffix,
                static + "/sr-wiki" + suffix, act + "/sr-wiki/../ys-obc" + suffix,
                act + "/sr-wiki/%2e%2e" + suffix, act + "/sr-wiki" + suffix + "?next=abc",
                act + ".example.org/sr-wiki" + suffix, act.replace("https:", "http:") + "/sr-wiki" + suffix,
                "https://patchwiki.biligame.com/sr-wiki" + suffix,
            ):
                self.assertFalse(_online_avatar(url, "", 0, "hsr"), url)
            network.assert_not_called()
            opened = network.return_value.open
            opened.return_value.__enter__.return_value.read.return_value = (GAME_ICONS_DIR / "zzz.png").read_bytes()
            for game, prefix in (
                ("genshin", act + "/ys-obc"), ("genshin", static + "/ys-obc"),
                ("genshin", act + "/wiki-user-upload"), ("hsr", act + "/sr-wiki"),
            ):
                uri = _online_avatar(prefix + suffix, "", 0, game)
                self.assertTrue(uri.startswith("data:image/png;base64,"))
                self.assertEqual(opened.call_args.args[0].full_url, prefix + suffix)
            self.assertFalse(_online_avatar(act + "/sr-wiki" + suffix, "", 0, "genshin"))
            self.assertEqual(opened.call_count, 4)
