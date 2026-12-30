"""原神与星铁的档案解析、推荐关联、素材指纹、缺项保护及离线重绘。"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from core import CatalogEntry, RuntimePaths, get_adapter, get_template_hash
from core.dict_cache import card_regressions, compute_url_hash, load_url_manifest
from core.games import hoyo_card as cards
from core.games import hoyo_profile
from core.games.genshin import adapter as gi_adapter
from core.games.genshin import profile as genshin
from core.games.hoyo_profile import base_stats, plain
from core.games.hoyo_quality import SECTIONS, guide_gaps
from core.games.hsr import profile as hsr
from core.quality import evaluate_card_quality
from core.renderer import create_jinja_env
from tests.test_hoyo_catalog import ACHERON, CALC, _graph, _hsr_page, _wiki, catalog
from tests.test_hoyo_lineups import GI, SR, _card


def _module(name, key, values):
    return {"name": name, "components": [{"component_id": key, "data": json.dumps(values)}]}


def _test_card(gid):
    adapter = get_adapter(gid)
    data = _card(gid, GI if gid == "genshin" else SR)
    data["meta"].update(profile_sources=[{"name": "档案", "url": "https://example.invalid/wiki"}],
                        fetched_at="2026-12-29T15:00:00+08:00", template_hash=get_template_hash(adapter.get_template_path()),
                        profile_element="雷", profile_kind="长柄武器" if gid == "genshin" else "虚无",
                        catalog_update_at="rev1")
    data["skills"]["passives"] = [{"slot": "被动", "name": "技能甲", "summary": "测试说明"}]
    return data


class HoyoParserTests(unittest.TestCase):
    def test_constellation_missing_row_does_not_shift_or_alias_different_number(self):
        entry = CatalogEntry("2404", GI[0], raw={"talents": [
            {"name": f"第{i}阶", "icon": f"图{i}"} for i in range(1, 7)]})
        tables = [{"row": [[f"第{i}阶", f"说明{i}"] for i in (1, 3, 4, 5, 6)]}]
        page = {"modules": [_module("命之座", "multi_table", {"tables": tables})]}
        profile = {"constellation": {"1": {"id": 1, "name": "第3阶", "description": "错位"}}}
        nodes = genshin._nodes(entry, page, profile)
        self.assertEqual([n["node_num"] for n in nodes], [1, 3, 4, 5, 6])
        self.assertEqual(nodes[1]["icon_url"], "图3")
        profile["constellation"]["1"].update(name="第2阶", description="正确")
        self.assertEqual(genshin._nodes(entry, page, profile)[1]["summary"], "正确")

    def test_first_attack_from_calculator_requires_skill_id_and_matching_name(self):
        entry = CatalogEntry("505504", "旅行者·风（女）", raw={
            "skill_list": [{"id": 111, "name": "普通攻击·异邦铁风", "pos_name": "普通攻击"}]})
        row = {"name": "异邦铁风", "skillId": 111, "description": "<p>普通攻击说明</p>"}
        for change, expected in (({}, "普通攻击说明"), ({"name": "异邦岩锋"}, ""), ({"skillId": 222}, "")):
            talent = {"talent": {"0": dict(row, **change)}}
            skill, = genshin._skills(entry, {}, talent)["priority"]
            self.assertEqual(skill["summary"], expected)

    def test_level_90_uses_attack_without_weapon_and_strips_placeholders(self):
        page = {"modules": [_module("", "role_ascension", {"list": [
            {"tab_name": "90级属性", "attr": [{"key": "攻击力", "value": ["带武器 360 无武器 337"]},
                                           {"key": "比例", "value": ["#1[i]"]}]}]})]}
        self.assertEqual(base_stats(page, 90), {"level": 90, "items": [{"label": "攻击力", "value": "337"}]})
        for text in ("#1[f2]%", "Crit Rate", "防御アップ", "{{未替换}}", "$undefined"):
            self.assertFalse(plain(text), text)
        self.assertFalse(base_stats(page, 80))

    def test_enhanced_traces_match_eidolons_and_extra_node_does_not_occupy_a_rank(self):
        old = [{"tag": "战技", "name": "甲", "subList": [{"subDesc": "旧版效果"}]}]
        current = [{"tag": "战技", "name": "甲", "subList": [{"subDesc": "新版效果"}]},
                   {"tag": "额外能力", "name": "乙", "subList": [{"subDesc": "新版阈值"}]}]
        trace = {"isEnhanced": True, "points": old, "pointsEnhanced": current}
        html = ("<tr>【1】初始</tr><tr>基础效果</tr><tr>【3】提高</tr><tr>【加强前】原始 【加强后】现行</tr>"
                "<tr>【奇缘星魂】单独列出</tr><tr>特殊效果</tr>")
        page = {"modules": [_module("", "trace_graph", trace),
                            _module("角色星魂", "character_rich", {"richText": html})]}
        skills = hsr._skills(page, {})
        self.assertTrue(skills["enhanced"])
        self.assertEqual(skills["priority"][0]["summary"], "新版效果")
        self.assertEqual(skills["passives"][0]["summary"], "新版阈值")
        nodes, extra = hsr._nodes(page, {})
        self.assertEqual([n["node_num"] for n in nodes], [1, 3])
        self.assertEqual(nodes[1]["summary"], "现行")
        self.assertEqual(extra["title"], "单独列出")
        self.assertFalse(hsr._skills({"modules": [{"components": [_graph(dict(trace, pointsEnhanced=[]))]}]}, {})["priority"])

    def test_multiple_subtitles_one_slot_and_nested_memosprite_fallback(self):
        entry, = catalog.parse_catalog("hsr", _wiki("hsr", ACHERON), [CALC])
        page = _hsr_page(entry, points=[{"tag": "普攻", "name": "", "subList": [
            {"subTitle": "一式", "subDesc": "初始形态"}, {"subTitle": "二式", "subDesc": "后续形态"}]}])
        profile = {"traces": {"servantSkills": {
            "skills": {"1": {"skillList": {"1": {"type": "忆灵技", "name": "招式甲"},
                                            "2": {"type": "忆灵技", "name": "招式乙"}}}},
            "talents": {"2": {"skillList": {"3": {"type": "忆灵天赋", "name": "天赋甲"}}}},
        }}}
        skills = hsr._skills(page, profile)
        self.assertEqual([(s["slot"], s["name"]) for s in skills["priority"]],
                         [("普攻", "一式/二式"), ("忆灵技", "招式甲/招式乙"), ("忆灵天赋", "天赋甲")])
        self.assertEqual(hsr._scaling({"description": "提高#1[f1]%", "params": [0.15]}), "提高15%")
        self.assertFalse(hsr._scaling({"description": "提高#2[i]%", "params": [0.15]}))

    def test_ranks_only_when_explicit_and_teams_bound_to_current_catalog(self):
        people = [CatalogEntry(str(i), n, is_preview=False) for i, n in enumerate(SR)]
        data = _test_card("hsr")
        guide = {"priority": [["终结技"], ["战技", "天赋"], ["普攻"]], "teams": data["teams"]["items"]}
        cards.merge_guide("hsr", people[0], people, data, guide)
        self.assertEqual([s.get("rank") for s in data["skills"]["priority"]], [1, 2, 2, 3])
        self.assertEqual(data["skills"]["priority_text"], "终结技 > 战技 = 天赋 > 普攻")
        self.assertEqual(len(data["teams"]["items"]), 1)
        people[1] = CatalogEntry("1", SR[1], is_preview=True)
        self.assertFalse(cards._teams("hsr", people[0], people, guide))
        gi = _test_card("genshin")
        guide = {"priority": [["元素爆发"], ["元素战技"]], "priority_text": "元素爆发≥元素战技，不升级普通攻击"}
        cards.merge_guide("genshin", CatalogEntry("2404", GI[0]), [], gi, guide)
        self.assertTrue(all("rank" not in s for s in gi["skills"]["priority"]))
        self.assertIn("不升级", gi["skills"]["priority_text"])


class HoyoCardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.paths.ensure_dirs()

    def test_nahida_framing_uses_verified_pixels_and_identity_only(self):
        from PIL import Image

        gp = self.paths.for_game("genshin")
        gp.ensure_dirs()
        path = gp.assets_dir / "stand.png"
        info = {"name": "纳西妲", "entry_id": "5111", "avatar_id": "10000073", "portrait_stand_local": path.as_uri()}
        # 用合成像素检验匹配与回退，不需要把角色素材打进测试包。
        with Image.new("RGBA", (1288, 1022), "#26a75a") as im:
            digest = hashlib.sha256(im.tobytes()).hexdigest()
            with patch.object(gi_adapter, "_NAHIDA_WISH", digest):
                for compression in (1, 9):
                    im.save(path, compress_level=compression)
                    data = _test_card("genshin")
                    data["character"].update(info)
                    data["meta"].update(profile_name=info["name"], entry_id=info["entry_id"], avatar_id=info["avatar_id"])
                    ctx = get_adapter("genshin").prepare_render_context(data, game_paths=gp)
                    self.assertEqual(ctx["character"]["portrait_focus"], {"x": 48.6, "below": 56.4, "height": 615})
                for key, wrong in (("name", "雷电将军"), ("avatar_id", "10000052"), ("entry_id", "2404")):
                    self.assertFalse(gi_adapter._wish_focus({**info, key: wrong}, gp))
                self.assertFalse(gi_adapter._wish_focus(info, self.paths.for_game("hsr")))
                im.putpixel((0, 0), (0, 0, 0, 255))
                im.save(path)
                self.assertFalse(gi_adapter._wish_focus(info, gp))

    def test_genshin_wish_id_cannot_borrow_another_avatars_icon(self):
        entry = CatalogEntry("5111", "纳西妲", element="草", raw={"weapon_type": "法器", "avatar_id": "10000073"},
                             is_preview=False)
        official = {"id": entry.entry_id}
        profile = dict(id=10000073, name="纳西妲", icon="UI_AvatarIcon_Nahida", rank=5, element="Grass",
                       weaponType="WEAPON_CATALYST", route="Nahida")
        cache = self.paths.for_game("genshin").data_dir / "cache"
        with (patch.object(hoyo_profile, "_wiki", return_value=official) as wiki,
              patch.object(hoyo_profile, "valid_wiki", return_value=True),
              patch.object(hoyo_profile, "fetch_profile", return_value=profile) as detail,
              patch.object(hoyo_profile, "yatta_items", return_value={"10000073": profile}) as index):
            self.assertEqual(hoyo_profile.load_sources("genshin", entry, None, cache_dir=cache), (official, profile))
            index.assert_called_once_with("genshin", "avatar", cache_dir=cache, proxy=None)
            detail.return_value = dict(profile, icon="UI_AvatarIcon_Shougun")
            self.assertEqual(hoyo_profile.load_sources("genshin", entry, None, cache_dir=cache), (official, {}))
            wiki.side_effect = TimeoutError()
            with self.assertRaisesRegex(ValueError, "立绘标识"):
                hoyo_profile.load_sources("genshin", entry, None, cache_dir=cache)

    def test_old_builds_team_requires_repair_and_hides_only_unverified_team(self):
        ad = get_adapter("genshin")
        card = _test_card("genshin")
        card["meta"].update(team_source="Genshin-Builds", build_role="雷伤辅C")
        self.assertTrue(ad.needs_profile_update(card))
        self.assertTrue(ad.needs_recommendation_review(card))
        self.assertTrue(ad.block_incomplete_push(card))
        self.assertNotIn("## 配队", cards.knowledge_base("genshin", card))
        ctx = ad.prepare_render_context(deepcopy(card), game_paths=self.paths.for_game("genshin"))
        self.assertTrue(ctx["meta"]["guide_pending"])
        self.assertFalse(ctx["teams"])
        self.assertEqual(ctx["weapons"], card["weapons"])
        team = card["teams"]["items"][0]
        team["tag"] = "雷电将军 · 主输出"
        self.assertTrue(ad.block_incomplete_push(card))
        team.update(tag="雷电将军 · 副输出", note="示例命座　行秋 2 命、班尼特 6 命")
        self.assertFalse(ad.needs_profile_update(card))
        self.assertFalse(ad.block_incomplete_push(card))
        self.assertIn(team["note"], cards.knowledge_base("genshin", card))
        next_card = deepcopy(card)
        row = next_card["teams"]["items"][0]
        row["members"].reverse()
        row["note"] = "示例命座　行秋 2 命"
        self.assertIn("coverage_lost:team_context", card_regressions(card, next_card, game_id="genshin"))
        row["members"][0]["name"] = "钟离"
        self.assertFalse(card_regressions(card, next_card, game_id="genshin"))
        next_card["meta"]["team_source"] = "原神 BWIKI"
        row.pop("tag")
        self.assertFalse(ad.needs_profile_update(next_card))

    def test_unavailable_guide_and_manual_corrections_are_rechecked_against_catalog(self):
        for gid in ("genshin", "hsr"):
            with self.subTest(game=gid):
                gp = self.paths.for_game(gid)
                gp.ensure_dirs()
                ad, complete = get_adapter(gid), _test_card(gid)
                ch = complete["character"]
                kind = "weapon_type" if gid == "genshin" else "path"
                entry = CatalogEntry(ch["entry_id"], ch["name"], "rev1", element=ch["element"],
                                     raw={"avatar_id": ch["avatar_id"], kind: ch[kind]}, is_preview=False)
                override = gp.overrides_dir / f"{entry.name}.json"
                _, arm, gear = SECTIONS[gid]
                profile = {"character": dict(ch, en_name=""), "skills": complete["skills"]}

                def assemble():
                    return cards.assemble(ad, entry, [entry], gp, "hash", proxy=None, failed_urls=set())

                with (patch.object(cards, "load_sources", return_value=({"id": entry.entry_id}, {})),
                      patch.object(ad, "parse_profile", side_effect=lambda *_: deepcopy(profile)),
                      patch.object(cards, "build_materials", return_value=complete["materials"]),
                      patch.object(ad, "fetch_guide", side_effect=TimeoutError("模拟失联"))):
                    pending = assemble()
                    self.assertTrue(pending["meta"]["guide_pending"])
                    self.assertFalse(pending[arm]["items"])
                    self.assertFalse(pending["teams"]["items"])
                    self.assertFalse(pending["skills"]["priority_text"])
                    manual = {key: complete[key] for key in (arm, gear, "teams", "skills")}
                    override.write_text(json.dumps(manual), encoding="utf-8")
                    self.assertTrue(ad.check_guide_readiness(assemble()).ready)
                    manual[gear] = {"sets": []}
                    manual["meta"] = {"guide_pending": False}
                    override.write_text(json.dumps(manual), encoding="utf-8")
                    self.assertTrue(ad.block_incomplete_push(assemble()))
                    wrong = {"meta": {"profile_element": "风"}, "character": {"element": "风"}}
                    override.write_text(json.dumps(wrong), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "身份不符"):
                        assemble()

    def test_verified_asset_fallback_retains_real_fingerprint_and_rejects_stale_file(self):
        gp = self.paths.for_game("genshin")
        gp.ensure_dirs()
        card = _test_card("genshin")
        ch = card["character"]
        first, second = "https://gi.yatta.moe/assets/UI/first.png", "https://act-upload.mihoyo.com/ys-obc/spare.png"
        ch.update(portrait_stand_url=first, portrait_fallback_url=second)
        ch.pop("portrait_stand_local")
        png = Path(__file__).resolve().parents[1] / "logo.png"

        def download(url, path, **opts):
            if url == second:
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(png, path)
                return True
            return False

        with patch.object(cards, "_download", side_effect=download):
            cards.localize(card, gp)
        rel = ch.pop("portrait_stand_local")
        manifest = load_url_manifest(gp.assets_dir / ".url_manifest.json")
        self.assertEqual(manifest[rel], compute_url_hash(second))
        self.assertEqual(manifest["@verified/" + rel], compute_url_hash(second))
        with patch.object(cards, "_download", return_value=False):
            cards.localize(card, gp)
            self.assertEqual(ch.pop("portrait_stand_local"), rel)
            ch["portrait_fallback_url"] += "?changed=1"
            cards.localize(card, gp)
        self.assertFalse(ch.get("portrait_stand_local"))
        self.assertEqual((gp.data_dir / rel).read_bytes(), png.read_bytes())
        self.assertTrue(cards._safe_asset("https://fastcdn.mihoyo.com/static-resource-v2/skill.png"))
        self.assertFalse(cards._safe_asset("https://fastcdn.mihoyo.com/unrelated.png"))
        self.assertFalse(cards._safe_asset("https://example.invalid/file.png"))

    def test_complete_card_pending_and_relaxed_push_policy(self):
        for gid in ("genshin", "hsr"):
            ad, data = get_adapter(gid), _test_card(gid)
            nodes, arm, gear = SECTIONS[gid]
            self.assertTrue(ad.check_guide_readiness(data).ready, guide_gaps(gid, data))
            self.assertFalse(ad.needs_profile_update(data))
            self.assertFalse(ad.block_incomplete_push(data))
            for key in ("materials", "teams", arm, gear, "skills"):
                broken = {**data, key: {}}
                self.assertTrue(ad.needs_profile_update(broken), key)
                self.assertTrue(ad.block_incomplete_push(broken), key)
            for key in ("entry_id", "avatar_id"):
                broken = deepcopy(data)
                for part in ("character", "meta"):
                    del broken[part][key]
                self.assertTrue(ad.block_incomplete_push(broken), key)
            broken = deepcopy(data)
            broken["skills"]["priority"][0].pop("summary")
            self.assertTrue(ad.block_incomplete_push(broken))
            broken = deepcopy(data)
            broken["character"][nodes][-1]["node_num"] = 6
            self.assertTrue(ad.block_incomplete_push(broken))
            sample = deepcopy(data)
            sample["character"]["element_icon_url"] = "https://gi.yatta.moe/assets/UI/test.png"
            self.assertTrue(ad.needs_profile_update(sample))
            cards.refresh_status(gid, sample)
            self.assertTrue(sample["meta"]["guide_pending"])
            sample["character"]["element_icon_local"] = "assets/shared/icon.png"
            cards.refresh_status(gid, sample)
            self.assertFalse(ad.needs_profile_update(sample))

    def test_different_paths_need_their_own_skills(self):
        for path, extras in (("欢愉", ["欢愉技"]), ("记忆", ["忆灵技", "忆灵天赋"])):
            data = _test_card("hsr")
            data["character"]["path"] = path
            for slot in extras:
                self.assertIn("skills", guide_gaps("hsr", data))
                data["skills"]["priority"].append({"name": "示例", "slot": slot, "summary": "说明"})
            self.assertNotIn("skills", guide_gaps("hsr", data))
            self.assertIn("materials", guide_gaps("hsr", data))

    def test_no_source_hides_rank_role_and_stats_even_if_only_those_survive(self):
        env = create_jinja_env()
        for gid in ("genshin", "hsr"):
            ad, doc = get_adapter(gid), _test_card(gid)
            _, arm, gear = SECTIONS[gid]
            doc["meta"].pop("guide_sources")
            doc["meta"]["build_role"] = "未经核实流派"
            doc["skills"]["priority"][0].update(rank=2, level_target="未经核实等级")
            doc["skills"].pop("priority_text")
            doc[arm] = doc["teams"] = {}
            doc[gear].pop("sets")
            self.assertTrue(ad.needs_recommendation_review(doc))
            ctx = ad.prepare_render_context(deepcopy(doc))
            html = env.get_template(ad.template_name).render(**ctx)
            self.assertIn("角色档案 · 攻略待补", html)
            self.assertIn("测试技能", html)
            self.assertNotIn("未经核实", html)
            self.assertNotIn("主属性", html)
            self.assertNotIn("#2<", html)
            self.assertNotIn("hero-bg-splash\"", html)
            self.assertEqual(doc["skills"]["priority"][0]["rank"], 2)

    def test_old_profile_cannot_lose_unrelated_character_detail_or_icon(self):
        for gid in ("genshin", "hsr"):
            data = _test_card(gid)
            node_key, arm, gear = SECTIONS[gid]
            data["character"][node_key][0]["icon_local"] = "图标"
            data["skills"]["passives"][0]["icon_local"] = "被动图"
            data[arm]["items"][0]["icon_local"] = "装备图"
            data["teams"]["items"][0]["members"][1].update(avatar_url="头像地址", avatar_local="头像")
            data["base_stats"] = {"level": 80, "items": [{"label": "攻击力", "value": "900"}]}
            for path in [
                ("character", node_key, 0, "icon_local"), ("character", node_key, 1, "summary"),
                ("skills", "passives", 0, "icon_local"), (arm, "items", 0, "icon_local"),
                ("teams", "items", 0, "members", 1, "avatar_local"), (gear, "sub_stats"),
                ("base_stats", "items"), ("materials", "steps"),
                *([("character", "special_eidolon")] if gid == "hsr" else []),
            ]:
                changed = deepcopy(data)
                target = changed
                for key in path[:-1]:
                    target = target[key]
                target.pop(path[-1])
                changed["character"][node_key][-1]["icon_local"] = "别阶新增"
                self.assertTrue(card_regressions(data, changed, game_id=gid), path)
            self.assertFalse(card_regressions(data, deepcopy(data), game_id=gid))

    def test_quality_flags_english_but_allows_official_hsr_names(self):
        data = _test_card("hsr")
        data["teams"]["items"][0]["members"][-1]["name"] = "Saber"
        self.assertFalse(evaluate_card_quality("hsr", data))
        data["relics"]["main_stats"][0]["stat"] = "Crit Rate"
        data["skills"]["priority"][0]["summary"] = "提高#1[i]%"
        problems = evaluate_card_quality("hsr", data)
        self.assertIn("english_leak:relics_stat", problems)
        self.assertIn("dirty_wiki_markup:skill_summary", problems)

    def test_kb_includes_source_conditions_cost_ranges_and_extra_eidolon(self):
        for game, labels in (("genshin", ["元素爆发", "普通攻击", "示例流派", "限定条件"]),
                             ("hsr", ["光锥", "奇缘星魂", "隧洞遗器", "位面饰品", "普攻 1 到 6 级"])):
            data = _test_card(game)
            text = cards.knowledge_base(game, data)
            for label in [*labels, "测试材料", "攻略就绪", "https://example.invalid/guide", "2026-12-29"]:
                self.assertIn(label, text)
