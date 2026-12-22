"""鸣潮详情、专题、图片与旧资料的离线回归。"""

import io
import json
import tempfile
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.dict_cache import card_regressions, compute_url_hash, load_url_manifest
from core.games.wuthering_waves import WutheringWavesAdapter, parser
from core.paths import GameRuntimePaths
from core.renderer import create_jinja_env, get_template_hash


def _detail(name="长离", eid=1):
    rows = "".join(f"<tr><td>节点{i}</td><td>效果{i}</td></tr>" for i in range(1, 7))
    return {
        "name": name, "id": eid,
        "content": {"modules": [{"components": [
            {"type": "role-component", "role": {"name": name, "info": [{"text": "武器：迅刀"}]}},
            {"title": "共鸣链", "content": rows},
            {"title": "技能介绍", "tabs": [{"title": "共鸣技能", "content": None}]},
        ]}]},
    }


def _topic():
    return {"entryId": 2, "name": "【鸣潮WIKI】长离角色攻略", "content": {"modules": [
        {"title": "武器推荐", "components": [{"content": (
            '<tr><td><a href="https://wiki.kurobbs.com/mc/item/3">赫奕流明</a></td></tr>'
        )}]},
        {"title": "声骸套装推荐", "components": [{"tabs": [
            {"content": None}, {"title": "熔山裂谷", "content": "五件套：效果:生效"},
        ]}]},
        {"title": "编队", "components": [{"tabs": [{}, {"title": "长离"}, {"title": "长离+今汐"}]}]},
        {"title": "养成", "components": [{"title": "角色养成", "content":
            "<tr><td>加点推荐</td><td>共鸣技能=共鸣回路＞常态攻击</td></tr>"}]},
    ]}}


