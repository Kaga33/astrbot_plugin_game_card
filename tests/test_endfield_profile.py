"""终末地的目录对齐、中文资料、图片和升级判定。只使用小型离线夹具。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError

from core.dict_cache import card_regressions, compute_url_hash, load_url_manifest, save_url_manifest
from core.games.endfield import adapter, profile, sources
from core.paths import RuntimePaths
from core.renderer import create_jinja_env

CID = "chr_0040_sweetpie"
PERSONNEL = (
    "<article><h3>基础档案</h3><p>【代号】小刻<br>【身份认证】罗德岛</p></article>"
    "<article><h3>人事简述</h3><p>来自罗德岛的干员。</p></article>"
)


def _index(*rows: tuple[str, str]) -> str:
    items = [{"name": name, "url": f"{profile.CEP_INDEX}/{cid}"} for name, cid in rows]
    data = {"@graph": [{"mainEntity": {"itemListElement": items}}]}
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def _costs() -> list[dict | list]:
    catalog = {
        "item_char_break_stage_1_2": {"name": "协议圆盘", "iconId": "item_disk", "rarity": 3},
        "item_gold": {"name": "折金票", "iconId": "item_gold", "rarity": 4},
    }
    rows: list[dict | list] = [{"catalog": catalog}]
    for stage in range(1, 5):
        mats = [{"itemId": "item_char_break_stage_1_2", "count": stage}, {"itemId": "item_gold", "count": 1600}]
        rows.append(["$", "article", str(stage), {"materials": mats}])
    for slot in ("NormalAttack", "NormalSkill", "ComboSkill", "UltimateSkill"):
        levels = {
            "labels": [f"Lv.{i}" for i in range(1, 10)] + ["M1", "M2", "M3"],
            "materials": [[]] + [[["item_gold", i]] for i in range(2, 13)],
        }
        rows.append({"skillId": f"{CID}_{slot}", "levels": levels})
    rows.append({"materials": [{"itemId": "item_gold", "count": 99999}]})  # 天赋
    return rows


def _page(costs: list | None = None) -> str:
    def article(label: str, title: str, src: str) -> str:
        return (
            f'<article><h3>{title}</h3><span data-slot="badge">{label}</span><img src="{src}">'
            '<div><span class="whitespace-pre-line">施加自然附着时恢复技力。</span></div></article>'
        )

    skills = "".join(
        article(slot, f"招式{i}", f"/images/wiki/skills/icon_test_{i}.avif?v=abc")
        for i, slot in enumerate(("战技", "普通攻击", "终结技", "连携技"))
    )
    pots = "".join(
        article(
            f"潜能等级 {idx}", f"强化{idx}",
            f"/images/wiki/character-potential/item_pic_{idx}_{CID}.avif" if idx % 2 else "",
        )
        for idx in (4, 2, 1, 5, 3)
    )
    payload = "1:" + json.dumps(costs if costs is not None else _costs()) + "\n"
    return (
        f'<section id="overview"><h2>小刻</h2><img src="/images/characters/full/{CID}.avif">'
        '<span aria-label="6★"></span><dt>元素</dt><dd>自然</dd><dt>职业</dt><dd>先锋</dd>'
        '<dt>武器类型</dt><dd>长柄武器</dd><dt>主能力</dt><dd>力量</dd><dt>副能力</dt><dd>敏捷</dd></section>'
        f'<section id="skills">{skills}</section><section id="potentials">{pots}</section>'
        f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"
    )


def _prydwen() -> dict:
    return {
        "character": {"slug": "kay", "rarity": "6", "fullImageUrl": "https://cdn.prydwen.gg/kay_full.webp",
                      "stats": {"main_stat": "Strength", "sub_stat": "Agility"}},
        "skillOrders": [{"Order": "Combo Skill <b>></b> Ultimate = Battle Skill > Basic Attack"}],
        "dupeCalcs": {f"Pot_{i}_team": 100 + i for i in range(1, 6)},
        "weaponRecs": [
            {"Weapon": "Sweet Deal", "Dupes": 5, "Percentage_top": "108.6%"},
            {"Weapon": "Sweet Deal", "Dupes": 0, "Percentage_top": "100%", "Percentage_bottom": "100%"},
        ],
    }


class EndfieldProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.gp = RuntimePaths.from_data_dir(self.root).for_game("endfield")
        self.gp.ensure_dirs()
        self.terms = sources.load_i18n_terms()
        self.game = adapter.EndfieldAdapter()

    def _supplement(self, bwiki: dict) -> dict:
        return profile.supplement_operator(
            "小刻", bwiki, "kay", {"小刻": CID}, self.terms, self.root / "cache", None,
        )

    def _assemble(self, detail: dict, p: dict, **kwargs) -> dict:
        dictionaries = sources.build_endfield_dictionaries([], [], {}, self.terms)
        data, _ = sources.assemble_endfield_character(
            {"name": "小刻", "entry_id": "prydwen:kay"}, detail, p, dictionaries,
            self.terms, template_hash="test_hash", **kwargs,
        )
        return data

    def test_exact_identity_and_ambiguous_catalog(self) -> None:
        page = _index(("小刻", CID), ("示例", CID), ("示例", "chr_1001_other"), ("缺页", "../../bad"))
        self.assertEqual(profile.parse_cep_index(page), {"小刻": CID})
        self.assertEqual(profile.parse_cep_profile(_page(), "其他", CID), {})
        self.assertEqual(profile.parse_cep_profile(_page(), "小刻", "chr_0001_other"), {})
        self.assertEqual(profile.parse_personnel(PERSONNEL, "其他"), {})
        with self.assertRaises(ValueError):
            self._assemble({"name": "其他"}, _prydwen())
        with mock.patch.object(sources, "_fetch_prydwen", return_value={"character": {"slug": "other"}}):
            with self.assertRaises(ValueError):
                sources.fetch_prydwen_endfield_character("kay")

    def test_endministrator_matches_gender_and_only_confirmed_unpublished_fifth(self) -> None:
        cid = "chr_9000_endmin"
        page = _page().replace("小刻", "管理员").replace(CID, cid)
        page = page.replace(f"/full/{cid}.avif", f"/full/{cid}-female.avif")
        for i in (1, 3, 5):
            page = page.replace(
                f'item_pic_{i}_{cid}.avif">',
                f'item_pic_{i}_chr_0002_endminm.avif"><img src="/images/wiki/character-potential/'
                f'item_pic_{i}_chr_0003_endminf.avif">',
            )
        before, fifth = page.split("强化5")
        page = before + "？？？" + fifth.replace("施加自然附着时恢复技力。", "？？？", 1)
        profile_data = profile.parse_cep_profile(page, "管理员", cid)
        self.assertEqual(profile_data["cep_pending_potential"], 5)
        pictures = [n["image_url"] for n in profile_data["potentials"] if n["image_url"]]
        self.assertEqual(len(pictures), 2)
        self.assertTrue(all(u.endswith("chr_0003_endminf.avif") for u in pictures))
        male = profile.parse_cep_profile(page.replace("-female.", "-male."), "管理员", cid)
        self.assertTrue(any("chr_0002_endminm" in n["image_url"] for n in male["potentials"]))
        self.assertFalse(profile.parse_cep_profile(page.replace("管理员", "小刻"), "小刻", cid))
        self.assertFalse(profile.parse_cep_profile(page.replace("-female.", "-other."), "管理员", cid))
        for bad in (page.replace("？？？", "", 1), page.replace("强化3", "？？？")):
            self.assertNotIn("cep_pending_potential", profile.parse_cep_profile(bad, "管理员", cid))

        profile_data.update(role_comment="档案", faction="阵营", profile_sources=["CEP"])
        card, md = sources.assemble_endfield_character(
            {"name": "管理员", "entry_id": "134"}, profile_data, {},
            sources.build_endfield_dictionaries([], [], {}, self.terms), self.terms,
        )
        self.assertEqual(len(card["character"]["potentials"]), 4)
        self.assertIn("暂未公开", md)
        self.assertNotIn("？？？", md)
        self.assertNotIn("missing_operator_potentials", adapter._profile_gaps(card))
        self.assertTrue(self.game.needs_profile_update(card))
        old = {"character": {"name": "管理员", "potentials": [{"summary": "已公开"}] * 5}}
        self.assertIn("coverage_lost:text:potentials", card_regressions(old, card))
        for field in ("operator_id", "cep_pending_potential", "profile_sources"):
            restore = card["meta"].pop(field)
            self.assertIn("missing_operator_potentials", adapter._profile_gaps(card))
            card["meta"][field] = restore

    def test_partial_bwiki_nodes_do_not_replace_cep_or_publish_pending_fifth(self):
        cid = "chr_9000_endmin"
        cep = {
            "name": "管理员", "operator_id": cid, "cep_pending_potential": 5,
            "potentials": [{"node_num": n, "title": f"强化{n}", "summary": "可靠说明"} for n in range(1, 5)],
            "talents": [{"name": "天赋甲", "summary": "已公开说明"}],
        }
        fifth = {"node_num": 5, "title": "？？？", "summary": "待补充"}
        bwiki = {"name": "管理员", "talents": [{"name": "天赋甲", "summary": ""}],
                 "potentials": [{"node_num": 2, "title": " ？？？ ", "summary": "???"}, fifth]}
        with mock.patch.object(profile, "_fetch", return_value=cep):
            def merged():
                return profile.supplement_operator("管理员", bwiki, "", {"管理员": cid}, self.terms, self.root, None)

            detail = merged()
            self.assertEqual(detail["potentials"], cep["potentials"])
            self.assertEqual(detail["talents"], cep["talents"])
            self.assertEqual(detail["cep_pending_potential"], 5)
            fifth["title"] = "新潜能"
            self.assertEqual(merged()["cep_pending_potential"], 5)
            fifth["summary"] = "正式说明"
            self.assertNotIn("cep_pending_potential", merged())
            self.assertEqual(merged()["potentials"][-1], fifth)

    def test_cep_array_json_ld_and_unordered_material_rows(self):
        index = _index(("小刻", CID))
        payload = index.split(">", 1)[1].split("<", 1)[0]
        index = '<script type="application/ld+json">bad</script>' + index.replace(payload, "[" + payload + "]")
        self.assertEqual(profile.parse_cep_index(index), {"小刻": CID})
        costs = _costs()
        costs[0]["catalog"]["item_gold"]["rarity"] = True
        for row in costs[1:5]:
            row[-1]["materials"].reverse()
        detail = profile.parse_cep_profile(_page(costs), "小刻", CID)
        self.assertEqual(detail["material_counts"]["elite_materials"]["折金票"], 6400)
        self.assertNotIn("折金票", detail["material_rarities"])

    def test_bwiki_pages_and_invalid_continuation(self):
        cursor = {"gcmcontinue": "page|2", "continue": "-||"}
        page1 = {"query": {"pages": {"11": {"title": "小刻"}}}, "continue": cursor}
        page2 = {"query": {"pages": {"12": {"title": "管理员"}}}}
        with mock.patch.object(sources, "bwiki_get_json", side_effect=[page1, page2]) as get:
            self.assertEqual(set(sources.fetch_bwiki_operator_revisions()), {"小刻", "管理员"})
            self.assertEqual(get.call_args.args[0]["gcmcontinue"], "page|2")
        for invalid in (page1, {"error": {"code": "badcontinue"}}, {**page2, "continue": {"action": "bad"}}):
            with mock.patch.object(sources, "bwiki_get_json", side_effect=[page1, invalid]), self.assertRaises(ValueError):
                sources.fetch_bwiki_operator_revisions()

    def test_thumbnail_fingerprint_retries_full_and_uses_cep_before_tiny_portrait(self):
        thumb = "https://example.org/images/zmd/thumb/a/ab/k.png/30px-k.png"
        full = "https://example.org/images/zmd/a/ab/k.png"
        cep = "https://example.org/full.avif"
        detail = {"images": {"portrait_url": thumb, "cep_portrait_url": cep}}
        available = {thumb}
        attempted = []
        manifest = {}

        def download(url, dest, **kwargs):
            if dest.name == "portrait.png":
                attempted.append(url)
            if url not in available:
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"PNG")
            return True

        with mock.patch.object(sources, "_download_image_png", side_effect=download):
            for next_url, order in ((thumb, [full, cep, thumb]), (cep, [full, cep]), (full, [full])):
                available.add(next_url)
                attempted.clear()
                card = self._assemble(detail, {}, game_paths=self.gp, url_manifest=manifest)
                path = card["character"]["portrait_local"]
                self.assertEqual(attempted, order)
                self.assertEqual(manifest[path], compute_url_hash(next_url))
        card.update(weapons={}, teams={}, graduation_stats={})
        self.assertIn("小刻", create_jinja_env().get_template("card_endfield.html").render(**card))

    def test_legacy_thumbnail_rechecks_each_path_once_and_keeps_old_art_on_failure(self):
        from PIL import Image

        thumb = "https://example.org/images/zmd/thumb/a/ab/k.png/30px-k.png"
        full = "https://example.org/images/zmd/a/ab/k.png"
        detail = {"images": {"portrait_url": thumb, "cep_portrait_url": "https://example.org/cep.avif"}}
        portrait = "assets/chars/小刻/portrait.png"
        avatar = "assets/chars/小刻/avatar.png"
        manifest = self.gp.assets_dir / ".url_manifest.json"
        # 旧下载器把缩略图记成原图。另一槽位有文件但没有指纹。
        for rel in (portrait, avatar):
            path = self.gp.data_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (30, 60)).save(path)
        old_image = (self.gp.data_dir / portrait).read_bytes()
        save_url_manifest(manifest, {portrait: compute_url_hash(full)})
        attempts = []
        unavailable = {"portrait.png"}

        def download(url, dest, **kwargs):
            attempts.append((dest.name, url, kwargs["force"]))
            if dest.name in unavailable or url != full:
                return False
            dest.write_bytes(b"full")
            return True

        with mock.patch.object(sources, "_download_image_png", side_effect=download):
            card = self._assemble(detail, {}, game_paths=self.gp)
            self.assertCountEqual(attempts, [("portrait.png", full, True), ("avatar.png", full, True)])
            self.assertEqual(card["character"]["portrait_local"], portrait)
            self.assertEqual((self.gp.data_dir / portrait).read_bytes(), old_image)
            self.assertEqual((self.gp.data_dir / avatar).read_bytes(), b"full")
            self.assertEqual(load_url_manifest(manifest)[avatar], compute_url_hash(full))
            attempts.clear()
            unavailable.clear()
            self._assemble(detail, {}, game_paths=self.gp)
            self.assertEqual(attempts, [("portrait.png", full, True)])
            self.assertEqual((self.gp.data_dir / portrait).read_bytes(), b"full")
            attempts.clear()
            self._assemble(detail, {}, game_paths=self.gp)
            self.assertFalse(attempts)

    def test_broken_legacy_portrait_can_use_cep_or_remain_missing(self):
        from io import BytesIO
        from PIL import Image

        full = "https://example.org/images/zmd/a/ab/k.png"
        cep = "https://example.org/cep.avif"
        detail = {"images": {"portrait_url": full, "cep_portrait_url": cep}}
        rel = "assets/chars/小刻/portrait.png"
        path = self.gp.data_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"broken")
        manifest = {}
        responses = {}
        with mock.patch.object(sources, "build_opener") as opener:
            opener.return_value.open.side_effect = lambda req, **kw: BytesIO(responses.get(req.full_url, b"bad"))
            for available in (False, True):
                if available:
                    buf = BytesIO()
                    Image.new("RGB", (400, 800)).save(buf, "PNG")
                    responses[cep] = buf.getvalue()
                card = self._assemble(detail, {}, game_paths=self.gp, url_manifest=manifest, failed_urls={full})
                self.assertEqual(card["character"]["portrait_local"], rel if available else "")
                if not available:
                    self.assertNotIn(rel, manifest)
        with Image.open(path) as image:
            self.assertEqual(image.size, (400, 800))
        self.assertEqual(manifest[rel], compute_url_hash(cep))

    def test_recorded_thumbnail_needs_no_refresh_when_full_size_is_unavailable(self):
        from PIL import Image

        thumb = "https://example.org/images/zmd/thumb/a/ab/k.png/30px-k.png"
        full = "https://example.org/images/zmd/a/ab/k.png"
        paths = ["assets/chars/小刻/portrait.png", "assets/chars/小刻/avatar.png"]
        for rel in paths:
            path = self.gp.data_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (30, 60)).save(path)
        # 旧清单已经明确记了小图地址。主图本轮有失败缓存时应直接使用现有小图。
        manifest = {rel: compute_url_hash(thumb) for rel in paths}
        with mock.patch.object(sources, "_download_image_png", return_value=False) as download:
            card = self._assemble({"images": {"portrait_url": thumb}}, {}, game_paths=self.gp,
                                  url_manifest=manifest, failed_urls={full})
            download.assert_not_called()
        self.assertEqual(card["character"]["portrait_local"], paths[0])
        self.assertEqual(card["character"]["avatar_local"], paths[1])

    def test_shared_portrait_url_only_falls_back_for_failed_avatar(self):
        thumb = "https://example.org/images/zmd/thumb/a/ab/k.png/30px-k.png"
        full = "https://example.org/images/zmd/a/ab/k.png"
        detail = {"images": {"portrait_url": thumb}}
        manifest, failed = {}, set()

        def download(url, dest, **kwargs):
            if url == full and dest.name == "avatar.png":
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(url, encoding="utf-8")
            return True

        with mock.patch.object(sources, "_download_image_png", side_effect=download):
            # 第二轮复用头像失败缓存，已命中的主图指纹仍须保留。
            for _ in range(2):
                card = self._assemble(detail, {}, game_paths=self.gp, url_manifest=manifest, failed_urls=failed)
                for field, expected in (("portrait_local", full), ("avatar_local", thumb)):
                    rel = card["character"][field]
                    self.assertEqual(manifest[rel], compute_url_hash(expected))
                    self.assertEqual((self.gp.data_dir / rel).read_text(encoding="utf-8"), expected)
                self.assertIn(full, failed)

    def test_complete_profile_alone_is_not_a_guide_even_in_relaxed_mode(self):
        detail = profile.parse_cep_profile(_page(), "小刻", CID)
        detail.update(role_comment="档案", faction="阵营", talents=[{"name": "强化", "summary": "说明"}])
        card = self._assemble(detail, {})
        self.assertFalse(adapter._profile_gaps(card))
        self.assertTrue(self.game.block_incomplete_push(card))
        self.assertEqual(self.game.check_guide_readiness(card).missing_fields, ["weapons", "gear", "teams"])
        html = create_jinja_env().get_template("card_endfield.html").render(**card)
        md = sources.build_endfield_kb_markdown(card)
        for word in ("技能加点推荐", "武器与基质推荐", "首选装备与武器词条", "装备套装与词条", "加点优先级"):
            self.assertNotIn(word, html)
            self.assertNotIn(word, md)
        self.assertIn("强化", html)
        self.assertNotIn("PRYDWEN", html)

    def test_mimino_weapon_uses_the_verified_chinese_name(self) -> None:
        p = _prydwen()
        p["weaponRecs"] = [{"Weapon": "Star of Tomorrow", "Dupes": 0}]
        card = self._assemble({}, p)
        self.assertEqual(card["weapons"]["items"][0]["name"], "明日之星")
        self.assertNotIn("english_leak:weapon_name", self.game.evaluate_quality(card))

    def test_bwiki_portrait_requires_matching_name_or_generic_caption_on_identified_page(self) -> None:
        foreign = '<img alt="佩丽卡立绘.png" src="https://patchwiki.biligame.com/images/foreign.png">'
        generic = '<img alt="立绘.png" src="https://example.com/generic.png">'
        named = '<img alt="小刻全身.png" src="https://example.com/kay.png">'
        parse = sources.parse_bwiki_operator_images
        self.assertFalse(parse(foreign, "小刻")["portrait_url"])
        self.assertFalse(parse(foreign.replace("佩丽卡", "小刻姐姐"), "小刻")["portrait_url"])
        self.assertEqual(parse(foreign + generic, "小刻")["portrait_url"], "https://example.com/generic.png")
        self.assertEqual(parse(generic + named, "小刻")["portrait_url"], "https://example.com/kay.png")
        unsigned = {"parse": {"wikitext": {"*": "{{干员\n|职业=先锋\n}}"}, "text": {"*": generic}}}
        with mock.patch.object(sources, "bwiki_get_json", return_value=unsigned):
            self.assertEqual(sources.fetch_bwiki_operator_detail("小刻"), {})
        with mock.patch.object(profile, "http_get_text", side_effect=[_page(), PERSONNEL]):
            merged = self._supplement({"images": parse(generic, "小刻")})
        self.assertFalse(merged["images"].get("portrait_url"))
        self.assertIn(CID, merged["images"]["cep_portrait_url"])

    def test_revision_only_and_incomplete_index_do_not_override_real_rarity(self) -> None:
        revisions = {"小刻": {"pageid": "42"}, "管理员": {"pageid": "1"}}
        with (
            mock.patch.object(sources, "fetch_bwiki_operator_revisions", return_value=revisions),
            mock.patch.object(sources, "fetch_bwiki_operator_index", side_effect=TimeoutError),
        ):
            catalog = sources.fetch_bwiki_catalog()
        self.assertEqual([op["rarity"] for op in catalog], [0, 0])
        html = '<div class="zmd-icon divsort"><a title="小刻"></a></div>'
        self.assertEqual(sources.parse_bwiki_operator_index(html)[0]["rarity"], 0)
        card, _ = sources.assemble_endfield_character(catalog[0], {}, _prydwen(), {}, self.terms)
        self.assertEqual(card["character"]["rarity"], 6)
        unknown, md = sources.assemble_endfield_character(catalog[0], {}, {}, {}, self.terms)
        self.assertEqual(unknown["character"]["rarity"], 0)
        self.assertNotIn("稀有度", md)

    def test_unknown_weapon_never_inherits_operator_rarity_or_matches_guessed_five_star(self) -> None:
        p = _prydwen()
        weapon = self._assemble({}, p)["weapons"]["items"][0]
        self.assertEqual(weapon["rarity"], 0)
        self.assertNotIn("★", weapon["tier"])
        tr = '<tr data-param1="未知"><td></td><td>武器甲</td><td>未知</td><td>单手剑</td>' \
             '<td>敏捷</td><td>暴击率</td><td>其他</td></tr>'
        raw = sources.parse_bwiki_weapons_index(tr)
        self.assertEqual(raw[0]["rarity"], 0)
        raw[0]["rarity"] = 5
        dictionaries = sources.build_endfield_dictionaries([], raw, {}, self.terms)
        fields = {"Type": "Sword", "Stat_1_Type": "Agility", "Stat_2_Type": "Critical Rate"}
        hit = sources._resolve_weapon_zh("Mystery", fields, dictionaries, self.terms)
        self.assertEqual(hit["name"], "Mystery")
        p["global_weapons"] = [{"Name": "Sweet Deal", "Rarity": "4"}]
        known = self._assemble({}, p)["weapons"]["items"][0]
        self.assertEqual(known["rarity"], 4)
        self.assertIn("4★", known["tier"])

    def test_material_totals_require_complete_stages_and_all_four_skills(self) -> None:
        data = profile.parse_cep_profile(_page(), "小刻", CID)
        amounts = data["material_counts"]
        self.assertEqual(amounts["elite_materials"], {"协议圆盘": 10, "折金票": 6400})
        self.assertEqual(amounts["skill_materials"], {"折金票": 4 * sum(range(2, 10))})
        self.assertEqual(amounts["mastery_materials"], {"折金票": 4 * (10 + 11 + 12)})
        self.assertEqual(data["material_rarities"]["协议圆盘"], 3)
        self.assertTrue(data["images"]["item_icons"]["协议圆盘"].endswith("item_disk.avif"))
        costs = _costs()
        costs[2] = costs[1]
        costs[5]["levels"]["materials"][-1] = [["item_missing", 1]]
        invalid = profile.parse_cep_profile(_page(costs), "小刻", CID)["material_counts"]
        self.assertFalse(invalid.get("elite_materials"))
        self.assertFalse(invalid.get("mastery_materials"))
        self.assertEqual(invalid["skill_materials"], amounts["skill_materials"])
        costs[5]["skillId"] = "chr_9999_others_NormalAttack"
        partial = profile.parse_cep_profile(_page(costs), "小刻", CID)["material_counts"]
        self.assertFalse(partial.get("skill_materials"))

    def test_transient_retry_cached_fallback_and_bad_response_cannot_replace_cache(self) -> None:
        with (
            HTTPError("", 503, "", None, None) as unavailable,
            mock.patch.object(profile, "http_get_text", side_effect=[unavailable, _page(), PERSONNEL]),
            mock.patch.object(profile.time, "sleep") as sleep,
        ):
            live = self._supplement({})
            sleep.assert_called_once_with(1.5)
        with (
            HTTPError("", 404, "", None, None) as missing,
            mock.patch.object(profile, "http_get_text", side_effect=missing) as fetch,
            mock.patch.object(profile.time, "sleep") as sleep,
        ):
            self.assertEqual(self._supplement({}), live)
            self.assertEqual(fetch.call_count, 2)
            sleep.assert_not_called()
        with (
            mock.patch.object(profile, "http_get_text", return_value=_page().replace("小刻", "他人")),
            mock.patch.object(profile.time, "sleep"),
        ):
            self.assertEqual(self._supplement({}), live)

    def test_merge_by_slot_and_node_preserves_bwiki_and_never_reuses_other_art(self) -> None:
        bwiki = {
            "name": "小刻", "role_comment": "权威简述", "faction": "罗德岛",
            "skills_by_slot": {"Combo Skill": "原技能", "Ultimate": "终结技"},
            "potentials": [{"node_num": 3, "title": "原三潜", "summary": ""}],
            "images": {"portrait_url": "https://example.com/portrait.png"},
        }
        page = _page().replace(f"item_pic_5_{CID}", "item_pic_5_chr_0001_other")
        with mock.patch.object(profile, "http_get_text", return_value=page) as fetch:
            detail = self._supplement(bwiki)
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual(detail["role_comment"], "权威简述")
        self.assertEqual(detail["images"]["portrait_url"], bwiki["images"]["portrait_url"])
        self.assertEqual(detail["skills_by_slot"]["Combo Skill"], "原技能")
        self.assertEqual(detail["skills_by_slot"]["Ultimate"], "招式2")
        nodes = {p["node_num"]: p for p in detail["potentials"]}
        self.assertEqual(nodes[3]["title"], "原三潜")
        self.assertIn("恢复技力", nodes[3]["summary"])
        self.assertTrue(nodes[3]["image_url"].endswith(f"item_pic_3_{CID}.avif"))
        self.assertFalse(nodes[5]["image_url"])

    def test_real_names_tied_order_distinct_icons_and_fix_missing(self) -> None:
        with mock.patch.object(profile, "http_get_text", side_effect=[_page(), PERSONNEL]):
            detail = self._supplement({})

        def fake_asset(url, dest, **kwargs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(url.encode())
            return True

        with mock.patch.object(sources, "_download_image_png", side_effect=fake_asset):
            card = self._assemble(detail, _prydwen(), game_paths=self.gp)
        ch = card["character"]
        self.assertEqual(ch["faction"], "罗德岛")
        self.assertEqual(card["meta"]["profile_name"], ch["name"])
        self.assertIn("CEP", card["meta"]["profile_sources"])
        self.assertIn("自然附着", ch["role_tags"])
        self.assertNotIn("先锋", ch["role_tags"])
        self.assertIn("队伍伤害", ch["potential_summary"])
        self.assertEqual([p["gain_text"] for p in ch["potentials"]], [f"+{n}.0%" for n in range(1, 6)])
        self.assertIn("（+3.0%）", sources.build_endfield_kb_markdown(card))
        self.assertFalse(any(p["recommended"] for p in ch["potentials"]))
        self.assertEqual([p["node_num"] for p in ch["potentials"] if p["icon_local"]], [1, 3, 5])
        self.assertTrue(all(p["stage_icon_local"] for p in ch["potentials"]))
        for field in ("class_icon_local", "element_icon_local", "weapon_type_icon_local"):
            self.assertTrue(ch[field])
        self.assertEqual(card["skills"]["priority_text"], "连携技 > 终结技 = 战技 > 普通攻击")
        priorities = card["skills"]["priority"]
        self.assertEqual([s["rank"] for s in priorities], [1, 2, 2, 3])
        self.assertEqual([s["name"] for s in priorities], ["招式3", "招式2", "招式0", "招式1"])
        self.assertEqual(len({s["icon_local"] for s in priorities}), 4)
        self.assertTrue(all(not s["level_target"] for s in priorities))
        self.assertIn("0潜", card["weapons"]["items"][0]["tier"])
        self.assertIn("队伍测算 100.0%", card["weapons"]["items"][0]["note"])
        self.assertFalse(self.game.needs_profile_update(card))
        card["gear"]["sets"] = [{"name": "拓荒"}]
        card["teams"]["items"] = [{"name": "主力配队"}]
        jp = self.gp.chars_dir / "小刻.json"
        jp.write_text(json.dumps(card), encoding="utf-8")
        self.assertFalse(adapter.is_endfield_char_missing_data(jp, "test_hash"))
        ch["potentials"][0]["icon_local"] = ""
        self.assertFalse(self.game.needs_profile_update(card))
        priorities[0]["name"] = priorities[0]["slot"]
        self.assertTrue(self.game.needs_profile_update(card))
        jp.write_text(json.dumps(card), encoding="utf-8")
        self.assertTrue(adapter.is_endfield_char_missing_data(jp, "test_hash"))

    def test_missing_profile_has_no_fake_recommendation_and_falls_back_to_prydwen_art(self) -> None:
        p = _prydwen()
        detail = {"images": {"cep_portrait_url": "https://end.canmoe.com/unavailable.avif"}}

        def only_prydwen(url, dest, **kwargs):
            if url != p["character"]["fullImageUrl"]:
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"PNG")
            return True

        with mock.patch.object(sources, "_download_image_png", side_effect=only_prydwen):
            card = self._assemble(detail, p, game_paths=self.gp)
        ch = card["character"]
        self.assertEqual((ch["main_stat"], ch["sub_stat"]), ("力量", "敏捷"))
        self.assertFalse(ch["faction"])
        self.assertFalse(ch["potentials"])
        self.assertFalse(ch["potential_summary"])
        self.assertTrue(self.game.needs_profile_update(card))
        manifest = load_url_manifest(self.gp.assets_dir / ".url_manifest.json")
        self.assertEqual(manifest[ch["portrait_local"]], compute_url_hash(p["character"]["fullImageUrl"]))

    def test_only_selected_gear_and_weapon_contribute_to_displayed_attributes(self) -> None:
        p = _prydwen()
        p["weaponRecs"].append({"Weapon": "Blessing of Lustrous Carmine"})
        p["global_weapons"] = [
            {"Name": "Sweet Deal", "Stat_1_Type": "Strength", "Stat_2_Type": "Nature DMG Bonus"},
            {"Name": "Blessing of Lustrous Carmine", "Stat_2_Type": "Heat DMG Bonus"},
        ]
        p["gearSetRecs"] = [{"Set": "Frontiers", "Gear": "Frontiers Gauntlets"}]
        p["global_gear_pieces"] = [{"Name": "Frontiers Gauntlets", "Stat_3_Type": "Ultimate Gain Efficiency"}]
        card = self._assemble({}, p)
        self.assertEqual(card["gear"]["stat_focus"], ["力量", "自然伤害", "终结技充能效率"])
        self.assertNotIn("灼热", card["weapons"]["essence_guide"])

    def test_sync_marks_incomplete_first_card_and_keeps_existing_profile(self) -> None:
        browser = SimpleNamespace(sync_playwright=mock.MagicMock())
        with (
            mock.patch.dict(sys.modules, {"playwright.sync_api": browser}),
            mock.patch.object(adapter, "fetch_bwiki_catalog", return_value=[{"name": "其他"}]),
            mock.patch.object(adapter, "fetch_bwiki_dictionaries", return_value=([], {})),
            mock.patch.object(adapter, "fetch_prydwen_endfield_slugs", return_value=["kay"]),
            mock.patch.object(adapter, "fetch_prydwen_endfield_character", return_value=_prydwen()),
            mock.patch.object(adapter, "fetch_cep_index", return_value={}),
            mock.patch.object(adapter, "supplement_operator", return_value={}),
            mock.patch.object(sources, "_download_image_png", return_value=False),
            mock.patch.object(adapter, "render_and_commit_character", return_value=(1800, 3000)) as commit,
        ):
            result = self.game.sync_all(chars=["小刻"], data_dir=self.root)
            self.assertEqual(result["updated"], 1)
            card = commit.call_args.args[2]
            self.assertIn("missing_operator_skills", card["meta"]["quality_issues"])
            self.assertTrue(card["meta"]["degraded"])
            self.assertFalse(self.game.check_guide_readiness(card).ready)
            old = {"character": {"name": "小刻", "role_comment": "旧版有效档案"}}
            (self.gp.chars_dir / "小刻.json").write_text(json.dumps(old), encoding="utf-8")
            result = self.game.sync_all(chars=["小刻"], data_dir=self.root, fix_missing=True)
            self.assertEqual(result["failed"], 1)
            self.assertEqual(commit.call_count, 1)

    def test_prydwen_empty_catalog_retry_and_fast_404(self) -> None:
        with (
            mock.patch.object(sources, "http_get_text", side_effect=["", "/arknights-endfield/characters/kay"]),
            mock.patch.object(sources.time, "sleep") as sleep,
        ):
            self.assertEqual(sources.fetch_prydwen_endfield_slugs(), ["kay"])
            sleep.assert_called_once_with(1.5)
        with (
            HTTPError("", 404, "", None, None) as missing,
            mock.patch.object(sources, "http_get_text", side_effect=missing) as fetch,
            self.assertRaises(HTTPError),
        ):
            sources.fetch_prydwen_endfield_character("kay")
        fetch.assert_called_once()
