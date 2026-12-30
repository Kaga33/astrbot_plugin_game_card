"""两款游戏的国服目录、分游戏详情与预告状态。HTTP 全部在进程内模拟。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from core import RuntimePaths, get_adapter
from core.games import hoyo_api, hoyo_catalog as catalog
from core.games.base import CardDeliveryHeld
from core.games.hoyo_profile import load_sources, valid_profile, valid_wiki
from core.quality import has_profile_mismatch


def _wiki(game, *entries):
    channel = 25 if game == "genshin" else 18
    return {"list": [{"id": channel, "name": "角色", "list": list(entries)}]}


def _entry(game, eid, name, element, kind, *, stars="五星", summary="", corner="None"):
    gi = game == "genshin"
    filters = ["星级/" + stars, ("元素/" if gi else "属性/") + element, ("武器/" if gi else "命途/") + kind]
    return {"content_id": eid, "title": name, "summary": summary, "corner_mark": corner,
            "ext": json.dumps({"c_25" if gi else "c_18": {"filter": {"text": json.dumps(filters)}}})}


def _calc(aid, name, dmg, kind, **extras):
    return {"item_name": name, "item_id": str(aid), "damage_type": str(dmg), "avatar_base_type": str(kind),
            "max_level": 80, "is_forward": False, "rarity": "5", **extras}


def _gi(aid="10000052", name="雷电将军", eid="2404", elem=5, weapon=13):
    return {"id": int(aid), "name": name, "element_attr_id": elem, "weapon_cat_id": weapon,
            "avatar_level": 5, "max_level": 90, "skill_list": [{"name": "天赋"}], "talents": [{"name": "命座"}],
            "wiki_url": f"https://baike.mihoyo.com/ys/obc/content/{eid}/detail"}


RAIDEN = _entry("genshin", "2404", "雷电将军", "雷", "长柄武器")
ACHERON = _entry("hsr", "2300", "黄泉", "雷", "虚无")
CALC = _calc("1308", "黄泉", 8, 5)


def _graph(data):
    return {"componentId": "trace_graph", "data": json.dumps(data)}


def _hsr_page(entry, *, name=None, attr="lightning", kind="Nihility", points=None):
    aid = entry.raw["avatar_id"]
    graph = {"roleId": aid, "points": points or []}
    return {"id": entry.entry_id, "title": entry.raw["title"], "summary": "角色-" + entry.name,
            "rpg_new_tmp_content": {
                "type": "role", "base": {"userInfo": {"name": name or entry.name, "avatarId": aid,
                                                      "baseType": kind, "elementId": attr, "rarity": entry.rarity}},
                "modules": [{"components": [_graph(graph)]}],
            }}


class HoyoCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.paths.ensure_dirs()

    def test_http_only_probe_uses_two_chinese_sources_and_follows_pagination(self):
        other = _entry("genshin", "5111", "纳西妲", "草", "法器")
        sources = [
            _wiki("genshin", RAIDEN, other),
            {"total": 2, "list": [_gi()]},
            {"total": 2, "list": [_gi(10000073, "纳西妲", "5111", 4, 10)]},
        ]
        with patch.object(catalog, "request_data", side_effect=sources) as get, \
                patch("subprocess.Popen", side_effect=AssertionError("阶段一不能启动进程")):
            entries = get_adapter("原神").probe_catalog(proxy="http://localhost:1234")
        self.assertEqual([(e.name, e.raw["avatar_id"], e.is_preview) for e in entries],
                         [("雷电将军", "10000052", False), ("纳西妲", "10000073", False)])
        self.assertIn("ys_obc", get.call_args_list[0].args[0])
        self.assertEqual([c.kwargs["payload"]["page"] for c in get.call_args_list[1:]], [1, 2])
        self.assertTrue(all(c.kwargs["proxy"] == "http://localhost:1234" for c in get.call_args_list))
        with patch.object(catalog, "request_data", side_effect=[_wiki("hsr", ACHERON), {"list": [CALC]}]) as get:
            entry, = get_adapter("星铁").probe_catalog()
        self.assertIn("sr_wiki", get.call_args_list[0].args[0])
        self.assertIn("rpgcalc", get.call_args_list[1].args[0])
        self.assertEqual((entry.name, entry.entry_id, entry.raw["avatar_id"]), ("黄泉", "2300", "1308"))
        self.assertFalse(entry.is_preview)

    def test_empty_and_conflicting_catalog_cannot_seed_or_replace(self):
        for wiki, calc in (({}, [CALC]), (_wiki("hsr", ACHERON), []),
                           (_wiki("hsr", ACHERON), [_calc(1310, "流萤", 2, 1)]),
                           (_wiki("hsr", ACHERON), [CALC, dict(CALC, is_forward=True)]),
                           (_wiki("hsr", ACHERON, dict(ACHERON, content_id=9000)), [CALC])):
            with self.subTest(wiki=wiki), self.assertRaises((RuntimeError, ValueError)):
                catalog.parse_catalog("hsr", wiki, calc)
        with patch.object(catalog, "request_data", side_effect=[
            _wiki("genshin", RAIDEN), {"total": 2, "list": [_gi()]}, {"total": 2, "list": [_gi()]}
        ]), self.assertRaisesRegex(RuntimeError, "重复分页"):
            catalog.fetch_catalog("genshin")

    def test_ownership_and_release_are_separate_in_both_games(self):
        for change in ({"wiki_url": "https://baike.mihoyo.com/ys/obc/content/1/detail"},
                       {"talents": []}, {"max_level": 80}, {"avatar_level": 4}, {"is_preview": True}):
            e, = catalog.parse_catalog("genshin", _wiki("genshin", RAIDEN), [dict(_gi(), **change)])
            self.assertTrue(e.is_preview, change)
        for change in ({"is_forward": True}, {"is_forward": None}, {"max_level": 1}, {"rarity": "4"}):
            e, = catalog.parse_catalog("hsr", _wiki("hsr", ACHERON), [dict(CALC, **change)])
            self.assertTrue(e.is_preview, change)
        for flag in ("Preview", "ComingSoon", "", None):
            e, = catalog.parse_catalog("hsr", _wiki("hsr", dict(ACHERON, corner_mark=flag)), [CALC])
            self.assertTrue(e.is_preview, flag)
            with patch("core.games.hoyo_profile._wiki") as detail, self.assertRaises(ValueError):
                load_sources("hsr", e, None)
            detail.assert_not_called()

    def test_only_matching_new_evidence_can_clear_hold_even_after_restart(self):
        adapter = get_adapter("hsr")
        other = _entry("hsr", "2674", "流萤", "火", "毁灭")
        ff = _calc(1310, "流萤", 2, 1)
        gp = self.paths.for_game("hsr")
        gp.ensure_dirs()

        def probe(entries, records):
            result = catalog.parse_catalog("hsr", _wiki("hsr", *entries), records)
            with patch.object(adapter, "probe_catalog", return_value=result):
                return adapter.query_catalog(runtime_paths=self.paths)

        self.assertTrue(probe([other, ACHERON], [ff])[1].is_preview)
        self.paths = RuntimePaths.from_data_dir(self.paths.data_dir)
        probe([other], [ff])
        self.assertTrue(adapter.is_catalog_preview("黄泉", self.paths))
        waiting = probe([other, ACHERON], [ff, dict(CALC, is_forward=True)])
        with patch.object(adapter, "probe_catalog", return_value=waiting), \
                patch("core.games.hoyo.assemble") as fetch, patch("subprocess.Popen") as spawn, \
                self.assertRaises(CardDeliveryHeld):
            adapter.sync_all(chars=["黄泉"], exact_char=True, data_dir=self.paths.data_dir)
        fetch.assert_not_called()
        spawn.assert_not_called()
        self.assertFalse(probe([ACHERON, other], [CALC, ff])[0].is_preview)
        adapter.check_card_delivery("黄泉", self.paths)

    def test_traveler_element_gender_and_game_id_not_catalog_order(self):
        names = [_entry("genshin", str(e), "旅行者·风", "风", "单手剑") for e in (505504, 505499, 505501)]
        rows = [_gi(aid, "旅行者", "", 2, 1) for aid in (10000005, 10000007)]
        entries = catalog.parse_catalog("genshin", _wiki("genshin", *names), rows)
        self.assertEqual([(e.name, e.raw["avatar_id"]) for e in entries],
                         [("旅行者·风（女）", "10000007-anemo"), ("旅行者·风（男）", "10000005-anemo")])
        self.assertTrue(all(e.is_preview is False for e in entries))
        detail = {"id": 505504, "name": "旅行者·风", "status": "Online", "menus": [{"id": 25, "name": "角色"}],
                  "modules": [{"components": [{"component_id": "role_base_info",
                                               "data": json.dumps({"name": "旅行者（荧）", "star": 5})}]}]}
        self.assertTrue(valid_wiki("genshin", entries[0], detail))
        for changes in ({"lang": "en-us"}, {"beta": True}, {"status": "Offline"},
                        {"name": "旅行者·岩"}, {"ext": {"corner_mark": "Preview"}},
                        {"ext": {"fe_ext": _entry("genshin", 505504, "旅行者·风", "火", "单手剑")["ext"]}}):
            self.assertFalse(valid_wiki("genshin", entries[0], dict(detail, **changes)), changes)
        self.assertFalse(valid_wiki("genshin", entries[1], dict(detail, id=505499)))

    def test_trailblazer_summary_and_both_march_forms(self):
        entries = [
            _entry("hsr", "4442", "开拓者•记忆", "冰", "记忆", summary="角色-开拓者•记忆（女）"),
            _entry("hsr", "3121", "仙舟三月七", "虚数", "巡猎", stars="四星"),
            _entry("hsr", "100", "三月七", "冰", "存护", stars="四星"),
        ]
        records = [_calc(8008, "开拓者", 4, 8), _calc(1001, "三月七", 4, 6, rarity="4"),
                   _calc(1224, "三月七", 64, 2, rarity="4")]
        tb, hunt, march = catalog.parse_catalog("hsr", _wiki("hsr", *entries), records)
        self.assertEqual([e.raw["avatar_id"] for e in (tb, hunt, march)], ["8008", "1224", "1001"])
        self.assertEqual(tb.name, "开拓者·记忆（女）")
        page = _hsr_page(tb, name="开拓者•记忆", attr="ice", kind="Memory")
        self.assertTrue(valid_wiki("hsr", tb, page))
        self.assertFalse(valid_wiki("hsr", tb, dict(page, summary="角色-开拓者•记忆（男）")))
        self.assertFalse(valid_wiki("hsr", tb, _hsr_page(tb, name="开拓者•记忆（男）", attr="ice", kind="Memory")))
        self.assertTrue(valid_wiki("hsr", hunt, _hsr_page(hunt, attr="imaginary", kind="TheHunt")))
        self.assertFalse(valid_wiki("hsr", hunt, _hsr_page(march)))

    def test_wrong_game_same_number_and_cross_character_components_are_rejected(self):
        entry, = catalog.parse_catalog("hsr", _wiki("hsr", ACHERON), [CALC])
        page = _hsr_page(entry)
        self.assertTrue(valid_wiki("hsr", entry, page))
        wrong = _hsr_page(entry)
        wrong["rpg_new_tmp_content"]["modules"][0]["components"][0] = _graph({"roleId": "1310"})
        for detail in ({"id": "2300", "name": "螃蟹"}, wrong, _hsr_page(entry, attr="fire"),
                       _hsr_page(entry, kind="Destruction"), dict(page, title="黄泉2")):
            with patch("core.games.hoyo_profile._wiki", return_value=detail), \
                    patch("core.games.hoyo_profile.fetch_profile") as supplemental, self.assertRaises(ValueError):
                load_sources("hsr", entry, None)
            supplemental.assert_not_called()
        data = {"name": "黄泉", "id": 1308, "rank": 5,
                "types": {"pathType": {"name": "虚无"}, "combatType": {"name": "雷"}}}
        self.assertTrue(valid_profile("hsr", entry, data))
        for changes in ({"icon": "1310"}, {"id": 1310}, {"name": "Acheron"},
                        {"eidolons": {"131001": {"id": 131001, "rank": 1}}},
                        {"traces": {"mainSkills": {"1310001": {"id": 1310001}}}}):
            self.assertFalse(valid_profile("hsr", entry, dict(data, **changes)), changes)
        with patch("core.games.hoyo_profile._wiki", return_value=page), \
                patch("core.games.hoyo_profile.fetch_profile", return_value=dict(data, id=1310)):
            self.assertEqual(load_sources("hsr", entry, None), (page, {}))

    def test_bailu_zero_header_id_requires_one_verified_graph_and_explicit_filters(self):
        row = _entry("hsr", "564", "白露", "雷", "丰饶")
        entry, = catalog.parse_catalog("hsr", _wiki("hsr", row), [_calc("1211", "白露", 8, 7)])
        page = dict(_hsr_page(entry, attr="", kind=""), ext=row["ext"])
        root = page["rpg_new_tmp_content"]
        info = root["base"]["userInfo"]
        info["avatarId"] = "0"
        graph = _graph({"roleId": "1211", "path": "abundance"})
        module = root["modules"][0]
        module["components"] = [graph]
        data = {"name": "白露", "id": 1211, "rank": 5,
                "types": {"pathType": {"name": "丰饶"}, "combatType": {"name": "雷"}}}
        with patch("core.games.hoyo_profile._wiki", return_value=page), \
                patch("core.games.hoyo_profile.fetch_profile", return_value=data):
            self.assertEqual(load_sources("hsr", entry, None), (page, data))
        self.assertFalse(valid_wiki("hsr", entry, dict(page, summary="角色-黄泉")))
        hold, = catalog.parse_catalog("hsr", _wiki("hsr", dict(row, corner_mark="Preview")), [_calc("1211", "白露", 8, 7)])
        self.assertFalse(valid_wiki("hsr", hold, page))
        for graphs in ([], [graph, graph], [_graph({"roleId": 1211})],
                       [_graph({"roleId": 1212, "path": "abundance"})],
                       [_graph({"roleId": 1211, "path": "destruction"})]):
            with patch.dict(module, components=graphs):
                self.assertFalse(valid_wiki("hsr", entry, page))
        for changes in ({"avatarId": "1212"}, {"avatarId": ""}, {"avatarId": None}, {"name": "白露2"},
                        {"elementId": "fire"}, {"baseType": "Destruction"}, {"rarity": 4}):
            with patch.dict(info, changes):
                self.assertFalse(valid_wiki("hsr", entry, page))
        for ext in ("{}", _entry("hsr", "564", "白露", "风", "丰饶")["ext"],
                    _entry("hsr", "564", "白露", "雷", "丰饶", stars="四星")["ext"]):
            self.assertFalse(valid_wiki("hsr", entry, dict(page, ext=ext)))

    def test_known_form_conflicts_remain_blocked_offline(self):
        for game, name, aid, fields in (
            ("genshin", "旅行者·火（男）", "10000005-anemo", {"element": "风"}),
            ("genshin", "旅行者·风（女）", "10000005-anemo", {}),
            ("hsr", "开拓者·同谐（女）", "1308", {}),
            ("hsr", "开拓者·同谐（女）", "8006", {"path": "存护"}),
            ("hsr", "仙舟三月七", "1001", {}),
            ("hsr", "三月七", "1224", {}),
        ):
            data = {"meta": {"avatar_id": aid, "profile_name": name},
                    "character": {"avatar_id": aid, "name": name, **fields}}
            self.assertTrue(has_profile_mismatch(game, data), data)

    @patch("core.games.hoyo_api.time.sleep")
    def test_transient_http_and_empty_payload_retry_but_not_missing_pages(self, sleep):
        expected = {"retcode": 0, "data": {"page": {"id": 1}}}
        for first in (HTTPError("", 503, "", {}, None), {"retcode": 0, "data": {"page": {}}},
                      {"retcode": -1, "data": {"page": {"id": 1}}}, []):
            with patch.object(hoyo_api, "http_get_json", side_effect=[first, expected]) as get:
                self.assertEqual(hoyo_api.request_data("url", section="page"), expected["data"])
            self.assertEqual(get.call_count, 2)
        with patch.object(hoyo_api, "http_get_json", side_effect=HTTPError("", 404, "", {}, None)) as get:
            with self.assertRaises(HTTPError):
                hoyo_api.request_data("url")
            get.assert_called_once()
        with patch.object(hoyo_api, "http_post_json", return_value={"retcode": 0, "data": {}}) as post, \
                self.assertRaises(RuntimeError):
            hoyo_api.request_data("url", payload={"size": 2})
        self.assertEqual(post.call_count, 2)

    def test_dictionary_cached_by_game_and_section_and_invalid_response_does_not_replace(self):
        cache = Path(self.paths.data_dir) / "cache"
        items = {"1308": {"id": 1308, "name": "黄泉"}}
        with patch.object(hoyo_api, "request_data", return_value={"items": items}) as source:
            for _ in range(2):
                self.assertEqual(hoyo_api.yatta_items("hsr", "avatar", cache_dir=cache), items)
            source.assert_called_once()
        cache_file, = cache.glob("*.json")
        os.utime(cache_file, (1, 1))
        old = cache_file.read_bytes()
        with patch.object(hoyo_api, "request_data", return_value={"items": {"1308": {"id": 1310, "name": "流萤"}}}):
            self.assertEqual(hoyo_api.yatta_items("hsr", "avatar", cache_dir=cache), items)
            self.assertEqual(cache_file.read_bytes(), old)
            with self.assertRaises(ValueError):
                hoyo_api.yatta_items("genshin", "avatar", cache_dir=cache)
            with self.assertRaises(ValueError):
                hoyo_api.yatta_items("hsr", "relic", cache_dir=cache)