class TestWWReliability(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ww = WutheringWavesAdapter()
        self.gp = GameRuntimePaths.from_root(Path(tmp.name), self.ww.game_id)
        self.gp.ensure_dirs()

    def parse(self, detail, topic=None):
        cache = {"1": detail, "2": topic, "3": {"name": "赫奕流明", "id": 3}}
        with patch.object(parser, "find_topic_id", return_value="2" if topic is not None else None), \
             patch.object(parser, "fetch_api_on_goto", return_value={}):
            return parser.parse_character_bundle(
                None, None, {"entryId": 1, "name": "长离"}, {}, {}, {"今汐": {}}, {}, cache, "old",
                runtime_paths=self.gp,
            )[0]

    def complete(self):
        data = self.parse(_detail(), _topic())
        data["materials"].update(ascension_90=[{"name": "贝币"}], skill_upgrade=[{"name": "贝币"}])
        data["meta"]["guide_pending"] = False
        return data

    def test_stray_response_and_empty_payload_do_not_poison_cache(self):
        cache = {}
        wrong = {"data": _detail("今汐", 10)}
        right = {"data": _detail()}
        with patch.object(parser, "fetch_api_on_goto", side_effect=[
            {"getEntryDetail": [wrong, {"code": 503, **right}, {"data": {}}]},
            {"getEntryDetail": [wrong, right]},
        ]) as fetch:
            self.assertFalse(parser.fetch_entry_cached(None, "1", cache))
            self.assertNotIn("1", cache)
            self.assertEqual(parser.fetch_entry_cached(None, "1", cache)["name"], "长离")
            self.assertEqual(parser.fetch_entry_cached(None, "1", cache)["name"], "长离")
            self.assertEqual(fetch.call_count, 2)

    def test_missing_detail_wrong_id_form_or_topic_fails_before_download(self):
        with patch.object(parser, "download_char_asset") as download:
            for detail in [{}, _detail(eid=12), _detail("长离2"), _detail("今汐")]:
                with self.subTest(detail=detail.get("name")), self.assertRaises(ValueError):
                    self.parse(detail)
            bad_topic = _topic()
            bad_topic["name"] = "长离2角色攻略"
            with self.assertRaises(ValueError):
                self.parse(_detail(), bad_topic)
            download.assert_not_called()

    def test_profile_only_does_not_invent_guide(self):
        data = self.parse(_detail())
        self.assertEqual(data["meta"]["profile_name"], "长离")
        self.assertTrue(data["meta"]["guide_pending"])
        self.assertTrue(self.ww.block_incomplete_push(data))
        self.assertEqual(data["character"]["rarity"], 0)
        self.assertFalse(data["character"]["element"])
        self.assertFalse(data["skills"]["priority_text"])
        self.assertEqual([s["rank"] for s in data["skills"]["priority"]], [None])
        self.assertFalse(data["skills"]["priority"][0]["level_target"])
        self.assertFalse(data["echoes"]["cost_plan"])
        self.assertFalse(data["graduation_stats"]["items"])
        self.assertFalse(any(n["recommended"] for n in data["character"]["resonance_chains"]))

    def test_profile_knowledge_base_omits_empty_labels(self):
        with patch.object(parser, "find_topic_id", return_value=None):
            _, md = parser.parse_character_bundle(
                None, None, {"entryId": 1, "name": "长离"}, {}, {}, {}, {}, {"1": _detail()}, "old",
                runtime_paths=self.gp,
            )
        self.assertIn("攻略待补", md)
        self.assertNotIn("**定位标签**", md)
        self.assertFalse(any(line.strip().endswith("**：") for line in md.splitlines()))

    def test_topic_ties_real_names_and_ambiguous_stars(self):
        data = self.complete()
        self.assertTrue(self.ww.check_guide_readiness(data).ready)
        self.assertFalse(self.ww.needs_profile_update(data))
        self.assertEqual([s["rank"] for s in data["skills"]["priority"]], [1, 1, 2])
        self.assertEqual(data["weapons"]["items"][0]["rarity"], 0)
        self.assertEqual(data["echoes"]["sets"][0]["five_pc"], "效果:生效")
        self.assertEqual(len(data["teams"]["items"]), 1)
        self.assertEqual(data["teams"]["items"][0]["members"][1]["role"], "")

    def test_chain_loss_blocks_commit_and_push_even_when_template_current(self):
        old = self.complete()
        new = deepcopy(old)
        new["meta"]["template_hash"] = get_template_hash(self.ww.get_template_path())
        new["character"]["resonance_chains"].pop()
        self.assertTrue(self.ww.needs_profile_update(new))
        self.assertFalse(self.ww.check_guide_readiness(new).ready)
        self.assertTrue(self.ww.block_incomplete_push(new))
        self.assertIn("coverage_lost:text:resonance_chains", card_regressions(old, new))

    def test_legacy_defaults_not_evidence_and_no_data_mutation(self):
        data = self.complete()
        data["meta"].pop("ww_source_revision")
        self.assertFalse(self.ww.needs_profile_update(data))
        data["character"]["chain_summary"] = "0链核心机制完整。"
        data["character"]["resonance_chains"][0]["recommended"] = True
        data["skills"]["priority_text"] = "固有技能 > 共鸣回路 > 共鸣解放 > 共鸣技能 > 变奏技能 > 常态攻击"
        data["echoes"]["cost_note"] = "毕业：43311"
        data["echoes"]["cost_plan"] = "43311"
        data["graduation_stats"]["items"] = [{"label": "双暴 / 词条重心", "value": "双暴优先"}]
        self.assertTrue(self.ww.needs_profile_update(data))
        before = deepcopy(data)
        view = parser.verified_legacy_view(data)
        self.assertFalse(view["character"]["chain_summary"])
        self.assertFalse(view["character"]["resonance_chains"][0]["recommended"])
        self.assertFalse(view["skills"]["priority_text"])
        self.assertFalse(view["echoes"]["cost_plan"])
        self.assertFalse(view["graduation_stats"]["items"])
        self.assertEqual(data, before)
        fixed = self.complete()
        self.assertEqual(card_regressions(data, fixed), [])
        fixed["meta"]["overrides_applied"] = ["长离.json"]
        fixed["character"]["resonance_chains"][0]["recommended"] = True
        self.assertTrue(parser.verified_legacy_view(fixed)["character"]["resonance_chains"][0]["recommended"])

    def test_already_redrawn_legacy_claims_ignore_old_check_but_not_valid_records(self):
        data = self.complete()
        data["meta"].pop("ww_source_revision")
        data["meta"].update(
            template_hash=get_template_hash(self.ww.get_template_path()), profile_checked_at=int(time.time()),
        )
        path = self.gp.chars_dir / "长离.json"
        png = self.gp.cards_dir / "长离.png"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(self.ww.cached_card_state(self.gp, png).repair_on_query)
        data["character"]["chain_summary"] = "0链核心机制完整。"
        path.write_text(json.dumps(data), encoding="utf-8")
        state = self.ww.cached_card_state(self.gp, png)
        self.assertFalse(state.needs_render)
        self.assertTrue(state.review_recommendations and state.repair_on_query)
        data["character"]["chain_summary"] = ""
        data["character"]["rarity"] = 5
        data["meta"]["source_detail_url"] = "https://wiki.kurobbs.com/mc/item/1"
        self.assertTrue(self.ww.needs_recommendation_review(data))
        self.assertEqual(parser.verified_legacy_view(data)["character"]["rarity"], 0)
        data["meta"]["ww_source_revision"] = parser.WW_SOURCE_REVISION
        self.assertFalse(self.ww.needs_recommendation_review(data))
        self.assertEqual(parser.verified_legacy_view(data)["character"]["rarity"], 5)

    def test_incremental_wrong_file_identity_syncs_only_target_and_renders_offline(self):
        data = self.complete()
        meta = data["meta"]
        meta["template_hash"] = get_template_hash(self.ww.get_template_path())
        wrong = deepcopy(data)
        wrong["character"]["name"] = wrong["meta"]["profile_name"] = "今汐"
        (self.gp.chars_dir / "长离.json").write_text(json.dumps(wrong), encoding="utf-8")
        (self.gp.cards_dir / "长离.png").write_bytes(b"old")
        (self.gp.kb_docs_dir / "长离.md").write_text("old", encoding="utf-8")
        self.gp.overrides_dir.mkdir(parents=True, exist_ok=True)
        (self.gp.overrides_dir / "长离.json").write_text(
            json.dumps({"character": {"role_comment": "人工修订"}}), encoding="utf-8",
        )
        prefix = "core.games.wuthering_waves.adapter."
        with patch("playwright.sync_api.sync_playwright") as pw, \
             patch(prefix + "fetch_api_on_goto", return_value={}), \
             patch(prefix + "fetch_catalogue_records", side_effect=[
                 [{"name": "长离", "entryId": 1}, {"name": "今汐", "entryId": 9}], [],
             ]), patch(prefix + "parse_character_bundle", return_value=(data, "kb")) as parse, \
             patch(prefix + "render_and_commit_character", return_value=(1800, 3000)) as commit:
            result = self.ww.sync_all(chars=["长离"], data_dir=self.gp.root_data_dir)
            self.assertEqual(result, {"total": 1, "updated": 1, "skipped": 0, "failed": 0})
            parse.assert_called_once()
            self.assertEqual(commit.call_args.args[2]["character"]["role_comment"], "人工修订")
            browser = pw.return_value.__enter__.return_value.chromium.launch.return_value
            self.assertTrue(browser.new_page.call_args.kwargs["offline"])
            self.assertFalse(browser.new_context.call_args.kwargs.get("offline"))

    def test_repair_checks_filename_and_schema_but_not_just_template(self):
        path = self.gp.chars_dir / "长离.json"
        data = self.complete()
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(parser.is_char_missing_data(path, "new-template"))
        data["character"]["name"] = "今汐"
        data["meta"]["profile_name"] = "今汐"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(parser.is_char_missing_data(path, "old"))
        data = self.complete()
        data["meta"]["schema_version"] = 1
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(parser.is_char_missing_data(path, "old"))

    def test_navigation_failure_detaches_listener(self):
        page = MagicMock()
        page.goto.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            parser.fetch_api_on_goto(page, "page", ("getEntryDetail",))
        self.assertEqual(page.on.call_args, page.remove_listener.call_args)

    def test_catalogue_checks_code_and_missing_later_page(self):
        def response(page, *, code=200):
            response = MagicMock(ok=True)
            rows = [{"name": f"角色{page}", "entryId": page}] if page else []
            response.json.return_value = {"code": code, "data": {"results": {"total": 2, "records": rows}}}
            return response

        for code in (200, 503):
            with self.subTest(code=code), self.assertRaises(RuntimeError):
                parser.catalogue_page(response(0 if code == 200 else 1, code=code).json())
        page = MagicMock()
        page.context.request.post.side_effect = [response(1), response(2)]
        self.assertEqual([r["entryId"] for r in parser.fetch_catalogue_records(page, 1099, 1106)], [1, 2])
        self.assertIn("page=2", page.context.request.post.call_args.kwargs["data"])
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.side_effect = [
                json.dumps(response(i).json()).encode() for i in (1, 0)
            ]
            with self.assertRaises(RuntimeError):
                self.ww.probe_catalog()

    def test_actual_catalogue_page_size_and_official_weapon_links(self):
        # 正式目录请求 limit=100，服务端可按 size=1000 一页返回全部 125 行。
        rows = [{"entryId": i, "name": f"武器{i}"} for i in range(1, 124)]
        for i, name in enumerate(("悲喜剧", "不灭航路"), 124):
            url = f"https://wiki.kurobbs.com/mc/item/{i}"
            rows.append({"id": 9000 + i, "entryId": None, "name": name, "content": {
                "title": name, "linkType": 2, "linkUrl": url,
                "linkConfig": {"linkType": 2, "linkUrl": url, "entryId": ""},
            }})
        page = MagicMock()
        payload = {"code": 200, "data": {"results": {
            "total": 125, "current": 1, "size": 1000, "pages": 1, "records": rows,
        }}}
        page.context.request.post.return_value.json.return_value = payload
        records = parser.fetch_catalogue_records(page, 1099, 1106)
        self.assertEqual([str(r["entryId"]) for r in records], [str(i) for i in range(1, 126)])
        self.assertIsNone(rows[-1]["entryId"])
        self.assertEqual(page.context.request.post.call_count, 1)
        for key, value in (("title", "其他武器"), ("linkType", 1), ("linkUrl", "https://example.org/mc/item/125")):
            altered = deepcopy(rows[-1])
            altered["content"][key] = value
            if key == "linkUrl":
                altered["content"]["linkConfig"][key] = value
            with self.assertRaises(RuntimeError):
                parser._catalogue_item(altered)
        for field, value in (("size", 100), ("current", 2), ("pages", 2), ("records", rows[:-1])):
            altered = deepcopy(payload)
            altered["data"]["results"][field] = value
            with self.assertRaises(RuntimeError):
                parser.catalogue_page(altered, expected_page=1)

    def test_linked_weapon_requires_matching_detail_and_category(self):
        row = {"name": "悲喜剧", "entryId": "3", "_linked_item": True}
        detail = {"id": "3", "name": "悲喜剧", "orgFullName": "武器组 > 武器"}
        self.assertEqual(parser._weapon_detail(None, "3", row, {"3": detail}), detail)
        with patch.object(parser, "fetch_api_on_goto", return_value={}):
            for change in ({"name": "不灭航路"}, {"id": "4"}, {"orgFullName": "武器组 > 武器材料"}, {"orgFullName": ""}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    parser._weapon_detail(None, "3", row, {"3": {**detail, **change}})

    def test_live_style_role_title_must_agree_with_both_detail_and_topic(self):
        detail = _detail()
        role = detail["content"]["modules"][0]["components"][0]["role"]
        role["title"] = role.pop("name")
        topic = _topic()
        topic["name"] = "角色攻略-长离"
        topic["content"]["modules"].insert(0, {"components": [
            {"type": "role-component", "role": {"title": "长离"}},
        ]})
        self.parse(detail, topic)
        role["title"] = "长离2"
        with self.assertRaises(ValueError):
            self.parse(detail, topic)
        role["title"] = "长离"
        topic["content"]["modules"][0]["components"][0]["role"]["title"] = "今汐"
        with self.assertRaises(ValueError):
            self.parse(detail, topic)

    def test_bad_image_preserves_old_file_and_retryable_fingerprint(self):
        from PIL import Image

        target = self.gp.assets_dir / "portrait_stand.png"
        Image.new("RGB", (30, 30), "green").save(target)
        old = target.read_bytes()
        manifest = self.gp.assets_dir / ".url_manifest.json"
        url = "https://example.org/image.png"
        context = MagicMock()
        resp = context.request.get.return_value
        for status in (404, 200):
            resp.ok = status == 200
            resp.status = status
            resp.body.return_value = b"<html>bad</html>"
            self.assertEqual(parser.download_image(context, url, target, data_dir=self.gp.data_dir)[1], (30, 30))
            self.assertEqual(target.read_bytes(), old)
            self.assertNotIn("assets/portrait_stand.png", load_url_manifest(manifest))
        buf = io.BytesIO()
        Image.new("RGB", (32, 33), "blue").save(buf, "PNG")
        resp.body.return_value = buf.getvalue()
        self.assertEqual(parser.download_image(context, url, target, data_dir=self.gp.data_dir)[1], (32, 33))
        self.assertEqual(load_url_manifest(manifest)["assets/portrait_stand.png"], compute_url_hash(url))
        resp.body.return_value = b"corrupt"
        self.assertEqual(parser.download_image(context, url + "?v=2", target, data_dir=self.gp.data_dir)[1], (32, 33))
        self.assertEqual(load_url_manifest(manifest)["assets/portrait_stand.png"], compute_url_hash(url))
        self.assertFalse(parser.download_image(context, url, self.gp.root_data_dir / "x.png", data_dir=self.gp.data_dir)[0])
        self.assertEqual(context.request.get.call_count, 4)

    def test_webp_trimmed_at_download(self):
        from PIL import Image, ImageDraw

        target = self.gp.assets_dir / "portrait_stand.webp"
        im = Image.new("RGBA", (100, 100))
        ImageDraw.Draw(im).rectangle([40, 20, 59, 79], fill="red")
        buf = io.BytesIO()
        im.save(buf, "WEBP", lossless=True)
        context = MagicMock()
        context.request.get.return_value.body.return_value = buf.getvalue()
        self.assertEqual(parser.download_image(
            context, "https://example.org/art.webp", target, data_dir=self.gp.data_dir,
        )[1], (24, 64))
        with Image.open(target) as art:
            self.assertEqual(art.format, "WEBP")

    def test_minimal_template_single_portrait_and_empty_maps(self):
        tpl = create_jinja_env().get_template("card_ww.html")
        ch = {"name": "长离", "portrait_local": "portrait.webp", "rarity": None}
        for stand in ("", "portrait.webp"):
            ch["portrait_stand_local"] = stand
            text = tpl.render(character=ch, weapons={}, teams={}, graduation_stats={}, echoes={}, materials={})
            self.assertEqual(text.count('class="hero-stand"'), 1)
            self.assertNotIn('class="hero-bg-splash"', text)
            self.assertNotIn("武器推荐", text)
            self.assertNotIn("推荐配队方案", text)
            self.assertNotIn("毕业参考面板", text)
            self.assertNotIn("★", text)
