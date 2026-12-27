"""材料查询、短时翻页和个人库存。仅与入口交换文本或内存中的图片结果。"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace

from .aliases import MultiGameAliasResolver, normalize_key
from .choices import CHOICE_TTL, Choice, Menu, Menus, Scope
from .inventory import InventoryStore, inventory_text, parse_updates
from .materials import (
    MaterialAmbiguity, MaterialError, MaterialMenu, MaterialPlan, MaterialQuery, parse_query,
    read_plan, resolve_query,
)
from .paths import GameRuntimePaths, RuntimePaths
from .registry import resolve_game_id
from .team_materials import TeamMaterials

_PAGE = {"上一页": -1, "下一页": 1, "刷新": 0}
_EXPIRED = "材料清单未打开或已过期，请重新查询，例如 /card 材料 异环 妮夏。"
_CHANGED = "材料清单已变动，请重新查询。"
_SCOPE = "无法确认当前会话和发送者，未读取或修改库存。"


def _follow_up(menu: Menu, action: str, args: str) -> MaterialQuery:
    query = menu.materials.query
    if action in _PAGE:
        if args:
            raise MaterialError(f"请直接发送 /card {action}。")
        number = query.page + _PAGE[action]
        if not 1 <= number <= menu.pages:
            raise MaterialError("已经是第一页。" if number < 1 else "已经是最后一页。")
        return replace(query, page=number)
    if args not in ("", "图片", "文字"):
        raise MaterialError(f"请发送 /card {action}，也可以在末尾加 图片 或 文字。")
    return replace(query, deficit=action == "缺口", picture=args == "图片" if args else query.picture, page=1)


class MaterialService:
    def __init__(self, paths: RuntimePaths, resolver: MultiGameAliasResolver, adapters: Sequence,
                 menus: Menus, previews: Callable[[str], set[str]], teams: TeamMaterials):
        self.paths = paths
        self.resolver = resolver
        self.adapters = {a.game_id: a for a in adapters}
        self.labels = {a.game_id: a.display_name for a in adapters}
        self.menus = menus
        self.previews = previews
        self.inventory = InventoryStore(paths)
        self.teams = teams

    def handles(self, scope: Scope, action: str) -> bool:
        if action in _PAGE:
            menu = self.menus.get(scope)
            return bool(menu and menu.materials)
        return action in ("材料", "队伍材料", "库存", "清空库存", "清单", "缺口")

    def _check_preview(self, query: MaterialQuery) -> None:
        previews = self.previews(query.game_id)
        if any(normalize_key(name) in previews for name in query.names):
            raise MaterialError("清单含预告角色，请在开放后重新查询。")

    async def _validate(self, sheet: MaterialMenu) -> None:
        adapter = self.adapters[sheet.query.game_id]
        if not await asyncio.to_thread(sheet.current, adapter, self.paths):
            raise MaterialError(_CHANGED)
        self._check_preview(sheet.query)

    async def _inventory(self, scope: Scope, action: str, args: str) -> str:
        if not all(scope):
            raise MaterialError(_SCOPE)
        if action == "库存" and ("=" in args or "＝" in args):
            menu = self.menus.get(scope)
            if not menu or not menu.materials:
                raise MaterialError(_EXPIRED)
            sheet = menu.materials
            updates = parse_updates(args, sheet.names)
            await self._validate(sheet)
            if self.menus.get(scope) is not menu:
                raise MaterialError(_CHANGED)
            gid = sheet.query.game_id
            changed = await asyncio.to_thread(self.inventory.set_amounts, scope, gid, updates)
            values = "、".join(f"{k}={v:,}" for k, v in updates.items())
            return (f"《{self.labels[gid]}》已更新 {changed} 种库存。{values}\n"
                    "发送 /card 缺口 查看还缺哪些，或 /card 清单 查看全部。")
        parts = args.split()
        game = resolve_game_id(parts[0], adapters=list(self.adapters.values())) if parts else None
        if action == "清空库存":
            if args not in ("全部", "all") and (not game or len(parts) != 1):
                raise MaterialError("请指定游戏，例如 /card 清空库存 鸣潮。清除当前会话全部库存请用 /card 清空库存 全部。")
            removed = await asyncio.to_thread(self.inventory.clear, scope, game)
            self.menus.forget(scope)
            return f"已清除你在当前会话的{self.labels.get(game, '全部游戏')}库存，共 {removed} 种。"
        rest = parts[1:] if game else parts
        page = 1
        if rest:
            match = re.fullmatch(r"第?([0-9]{1,4})页", rest[0])
            if not match or len(rest) > 1 or int(match[1]) < 1:
                raise MaterialError("请使用 /card 库存 或 /card 库存 鸣潮 第2页。设置库存请写 1=10。")
            page = int(match[1])
        data = await asyncio.to_thread(self.inventory.read, scope)
        return inventory_text(data, self.labels, game, page)

    def _choices(self, scope: Scope, query: MaterialQuery, error: MaterialAmbiguity) -> str:
        lines = [str(error)]
        options = []
        for i, (gid, name) in enumerate(error.candidates[:8], 1):
            target = replace(query, game_id=gid, names=(name,))
            options.append(Choice(gid, name, mode="材料", material=target))
            lines.append(f"{i:02}  {target.command(self.labels[gid])}")
        if options and all(scope):
            self.menus.put(scope, Menu(tuple(options)))
            lines.append(f"{CHOICE_TTL} 秒内可发送 /card 选 1，保留材料条件。")
        return "\n".join(lines)

    async def reply(self, scope: Scope, action: str, args: str, enabled_games: Sequence[str],
                    render: Callable[[GameRuntimePaths, MaterialPlan], Awaitable[object]],
                    selected: MaterialQuery | None = None) -> object:
        if action in ("库存", "清空库存"):
            return await self._inventory(scope, action, args)
        previous = self.menus.get(scope)
        team = None
        if action in ("材料", "队伍材料") and previous and previous.materials:
            # 新查询失败也不能把用户下一次登记写进上一张清单。
            self.menus.forget(scope)
            previous = None
        if selected:
            query = selected
        elif action == "队伍材料":
            team = self.teams.choose(scope, args)
            await self.teams.validate(scope, team)
            query = team.query
        elif action == "材料":
            query = parse_query(args, list(self.adapters.values()))
            try:
                query = await asyncio.to_thread(
                    resolve_query, query, self.resolver, self.paths, enabled_games, self.labels,
                )
            except MaterialAmbiguity as exc:
                return self._choices(scope, query, exc)
        else:
            if not previous or not previous.materials:
                raise MaterialError(_EXPIRED)
            query = _follow_up(previous, action, args)
        self._check_preview(query)
        gid = query.game_id
        if not all(scope) and query.deficit:
            raise MaterialError(_SCOPE)
        stock = (await asyncio.to_thread(self.inventory.read, scope)).get(gid, {}) if all(scope) else {}
        plan, sheet = await asyncio.to_thread(read_plan, query, self.adapters[gid], self.paths, stock)
        if query.page > plan.pages and action in _PAGE:
            # 库存补齐后末页可能消失，按重算后的最后一页重建编号。
            query = replace(query, page=plan.pages)
            plan = replace(plan, query=query)
            sheet = replace(sheet, query=query, names=tuple(r.name for r in plan.rows))
        if query.page > plan.pages:
            raise MaterialError(f"清单共 {plan.pages} 页，请使用 " + query.command(plan.game, page=plan.pages))
        if not all(scope):
            await self._validate(sheet)
            return plan.text(interactive=False)
        image = await render(self.paths.for_game(gid), plan) if query.picture else None
        if (await asyncio.to_thread(self.inventory.read, scope)).get(gid, {}) != stock:
            raise MaterialError("库存已更新，请重新查询。")
        await self._validate(sheet)
        if team:
            await self.teams.validate(scope, team)
        if self.menus.get(scope) is not previous:
            raise MaterialError(_CHANGED)
        self.menus.put(scope, Menu((), pages=plan.pages, materials=sheet))
        return image if image is not None else plan.text()
