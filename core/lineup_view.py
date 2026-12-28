"""可选的个人配队图。只读取已绑定的本地头像，输出内存 PNG。"""
from __future__ import annotations

import re

from .aliases import safe_filename
from .atlas_view import _local_avatar
from .help_card import load_game_icon_data_uri, render_panel
from .lineups import Plan
from .paths import GameRuntimePaths
from .renderer import create_jinja_env


def _avatar(gp: GameRuntimePaths, member: str, raw: str) -> str:
    name = safe_filename(member)
    path = raw.replace("\\", "/")
    if gp.game_id == "wuthering_waves":
        if not re.fullmatch(r"assets/shared/mate_[a-f0-9]{12}\.(?:png|webp|jpg|jpeg)", path):
            return ""
    elif not name or path != f"assets/chars/{name}/avatar.png":
        return ""
    try:
        return _local_avatar(gp.data_dir / path)
    except Exception:
        return ""


def lineup_html(gp: GameRuntimePaths, result: Plan) -> str:
    groups = []
    images = {}
    for row, missing in result.choices:
        cards = []
        for i, name in enumerate(row.members):
            key = name, row.avatars[i] if row.avatars else ""
            if key not in images:
                images[key] = _avatar(gp, *key)
            cards.append(dict(name=name, role=row.roles[i] if row.roles else "",
                              missing=name in missing, avatar=images[key]))
        groups.append(dict(team=row, members=cards, missing=missing))
    icon = load_game_icon_data_uri(gp.game_id, result.game)
    return create_jinja_env().get_template("lineups.html").render(result=result, groups=groups, icon=icon)


def render_lineups(gp: GameRuntimePaths, result: Plan) -> bytes:
    image = render_panel(lineup_html(gp, result))
    if not isinstance(image, bytes):
        raise ValueError("配队图导出失败")
    return image
