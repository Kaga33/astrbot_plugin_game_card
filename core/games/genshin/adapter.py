"""《原神》角色卡适配器。"""

import hashlib

from ...paths import GameRuntimePaths
from ...renderer import _resolve_local_asset_path
from ..hoyo import HoyoAdapter
from .guide import fetch_guide
from .profile import parse_profile

# 已核对的祈愿图，按裁去透明留白后的 RGBA 像素识别。重新编码不影响匹配。
_NAHIDA_WISH = "cdfc466f9b61cefbe6ad7305866c91a7b6c42dfb73acb6bedae9941a6cdb424a"
_DANICA_WISH = "0ad133602e258b130f9cdc63ab4a5a48d44bc2355b5fcbfc3386c18e8923d562"


def _wish_focus(ch: dict, gp: GameRuntimePaths) -> dict:
    """只对独立头像无法定位、已复核人物与特效范围的同版祈愿图调整取景。"""
    identity = (ch.get("name"), str(ch.get("entry_id")), str(ch.get("avatar_id")))
    if identity == ("纳西妲", "5111", "10000073"):
        size, digest = (1288, 1022), _NAHIDA_WISH
        focus = {"x": 48.6, "below": 56.4, "height": 615}
    elif identity == ("达妮卡", "510525", "10000147"):
        size, digest = (1597, 1014), _DANICA_WISH
        focus = {"x": 59, "below": 70.5, "height": 435}
    else:
        return {}
    path = _resolve_local_asset_path(ch.get("portrait_stand_local"), (gp.data_dir,))
    if path is None:
        return {}
    try:
        from PIL import Image

        with Image.open(path) as stand:
            if stand.size == size and hashlib.sha256(stand.convert("RGBA").tobytes()).hexdigest() == digest:
                return focus
    except (OSError, ValueError, ImportError):
        pass
    return {}


def _light_backdrop(ch: dict, gp: GameRuntimePaths) -> bool:
    """识别自带浅色纸底的整幅档案图。只柔化边缘，保留原图与完整取景。"""
    path = _resolve_local_asset_path(ch.get("portrait_stand_local"), (gp.data_dir,))
    if path is None:
        return False
    try:
        from PIL import Image

        with Image.open(path) as stand:
            sample = stand.convert("RGBA").resize((6, 6), Image.Resampling.BOX)
        edges = (sample.getpixel((x, y)) for x in (0, 5) for y in (0, 2, 5))
        return all(a >= 240 and min(r, g, b) >= 200 for r, g, b, a in edges)
    except (OSError, ValueError, ImportError):
        return False


class GenshinAdapter(HoyoAdapter):
    game_id = "genshin"
    display_name = "原神"
    aliases = ("ys", "genshin", "gi", "genshinimpact", "Genshin Impact")
    template_name = "card_genshin.html"
    icon_filename = "genshin.png"
    default_theme_rgb = "102, 214, 195"
    parse_profile = staticmethod(parse_profile)
    fetch_guide = staticmethod(fetch_guide)

    def prepare_render_context(self, render_ctx: dict, *, game_paths: GameRuntimePaths | None = None) -> dict:
        ctx = super().prepare_render_context(render_ctx, game_paths=game_paths)
        ch = ctx["character"]
        focus = _wish_focus(ch, game_paths) if game_paths else {}
        # 人工核实的图沿用原始明暗。自动取景放大时只压暗贴近档案栏和顶部的特效。
        ch["soften_edges"] = bool(ch.get("portrait_focus") and not focus)
        if focus:
            ch["portrait_focus"] = focus
        ch["light_backdrop"] = bool(game_paths and not ch.get("portrait_focus") and _light_backdrop(ch, game_paths))
        return ctx
