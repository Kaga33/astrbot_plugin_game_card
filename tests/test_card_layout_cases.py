"""跨游戏的卡片边界样例，只用本地模板和临时合成素材。"""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from html import unescape
from unittest.mock import patch

from core import RuntimePaths, get_adapter
from core.games.genshin import adapter as gi
from core.renderer import create_jinja_env


class CardLayoutCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = create_jinja_env()

    def body(self, game, name="测试", **values):
        hero = {"name": name, **values.pop("character", {})}
        page = self.env.get_template(f"card_{game}.html").render(meta={}, character=hero, **values)
        return unescape(page.split("<body>")[-1])

    def test_primary_and_alternative_tiers_require_text(self):
        for game, section in (("nte", "arcs"), ("endfield", "weapons")):
            for absent in ({}, {"tier": None}, {"tier": ""}, {"tier": "   "}):
                with self.subTest(game=game, absent=absent):
                    rows = [{"name": "首选", **absent}, {"name": "次选", **absent}]
                    body = self.body(game, **{section: {"items": rows}})
                    self.assertNotIn('class="weapon-tier"', body)
                    self.assertIn("首选", body)
                    self.assertIn("次选", body)
            rows = [{"name": "甲", "tier": "推荐"}, {"name": "乙", "tier": "备选"}]
            body = self.body(game, **{section: {"items": rows}})
            self.assertEqual(body.count('class="weapon-tier"'), 2)
            self.assertIn(">推荐</span>", body)
            self.assertIn(">备选</span>", body)

    def test_order_and_long_names_retain_the_full_source(self):
        order = " > ".join(f"武器{i}（{100 - i}.52%）" for i in range(12))
        body = self.body("ww", weapons={"items": [{"name": "武器0"}], "order_text": order})
        self.assertIn('class="sec-head weapon-order"', body)
        self.assertIn(order, body)
        self.assertIn('<h1 class="hero-name">知更鸟</h1>', self.body("zzz", "知更鸟"))
        name = "奥菲丝·马格努森&「鬼火」"
        body = self.body("zzz", name)
        self.assertIn('class="hero-name long"', body)
        self.assertIn(f"--name-length: {len(name)}", body)
        self.assertIn(f">{name}</h1>", body)

    def test_long_node_keeps_original_order_and_special_entry(self):
        summary = "很长的说明。" * 200
        nodes = [{"node_num": n, "title": f"第{n}阶", "summary": summary if n == 2 else "短文"}
                 for n in range(1, 7)]
        for game, field in (("genshin", "constellations"), ("hsr", "eidolons")):
            hero = {field: nodes}
            if game == "hsr":
                hero["special_eidolon"] = {"title": "额外说明"}
            body = self.body(game, character=hero)
            self.assertEqual(body.count('class="chain-node extended"'), 1)
            self.assertEqual(body.count(summary), 1)
            offsets = [body.index(n["title"]) for n in nodes]
            self.assertEqual(offsets, sorted(offsets))
            if game == "hsr":
                self.assertGreater(body.index("奇缘星魂"), offsets[-1])

    def test_dense_stat_layout_keeps_every_item(self):
        stats = [{"label": f"条目{i}", "value": "3600+"} for i in range(12)]
        for n in (5, 12):
            body = self.body("nte", skills={"priority_text": "普攻 > 战技"},
                             graduation_stats={"items": stats[:n]})
            self.assertEqual('class="two-col dense-stats"' in body, n == 12)
            self.assertEqual(body.count("3600+"), n)

    def test_wide_portrait_requires_verified_pixels_and_identity(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("genshin")
            gp.ensure_dirs()
            path = gp.assets_dir / "stand.png"
            ch = {"name": "达妮卡", "entry_id": "510525", "avatar_id": "10000147",
                  "portrait_stand_local": path.as_uri()}
            with Image.new("RGBA", (1597, 1014), "#575287") as im:
                im.save(path)
                self.assertFalse(gi._wish_focus(ch, gp))
                with patch.object(gi, "_DANICA_WISH", hashlib.sha256(im.tobytes()).hexdigest()):
                    self.assertTrue(gi._wish_focus(ch, gp))
                    for key in ("name", "entry_id", "avatar_id"):
                        self.assertFalse(gi._wish_focus({**ch, key: "错误"}, gp))
                    im.putpixel((10, 10), (1, 2, 3, 255))
                    im.save(path)
                    self.assertFalse(gi._wish_focus(ch, gp))

    def test_paper_backdrop_is_not_a_cropping_hint(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("genshin")
            gp.ensure_dirs()
            path = gp.assets_dir / "stand.png"
            for fill, light in (("#f4f2ee", True), ("#182433", False), ("#ffffff00", False)):
                with Image.new("RGBA", (128, 96), fill) as im:
                    im.save(path)
                hero = {"name": "样本", "portrait_stand_local": path.as_uri()}
                ctx = get_adapter("genshin").prepare_render_context({"character": hero}, game_paths=gp)
                self.assertEqual(ctx["character"]["light_backdrop"], light)
                self.assertFalse(ctx["character"].get("portrait_focus"))
                body = self.body("genshin", character=ctx["character"])
                self.assertEqual('class="portrait-pane light-backdrop"' in body, light)
                self.assertIn('class="hero-stand-wrap"', body)
