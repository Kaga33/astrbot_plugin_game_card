"""《原神》角色卡适配器。"""

import hashlib

from ...paths import GameRuntimePaths
from ...renderer import _resolve_local_asset_path
from ..hoyo import HoyoAdapter
from .guide import fetch_guide
from .profile import parse_profile

# 已核对的祈愿图，按裁去透明留白后的 RGBA 像素识别。重新编码不影响匹配。
_NAHIDA_WISH = "cdfc466f9b61cefbe6ad7305866c91a7b6c42dfb73acb6bedae9941a6cdb424a"


def _wish_focus(ch: dict, gp: GameRuntimePaths) -> dict:
    """穹顶占据大半画幅，独立绘制的正面头像无法定位。只对核实过的这一版立绘取景。"""
    if (ch.get("name"), str(ch.get("entry_id")), str(ch.get("avatar_id"))) != ("纳西妲", "5111", "10000073"):
        return {}
    path = _resolve_local_asset_path(ch.get("portrait_stand_local"), (gp.data_dir,))
    if path is None:
        return {}
    try:
        from PIL import Image

        with Image.open(path) as stand:
            if stand.size == (1288, 1022) and hashlib.sha256(stand.convert("RGBA").tobytes()).hexdigest() == _NAHIDA_WISH:
                return {"x": 48.6, "below": 56.4, "height": 615}
    except (OSError, ValueError, ImportError):
        pass
    return {}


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
        if game_paths and (focus := _wish_focus(ch, game_paths)):
            ch["portrait_focus"] = focus
        return ctx
