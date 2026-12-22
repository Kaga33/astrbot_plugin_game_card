"""鸣潮多套声骸的专题归属、旧卡升级与降级保护。仅使用合成页面。"""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from core.dict_cache import card_regressions
from core.games.wuthering_waves import WutheringWavesAdapter, parser
from core.paths import GameRuntimePaths
from core.renderer import create_jinja_env, get_template_hash
from tests.test_ww_reliability import _detail, _topic


def _link(eid, label=""):
    body = label or f'<img src="https://example.org/{eid}.png">'
    return f'<a href="https://wiki.kurobbs.com/mc/item/{eid}">{body}</a>'


def _echo(eid, name, set_id):
    info = (
        "<tr><td>声骸等级</td><td>怒涛级</td></tr>"
        "<tr><td>「COST」</td><td>4</td></tr>"
        f"<tr><td>合鸣效果</td><td>{_link(set_id)}</td></tr>"
    )
    return {"id": eid, "name": f"{name}（声骸）", "content": {"modules": [{"components": [
        {"title": "声骸信息", "content": f"<table>{info}</table>"},
        {"title": "声骸技能", "content": f"<p>使用声骸技能，召唤{name}。</p>"},
        {"title": "声骸展示", "tabs": [{"content": f'<img src="https://example.org/{eid}.png">'}]},
    ]}]}}


def _bundle():
    topic = _topic()
    cache = {
        "1": _detail(), "2": topic, "3": {"id": 3, "name": "赫奕流明"},
        "11": _echo(11, "燎照之骑", 10),
        "12": _echo(12, "梦魇·燎照之骑", 10),
        "21": _echo(21, "无常凶鹭", 20),
    }
    tabs = parser.find_module(topic, "声骸套装推荐")["components"][0]["tabs"]
    tabs[:] = [{"title": "主流声骸"}]
    rows = []
    for sid, name, ids in ((10, "熔山裂谷", [12, 11]), (20, "轻云出月", [21])):
        cache[str(sid)] = {"id": sid, "name": f"{name}（合鸣）"}
        heading = _link(sid, name)
        choices = "".join(_link(eid) for eid in ids)
        rows.append(f"<tr><td>{heading}</td><td>{choices}</td></tr>")
        # 详情页再次给出同一组链接，顺序不同，不能将总览的首选置后或重复收录。
        detail = "".join(_link(eid) for eid in reversed(ids))
        tabs.append({"title": name, "content": f"<p>{heading}</p><p>五件套：套装效果</p>{detail}"})
    tabs[0]["content"] = "<table>" + "".join(rows) + "</table>"
    return cache


