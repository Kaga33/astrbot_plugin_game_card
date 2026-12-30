"""《崩坏：星穹铁道》角色卡适配器。"""

from ..hoyo import HoyoAdapter
from .guide import fetch_guide
from .profile import parse_profile


class HsrAdapter(HoyoAdapter):
    game_id = "hsr"
    display_name = "崩坏：星穹铁道"
    aliases = ("星铁", "崩铁", "星穹铁道", "hsr", "崩坏星穹铁道", "崩坏:星穹铁道", "铁道", "sr", "bhxqtd", "Honkai Star Rail")
    template_name = "card_hsr.html"
    icon_filename = "hsr.png"
    default_theme_rgb = "151, 167, 255"
    parse_profile = staticmethod(parse_profile)
    fetch_guide = staticmethod(fetch_guide)
