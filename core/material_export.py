"""CLI 与 HTTP 共用的本地材料查询。只导出角色需求，禁止导出个人数据或运行目录。"""
from __future__ import annotations

from .aliases import MultiGameAliasResolver
from .materials import (
    MaterialError,
    MaterialNotFound,
    MaterialPlan,
    MaterialQuery,
    read_plan,
    resolve_query,
    select,
)
from .paths import RuntimePaths


class MaterialChanged(MaterialError):
    """查询期间资料或开放状态变化。"""


class MaterialUnavailable(MaterialError):
    """请求有效，但现有档案不足以核算。"""


def local_plan(query: MaterialQuery, adapter, paths: RuntimePaths) -> MaterialPlan:
    gid = adapter.game_id
    if query.game_id != gid or query.picture or query.deficit or query.page != 1:
        raise MaterialError("只支持单款游戏的完整材料需求。")
    select(query)
    resolver = MultiGameAliasResolver.from_adapters([adapter], runtime_paths=paths)
    target = resolve_query(query, resolver, paths, [gid], {gid: adapter.display_name})
    try:
        plan, sheet = read_plan(target, adapter, paths)
    except MaterialNotFound:
        raise
    except MaterialError as exc:
        raise MaterialUnavailable(str(exc)) from exc
    if not sheet.current(adapter, paths):
        raise MaterialChanged("材料清单已变动，请重新查询。")
    return plan


def plan_payload(plan: MaterialPlan) -> dict:
    """显式列出对外字段。数量缺失用 null，有下限时保留已知值并标记 partial。"""
    q = plan.query
    selection = select(q)
    members = []
    for i, name in enumerate(q.names):
        span = q.individual[i] if q.individual else q.interval
        members.append({"name": name, "range": list(span) if span else None})
    items = []
    for row in plan.items:
        parts = [
            {"name": c.owner, "purpose": c.purpose, "need": c.need or None,
             "partial": c.partial, "estimated": c.estimated}
            for c in row.contributions
        ]
        items.append({"name": row.name, "need": row.need or None, "partial": row.partial,
                      "estimated": any(c.estimated for c in row.contributions), "contributions": parts})
    return {
        "format": 1, "game_id": q.game_id, "display_name": plan.game,
        "members": members, "group": selection.groups[0].title if len(selection.groups) == 1 else None,
        "slot": selection.slot or None, "label": plan.label, "note": plan.note,
        "warnings": list(plan.warnings), "items": items,
    }
