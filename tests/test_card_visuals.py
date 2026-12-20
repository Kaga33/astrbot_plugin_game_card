"""所有角色卡通用的离线视觉约束。只用合成的缩略图和内存资料。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core import discover_adapters
from core.portrait import portrait_focus
from core.renderer import (
    create_jinja_env, get_template_hash, prepare_portrait_assets_for_render,
)


class TestCardVisuals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = create_jinja_env()
        cls.parts = cls.env.get_template("base.html").module

    def test_all_adapters_have_a_renderable_template_and_fingerprint(self):
        for game in discover_adapters():
            with self.subTest(game=game.game_id):
                template = self.env.get_template(game.template_name)
                self.assertEqual(template.name, game.get_template_path().name)
                self.assertTrue(get_template_hash(game.get_template_path()))

    def test_skill_slots_no_duplicate_rank_or_dummy_level(self):
        html = self.parts.skill_panel({"priority": [
            {"slot": "连携技", "name": "连携技", "rank": 1},
            {"slot": "普通攻击", "name": "普通攻击：燎原", "rank": 2, "icon_local": "basic.png"},
            {"slot": "变轨技能", "name": "绯影闪", "rank": 2, "icon_local": "skill.png"},
            {"slot": "援护技", "name": ""},
        ]})
        self.assertEqual(html.count("#1"), 1)
        self.assertEqual(html.count("#2"), 2)
        self.assertEqual(html.count('class="skill-item top"'), 3)
        self.assertEqual(html.count("连携技"), 1)
        self.assertEqual(html.count('class="skill-icon"'), 2)
        self.assertIn("燎原", html)
        for text in ("普通攻击：", "Lv.", "推荐：", "#None", 'src=""'):
            self.assertNotIn(text, html)

    def test_material_layout_adapts_without_making_up_rarity_or_count(self):
        self.assertFalse(self.parts.material_group([], "空组").strip())
        for size, columns in ((4, 6), (7, 7), (8, 8), (10, 6), (14, 7), (18, 8)):
            items = [{"name": "已核实材料", "count": 0} for _ in range(size)]
            items[0].update(count=126100, icon_local="sample.png")
            html = self.parts.material_group(items, "技能")
            self.assertIn(f"repeat({columns},", html)
            self.assertIn("×12.61万", html)
            self.assertIn('class="bag-box r0 no-icon"', html)
            self.assertEqual(html.count("<img "), 1)
            self.assertNotIn("×0", html)

    def _body(self, game, character, **extra):
        ctx = {
            "character": {"name": "示例", "rarity": 0, **character},
            "weapons": {"items": []}, "arcs": {"items": []}, "teams": {"items": []},
            "graduation_stats": {"items": []}, "skills": {}, "gear": {},
            "cartridges": {}, "meta": {}, "materials": {}, **extra,
        }
        return self.env.get_template(f"card_{game}.html").render(**ctx).split("<body>")[-1]

    def test_endfield_scene_and_stage_have_different_meanings(self):
        nodes = [{
            "node_num": i, "node": f"{i}潜", "title": f"天赋{i}", "summary": "技能强化",
            "stage_icon_local": f"stage{i}.png", "icon_local": f"art{i}.png" if i % 2 else "",
            "gain_text": f"+{i}.5%",
        } for i in range(1, 6)]
        html = self._body("endfield", {"potentials": nodes})
        self.assertIn("潜能插画", html)
        self.assertEqual(html.count('class="potential-scene"'), 3)
        self.assertEqual(html.count('class="stage-mark"'), 5)
        for i in range(1, 6):
            self.assertIn(f"stage{i}.png", html)
            self.assertIn(f"+{i}.5%", html)
        self.assertNotIn("推荐", html)

    def test_nte_awakening_resonance_and_material_groups(self):
        ch = {
            "awakenings": [{"node": f"{i}觉", "title": "天赋", "icon_local": f"a{i}.png"}
                           for i in range(1, 7)],
            "resonances": [{"node": f"{i}觉共鸣", "title": f"共鸣{i}", "summary": "能力提升",
                            "icon_local": "shared.png"} for i in (3, 6)],
        }
        html = self._body("nte", ch, materials={
            "ascension": [{"name": "素材甲", "count": 12}],
            "skill_upgrade": [{"name": "素材乙", "count": 60}],
        }, graduation_stats={"items": [{"label": "攻击力", "sub": "80 级基础面板", "value": "300"}]})
        self.assertEqual(html.count('class="chain-node-icon"'), 8)
        self.assertEqual(html.count('src="a'), 6)
        self.assertEqual(html.count('src="shared.png"'), 2)
        self.assertEqual(html.count('class="mat-group"'), 2)
        self.assertIn("基础面板参考", html)
        self.assertNotIn("毕业参考面板", html)

    def test_incomplete_cards_collapse_missing_sections(self):
        for game in ("nte", "endfield"):
            html = self._body(game, {"potentials": [{"node_num": 1, "title": "潜能 1"}]})
            for dummy in ("0★", "潜能 1", "暂无", "攻略收集中", 'src=""', 'class="section"'):
                self.assertNotIn(dummy, html)

    def test_unique_avatar_match_only_and_no_duplicate_splash(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            face = Image.new("RGB", (40, 40), "black")
            for i, color in enumerate(("red", "green", "yellow", "blue")):
                x, y = i % 2 * 20, i // 2 * 20
                face.paste(color, (x, y, x + 20, y + 20))
            avatar, stand, bg = (root / n for n in ("avatar.png", "stand.png", "bg.png"))
            face.save(avatar)
            sprite = Image.new("RGBA", (120, 120), "#191d2b")
            sprite.paste(face, (16, 12))
            sprite.save(stand)
            sprite.save(bg)
            ch = {"portrait_local": str(stand), "avatar_local": str(avatar),
                  "portrait_bg_local": str(bg), "show_bg_splash": True}
            prepare_portrait_assets_for_render({"character": ch}, [root])
            self.assertFalse(ch["show_bg_splash"])
            self.assertAlmostEqual(ch["portrait_focus"]["x"], 30, delta=5)
            sprite.paste(face, (64, 12))
            sprite.save(stand)
            self.assertEqual(portrait_focus(stand, avatar), {})
            Image.new("RGB", (80, 80), "grey").save(avatar)
            self.assertEqual(portrait_focus(stand, avatar), {})
