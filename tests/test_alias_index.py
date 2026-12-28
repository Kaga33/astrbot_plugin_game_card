"""英文名共用本地增量索引，异常候选不影响其他角色。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import api_server
from core import RuntimePaths
from core.aliases import AliasResolver, MultiGameAliasResolver
from core.card_transaction import CardRecoveryError
from tests.test_materials import WW, profile, store_card


class EnglishIndex(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.resolver = MultiGameAliasResolver({WW: AliasResolver(None)})
        self.doc = self.add("目标", "Target")

    def add(self, name, english, game=WW):
        data = profile(name, game)
        data["character"]["en_name"] = english
        return store_card(self.paths, data)

    def lookup(self, name):
        return self.resolver.resolve_any_game_detailed(name, self.paths, include_json=True)

    def test_http_skips_bad_neighbors_and_does_not_coerce_non_string_aliases(self):
        for i, bad in enumerate(([], {"character": "旧档案"}, {"character": ["Target"]}, {"character": {"en_name": "Target"}},
                                  {"character": {"en_name": ["Target"]}}, {"character": {"en_name": 123}})):
            self.doc.with_name(f"旧档{i}.json").write_text(json.dumps(bad), encoding="utf-8")
        self.doc.with_name("损坏.json").write_bytes(b"{")
        self.doc.with_name("串角.json").write_bytes(self.doc.read_bytes())
        for name in ("目标", "Target", "targ"):
            with self.subTest(name=name):
                result = api_server.dispatch_api_request("/materials?game=ww&name=" + name, runtime_paths=self.paths)
                self.assertEqual(result[0], 200)
        self.assertEqual(self.lookup("123"), ([], {}))

    def test_misses_are_incremental_across_resolvers_and_replacements(self):
        second = self.add("乙", "Beta")
        with patch("core.aliases.json.load", wraps=json.load) as read:
            self.assertEqual(self.lookup("Missing"), ([], {}))
            self.assertEqual(read.call_count, 2)
            self.assertEqual(self.lookup("Other"), ([], {}))
            other = AliasResolver(None)
            self.assertEqual(other.resolve_json_match("targ", self.doc.parent)[1], self.doc)
            self.assertEqual(read.call_count, 2)
            self.add("乙", "Target")
            self.assertCountEqual(self.lookup("Target")[1][WW], ["乙", "目标"])
            self.assertEqual(read.call_count, 3)
            second.unlink()
            self.assertEqual(self.lookup("Target"), ([(WW, "目标", self.doc)], {}))
            self.assertEqual(read.call_count, 3)
            new = self.doc.with_suffix(".tmp")
            new.write_text('{"character":{"name":"目标","en_name":"NewTarget"}}', encoding="utf-8")
            new.replace(self.doc)
            self.assertFalse(self.lookup("Target")[0])
            self.assertEqual(self.lookup("NewTarget")[0][0][2], self.doc)
            self.assertEqual(read.call_count, 4)

    def test_exact_file_and_manual_alias_need_no_english_index(self):
        resolver = self.resolver.get_resolver(WW)
        resolver.exact["Shortcut"] = "目标"
        with patch("core.aliases._english_name", side_effect=AssertionError):
            for key in ("目标", "Shortcut"):
                self.assertEqual(self.lookup(key)[0][0][2], self.doc)

    def test_exact_english_alias_wins_over_fuzzy_match_in_other_game(self):
        self.resolver.get_resolver("zzz")
        self.add("邻居", "Targeting", "zzz")
        self.assertEqual(self.lookup("Target"), ([(WW, "目标", self.doc)], {}))
        self.assertEqual({gid for gid, _, _ in self.lookup("Targ")[0]}, {WW, "zzz"})

    def test_transient_error_is_not_cached_and_changed_revision_cannot_be_mixed(self):
        original = Path.open

        def unavailable(path, *args, **kwargs):
            if path == self.doc:
                raise OSError("暂不可读")
            return original(path, *args, **kwargs)

        self.add("邻居", "Targeting")
        with patch.object(Path, "open", unavailable):
            status, _, _, _ = api_server.dispatch_api_request("/materials?game=ww&name=Target", runtime_paths=self.paths)
            self.assertEqual(status, 503)
        self.assertEqual(self.lookup("Target")[0][0][2], self.doc)

    def test_replacement_during_indexing_never_reuses_earlier_english_name(self):
        from core import aliases
        from core.card_transaction import card_guard

        read = aliases._indexed_names

        def replace_after_read(revisions):
            names = read(revisions)
            with card_guard(self.paths.for_game(WW)):
                self.add("目标", "Changed")
            return names

        with patch.object(aliases, "_indexed_names", side_effect=replace_after_read):
            with self.assertRaises(CardRecoveryError):
                self.lookup("Target")
        self.assertEqual(self.lookup("Target"), ([], {}))
        self.assertEqual(self.lookup("Changed")[0][0][2], self.doc)