class TestWwEchoes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ww = WutheringWavesAdapter()
        self.gp = GameRuntimePaths.from_root(Path(tmp.name), self.ww.game_id)
        self.gp.ensure_dirs()
        self.version = get_template_hash(self.ww.get_template_path())

    def parse(self, cache):
        def image(_context, url, *_args, **_kwargs):
            return (f"assets/shared/{url.rsplit('/', 1)[-1]}" if url else ""), None

        with patch.object(parser, "find_topic_id", return_value="2"), \
             patch.object(parser, "fetch_api_on_goto", return_value={}), \
             patch.object(parser, "download_shared", side_effect=image):
            data, _ = parser.parse_character_bundle(
                None, None, {"entryId": 1, "name": "长离"}, {}, {}, {"今汐": {}}, {}, cache,
                self.version, runtime_paths=self.gp,
            )
        data["materials"].update(ascension_90=[{"name": "贝币"}], skill_upgrade=[{"name": "贝币"}])
        data["meta"]["guide_pending"] = False
        return data

    def test_multiple_candidates_belong_to_their_own_set_in_overview_order(self):
        data = self.parse(_bundle())
        self.assertEqual(data["meta"]["ww_source_revision"], 2)
        first, second = data["echoes"]["sets"]
        self.assertEqual([e["name"] for e in first["main_echoes"]], ["梦魇·燎照之骑", "燎照之骑"])
        self.assertEqual([e["name"] for e in second["main_echoes"]], ["无常凶鹭"])
        self.assertEqual(data["echoes"]["main_echo"], first["main_echoes"][0])
        for item, eid in zip(first["main_echoes"] + second["main_echoes"], (12, 11, 21)):
            self.assertEqual((item["cost"], item["tier"]), (4, "怒涛级"))
            self.assertIn(item["name"], item["note"])
            self.assertEqual(item["icon_local"], f"assets/shared/{eid}.png")
        self.assertFalse(self.ww.needs_profile_update(data))

    def test_mismatched_set_or_unavailable_detail_cannot_borrow_a_main_echo(self):
        for cause in ("wrong_set", "missing_detail", "placeholder", "wrong_set_name"):
            with self.subTest(cause=cause):
                cache = _bundle()
                if cause == "wrong_set":
                    cache["21"] = _echo(21, "无常凶鹭", 10)
                elif cause == "placeholder":
                    cache["21"]["content"]["modules"] = [{"components": []}]
                elif cause == "wrong_set_name":
                    cache["20"]["name"] = "其他套装（合鸣）"
                else:
                    del cache["21"]
                data = self.parse(cache)
                first, second = data["echoes"]["sets"]
                self.assertEqual([e["name"] for e in first["main_echoes"]], ["梦魇·燎照之骑", "燎照之骑"])
                self.assertFalse(second.get("main_echoes"))
                self.assertTrue(self.ww.needs_profile_update(data))
                self.assertTrue(self.ww.block_incomplete_push(data))

    def test_scoped_template_missing_icon_and_manual_override(self):
        data = self.parse(_bundle())
        data["echoes"]["sets"][1]["main_echoes"][0]["icon_local"] = ""
        tpl = create_jinja_env().get_template("card_ww.html")
        for overrides in ([], ["长离.json"]):
            data["meta"]["overrides_applied"] = overrides
            html = tpl.render(**data)
            self.assertEqual(html.count("主声骸："), 3)
            self.assertLess(html.index("主声骸：燎照之骑"), html.index("轻云出月"))
            self.assertLess(html.index("轻云出月"), html.index("主声骸：无常凶鹭"))
            self.assertNotIn('src=""', html)
        data["echoes"]["main_echo"] = {"name": "手工主声骸"}
        html = tpl.render(**data)
        self.assertIn("主声骸：手工主声骸", html)
        self.assertNotIn("主声骸：梦魇·燎照之骑", html)

    def test_old_multiple_sets_rechecked_even_after_template_upgrade(self):
        data = self.parse(_bundle())
        updated = deepcopy(data)
        data["meta"]["ww_source_revision"] = 1
        for group in data["echoes"]["sets"]:
            group.pop("main_echoes", None)
        path = self.gp.chars_dir / "长离.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        state = self.ww.cached_card_state(self.gp, self.gp.cards_dir / "长离.png")
        self.assertFalse(state.needs_render)
        self.assertTrue(state.repair_on_query)
        self.assertTrue(parser.is_char_missing_data(path, self.version))
        updated["echoes"]["main_echo"] = updated["echoes"]["sets"][1]["main_echoes"][0]
        self.assertFalse(card_regressions(data, updated))
        updated["echoes"]["sets"][0]["main_echoes"][0]["icon_local"] = ""
        self.assertIn("coverage_lost:echo:梦魇·燎照之骑:icon_local", card_regressions(data, updated))

    def test_echo_effects_keep_conditions_within_one_rarity(self):
        body = ("<p>5★</p><p>短按声骸技能，幻形攻击。</p><p>最后一段命中后，提升伤害。</p>"
                "<p>4★</p><p>使用声骸技能，另一档攻击。</p>")
        self.assertEqual(parser._echo_skill_note(body), "短按声骸技能，幻形攻击。 最后一段命中后，提升伤害。")
        self.assertEqual(parser._echo_skill_note("<p>使用声骸技能，攻击。</p><p>冷却时间：20秒</p>"
                                                 "<p>4★</p><p>施放延奏技能</p>"), "使用声骸技能，攻击。")

    def test_single_set_with_links_keeps_both_choices_and_rechecks_mismatches(self):
        cache = _bundle()
        tabs = parser.find_module(cache["2"], "声骸套装推荐")["components"][0]["tabs"]
        tabs.pop()
        card = self.parse(cache)
        choices = card["echoes"]["sets"][0]["main_echoes"]
        self.assertEqual([x["name"] for x in choices], ["梦魇·燎照之骑", "燎照之骑"])
        cache["11"] = _echo(11, "燎照之骑", 20)
        self.assertTrue(self.ww.block_incomplete_push(self.parse(cache)))

    def test_single_set_without_echo_links_remains_complete(self):
        cache = _bundle()
        cache["2"] = _topic()
        data = self.parse(cache)
        for revision in (1, 2):
            with self.subTest(revision=revision):
                data["meta"]["ww_source_revision"] = revision
                self.assertFalse(self.ww.needs_profile_update(data))
                self.assertTrue(self.ww.check_guide_readiness(data).ready)

    def test_new_candidate_cannot_mask_loss_on_another_set(self):
        old = self.parse(_bundle())
        for field in ("name", "note", "icon_local"):
            with self.subTest(field=field):
                new = deepcopy(old)
                first, second = new["echoes"]["sets"]
                # 在第二套补入有完整资料的候选，第一套原候选仍须逐项保护。
                lost = first["main_echoes"][1]
                second["main_echoes"].append({**lost, "name": "新增候选"})
                lost[field] = ""
                self.assertIn(f"coverage_lost:main_echo:熔山裂谷:燎照之骑:{field}", card_regressions(old, new))
        reordered = deepcopy(old)
        reordered["echoes"]["sets"].reverse()
        self.assertFalse(card_regressions(old, reordered))
