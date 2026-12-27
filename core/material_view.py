"""个人材料清单只在内存中生成。使用本页已经校验过的本地素材。"""
from __future__ import annotations

from .atlas_view import _local_avatar
from .help_card import load_game_icon_data_uri, render_panel
from .materials import MaterialPlan
from .paths import GameRuntimePaths
from .renderer import create_jinja_env


def material_html(gp: GameRuntimePaths, plan: MaterialPlan) -> str:
    if gp.game_id != plan.query.game_id or plan.query.page > plan.pages:
        raise ValueError("材料清单的游戏或页码无效")
    rows = []
    for item in plan.rows:
        try:
            avatar = _local_avatar(gp.data_dir / item.icon) if item.icon else ""
        except Exception:
            avatar = ""
        rows.append((item, avatar))
    return create_jinja_env().get_template("materials.html").render(
        plan=plan, rows=rows, icon=load_game_icon_data_uri(gp.game_id, plan.game),
    )


def render_materials(gp: GameRuntimePaths, plan: MaterialPlan) -> bytes:
    data = render_panel(material_html(gp, plan))
    if not isinstance(data, bytes):
        raise ValueError("材料清单导出失败")
    return data
