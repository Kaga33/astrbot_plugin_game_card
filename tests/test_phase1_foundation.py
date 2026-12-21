"""Phase 1 多游戏地基与鸣潮无回退迁移离线单元测试（不依赖 AstrBot、不撞网）。"""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path

from core import (
    DEFAULT_GAME_ID,
    MultiGameAliasResolver,
    RuntimePaths,
    apply_char_overrides,
    create_jinja_env,
    discover_adapters,
    get_adapter,
    get_template_hash,
    migrate_legacy_ww_layout,
    resolve_game_id,
)
from core.paths import ROOT_DIR, WEAPON_TYPES_DIR
from core.renderer import load_weapon_type_icon_uri, rewrite_paths_for_render


def _sample_ww_char(complete: bool = True) -> dict:
    return {
        "meta": {
            "game_id": "wuthering_waves",
            "entry_id": "1001",
            "topic_id": "2001",
            "catalog_update_at": "2026-12-01 00:00:00",
            "template_hash": "abc",
            "schema_version": 2,
            "fetched_at": "2026-12-02 18:00:00",
        },
        "character": {
            "name": "长离",
            "en_name": "CHANGLI",
            "title": "共鸣者 · 今州",
            "version": "1.1",
            "rarity": 5,
            "element": "热熔",
            "element_key": "fusion",
            "weapon_type": "迅刀",
            "damage_type": "共鸣技能伤害",
            "role_tags": ["主力输出", "热熔加深"],
            "role_comment": "样本角色简评",
            "portrait_local": "",
            "portrait_stand_local": "",
            "avatar_local": "",
            "camp_icon_local": "",
            "resonance_chains": [
                {
                    "node": f"{i}链",
                    "node_num": i,
                    "title": f"节点{i}",
                    "summary": "示例",
                    "recommended": True,
                    "icon_local": "",
                }
                for i in range(1, 7)
            ],
            "chain_summary": "样本共鸣链说明",
        },
        "weapons": {
            "order_text": "赫奕流明 > 千古洑流",
            "note": "默认按1阶计算",
            "items": [
                {
                    "name": "赫奕流明",
                    "rarity": 5,
                    "tier": "首推武器 · 5★",
                    "atk_90": "587",
                    "main_stat": "暴击伤害 48.6%",
                    "note": "专武效果",
                    "icon_local": "",
                }
            ]
            if complete
            else [],
        },
        "skills": {
            "priority_text": "共鸣回路 > 共鸣技能 > 共鸣解放",
            "priority": [
                {"name": "共鸣回路", "rank": 1, "level_target": "Lv.10", "icon_local": ""}
            ],
            "rotation": "E -> 重击 -> R",
        },
        "graduation_stats": {
            "note": "测试阈值",
            "items": [
                {"label": "共鸣效率阈值", "value": "120%", "sub": "循环顺畅", "highlight": True}
            ],
        },
        "echoes": {
            "sets": [{"name": "熔山裂谷", "pieces": "5件套推荐", "two_pc": "热熔+10%", "five_pc": "热熔+30%", "icon_local": ""}] if complete else [],
            "main_echo": {"name": "燎照之骑", "cost": 4, "tier": "怒涛级", "note": "热熔加成", "icon_local": ""} if complete else {"name": ""},
            "cost_plan": "43311",
            "cost_slots": [4, 3, 3, 1, 1],
            "cost_note": "组合 43311",
            "main_stats": [{"cost": "4C", "stat": "暴击/暴伤"}] if complete else [],
            "sub_stats": ["双暴", "攻击"],
        },
        "teams": {
            "general_note": "适配火队" if complete else "",
            "items": [
                {
                    "name": "长离 · 今汐队",
                    "tag": "推荐配队",
                    "members": [{"name": "长离", "role": "主力输出", "avatar_local": ""}],
                    "note": "合轴输出",
                    "rotation": "E -> Q",
                }
            ]
            if complete
            else [],
        },
        "materials": {
            "ascension_90": [{"name": "贝币", "count": 170000, "rarity": 3, "icon_local": ""}],
            "skill_upgrade": [{"name": "贝币", "count": 1500000, "rarity": 3, "icon_local": ""}],
            "summary_note": "总量参考",
        },
    }


class TestPhase1Foundation(unittest.TestCase):
    def test_zero_astrbot_imports_in_core_and_standalone_entries(self) -> None:
        targets = list((ROOT_DIR / "core").rglob("*.py")) + [
            ROOT_DIR / "cli.py",
            ROOT_DIR / "api_server.py",
            ROOT_DIR / "sync_wiki.py",
        ]
        for py_file in targets:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith("astrbot"),
                            f"{py_file} 不应导入 astrbot: {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(
                        mod.startswith("astrbot"),
                        f"{py_file} 不应从 astrbot 导入: {mod}",
                    )

    def test_logo_assets_and_registry_discovery(self) -> None:
        self.assertTrue((ROOT_DIR / "logo.png").is_file())
        self.assertTrue((ROOT_DIR / "assets" / "logo.png").is_file())

        adapters = discover_adapters(refresh=True)
        game_ids = [a.game_id for a in adapters]
        self.assertIn(DEFAULT_GAME_ID, game_ids)

        for alias in ("鸣潮", "mc", "ww", "wuthering_waves", "WUTHERING_WAVES"):
            self.assertEqual(resolve_game_id(alias, adapters=adapters), "wuthering_waves")

        ww = get_adapter("鸣潮")
        self.assertEqual(ww.template_name, "card_ww.html")

    def test_legacy_migration_idempotent_and_path_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "chars").mkdir()
            (root / "cards").mkdir()
            (root / "kb_docs").mkdir()
            (root / "assets" / "shared").mkdir(parents=True)

            (root / "chars" / "长离.json").write_text('{"ok": true}', encoding="utf-8")
            (root / "cards" / "长离.png").write_bytes(b"png-bytes")
            (root / "kb_docs" / "长离.md").write_text("# 长离", encoding="utf-8")
            (root / "assets" / "shared" / "wpn_1.png").write_bytes(b"icon")

            migrated_first = migrate_legacy_ww_layout(root)
            self.assertTrue(migrated_first)
            self.assertTrue((root / ".migrated_v2").is_file())

            paths = RuntimePaths.from_data_dir(root)
            self.assertEqual((paths.chars_dir / "长离.json").read_text(encoding="utf-8"), '{"ok": true}')
            self.assertEqual((paths.cards_dir / "长离.png").read_bytes(), b"png-bytes")
            self.assertEqual((paths.kb_docs_dir / "长离.md").read_text(encoding="utf-8"), "# 长离")
            self.assertEqual((paths.shared_assets_dir / "wpn_1.png").read_bytes(), b"icon")

            # 第二次调用必须幂等
            migrated_second = migrate_legacy_ww_layout(root)
            self.assertFalse(migrated_second)

            # 验证 rewrite_paths_for_render 支持游戏目录内相对路径解析
            rewritten = rewrite_paths_for_render(
                {"icon_local": "assets/shared/wpn_1.png"},
                base_dir=paths.for_game("wuthering_waves").data_dir,
                fallback_base_dirs=(root,),
            )
            self.assertTrue(rewritten["icon_local"].startswith("file:///"))

    def test_apply_char_overrides_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundled = Path(tmp) / "bundled"
            runtime = Path(tmp) / "runtime"
            (bundled / "wuthering_waves").mkdir(parents=True)
            (runtime / "wuthering_waves").mkdir(parents=True)

            (bundled / "wuthering_waves" / "长离.json").write_text(
                json.dumps({"character": {"role_comment": "内置覆盖"}, "weapons": {"note": "内置备注"}}),
                encoding="utf-8",
            )
            (runtime / "wuthering_waves" / "长离.json").write_text(
                json.dumps({"character": {"role_comment": "用户热修正"}}),
                encoding="utf-8",
            )

            base = _sample_ww_char(complete=True)
            merged = apply_char_overrides(
                base,
                "wuthering_waves",
                "长离",
                runtime_overrides_dir=runtime,
                bundled_overrides_dir=bundled,
            )
            self.assertEqual(merged["character"]["role_comment"], "用户热修正")
            self.assertEqual(merged["weapons"]["note"], "内置备注")
            self.assertEqual(merged["character"]["name"], "长离")
            self.assertEqual(len(merged["meta"]["overrides_applied"]), 2)

    def test_ww_readiness_and_aliases(self) -> None:
        ww = get_adapter("wuthering_waves")
        self.assertTrue(ww.check_guide_readiness(_sample_ww_char(complete=True)).ready)

        incomplete = ww.check_guide_readiness(_sample_ww_char(complete=False))
        self.assertFalse(incomplete.ready)
        self.assertEqual(incomplete.missing_fields, ["weapons", "echoes", "teams"])

        multi_resolver = MultiGameAliasResolver.from_adapters(discover_adapters())
        self.assertEqual(multi_resolver.resolve_name("wuthering_waves", "光主"), "漂泊者-女-衍射")

    def test_ww_template_inheritance_and_visual_rules(self) -> None:
        env = create_jinja_env()
        ctx = _sample_ww_char(complete=True)
        ctx["character"]["weapon_type_icon_uri"] = load_weapon_type_icon_uri("迅刀", WEAPON_TYPES_DIR)
        self.assertTrue(ctx["character"]["weapon_type_icon_uri"].startswith("data:image/png;base64,"))

        html_ww = env.get_template("card_ww.html").render(**ctx)
        html_legacy = env.get_template("card.html").render(**ctx)
        self.assertEqual(html_ww, html_legacy)

        # AGENTS.md 视觉约束：顶部徽章保留星级+属性+武器类型，不展示 damage_type 徽章
        self.assertIn("★★★★★", html_ww)
        self.assertIn("热熔", html_ww)
        self.assertIn("迅刀", html_ww)
        self.assertNotIn("共鸣技能伤害", html_ww)
        self.assertIn("17万", html_ww)
        self.assertIn("150万", html_ww)
        self.assertTrue(get_template_hash())

    def test_ww_portrait_dedup_and_banner_preservation(self) -> None:
        from PIL import Image, ImageDraw

        ww = get_adapter("wuthering_waves")
        env = create_jinja_env()
        with tempfile.TemporaryDirectory() as tmp:
            gp = RuntimePaths.from_data_dir(tmp).for_game("wuthering_waves")
            gp.ensure_dirs()
            banner_path = gp.assets_dir / "chars" / "1001" / "portrait_banner.png"
            stand_path = gp.assets_dir / "chars" / "1001" / "portrait_stand.png"
            banner_path.parent.mkdir(parents=True, exist_ok=True)

            # 1. 独立横版海报 + 透明留白竖版立绘：保留海报不被裁剪，正常渲染背景图
            Image.new("RGBA", (1100, 600), (20, 30, 40, 255)).save(banner_path, format="PNG")
            stand_canvas = Image.new("RGBA", (1000, 1000), (0, 0, 0, 0))
            ImageDraw.Draw(stand_canvas).rectangle([300, 100, 700, 999], fill=(240, 120, 80, 255))
            stand_canvas.save(stand_path, format="PNG")

            ctx1 = _sample_ww_char(complete=True)
            ctx1["character"]["portrait_local"] = banner_path.resolve().as_uri()
            ctx1["character"]["portrait_stand_local"] = stand_path.resolve().as_uri()
            ww.prepare_render_context(ctx1, game_paths=gp)
            self.assertNotIn("show_bg_splash", ctx1["character"])
            with Image.open(banner_path) as bim:
                self.assertEqual(bim.size, (1100, 600))
            html_independent = env.get_template("card_ww.html").render(**ctx1)
            self.assertIn('<img class="hero-bg-splash"', html_independent)

            # 2. 缺失海报回退成同图时：两次 prepare_render_context 均抑制重影，不渲染 hero-bg-splash
            stand_canvas.save(banner_path, format="PNG")
            stand_canvas.save(stand_path, format="PNG")
            for _ in range(2):
                ctx2 = _sample_ww_char(complete=True)
                ctx2["character"]["portrait_local"] = banner_path.resolve().as_uri()
                ctx2["character"]["portrait_stand_local"] = stand_path.resolve().as_uri()
                ww.prepare_render_context(ctx2, game_paths=gp)
                self.assertIs(ctx2["character"].get("show_bg_splash"), False)
                html_same = env.get_template("card_ww.html").render(**ctx2)
                self.assertNotIn('<img class="hero-bg-splash"', html_same)


if __name__ == "__main__":
    unittest.main()
