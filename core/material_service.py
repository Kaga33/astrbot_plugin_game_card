"""材料查询、短时翻页、个人库存与养成计划。仅与入口交换文本或内存中的图片结果。"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace

from .aliases import MultiGameAliasResolver, normalize_key
from .card_transaction import card_guard
from .choices import CHOICE_TTL, Choice, Menu, Menus, Scope
from .inventory import (
    InventoryStore,
    inventory_text,
    page_name,
    parse_updates,
    ready_amounts,
)
from .materials import (
    CombinedQuery,
    MaterialAmbiguity,
    MaterialError,
    MaterialMenu,
    MaterialPlan,
    MaterialQuery,
    parse_query,
    read_plan,
    resolve_query,
)
from .paths import GameRuntimePaths, RuntimePaths
from .registry import resolve_game_id
from .saved_plans import PlanStore, check_title, plans_text
from .team_materials import TeamMaterials

_PAGE = {"上一页": -1, "下一页": 1, "刷新": 0}
_MANAGE = {"保存计划", "我的计划", "删除计划", "清空计划"}
_OPEN = {"材料", "队伍材料", "计划", "试算", "合算"}
_INVENTORY = {"库存", "清空库存", "明细", "备齐"}
_EXPIRED = "材料清单未打开或已过期，请重新查询，例如 /card 材料 异环 妮夏。"
_CHANGED = "材料清单已变动，请重新查询。"
_SCOPE = "无法确认当前会话和发送者，未读取或修改库存。"


def _follow_up(menu: Menu, action: str, args: str) -> MaterialQuery | CombinedQuery:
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
        self.plans = PlanStore(paths)
        self.teams = teams

    def handles(self, scope: Scope, action: str) -> bool:
        if action in _PAGE:
            menu = self.menus.get(scope)
            return bool(menu and menu.materials)
        return action in _OPEN or action in _MANAGE or action in _INVENTORY or action in ("清单", "缺口")

    def _check_preview(self, query: MaterialQuery | CombinedQuery) -> None:
        previews = self.previews(query.game_id)
        if any(normalize_key(name) in previews for name in query.names):
            raise MaterialError("清单含预告角色，请在开放后重新查询。")

    def _check_sources(self, scope: Scope, sheet: MaterialMenu) -> None:
        if isinstance(sheet.query, CombinedQuery):
            sources = self.plans.get_many(scope, sheet.query.titles)
            if sources != sheet.query.sources:
                raise MaterialError("参与合算的计划已更新，请重新合算。")
        elif sheet.saved_name:
            current = self.plans.get(scope, sheet.saved_name)
            if current != (sheet.original or sheet.query.target()):
                raise MaterialError("计划目标已更新，请重新打开计划。")
        adapter = self.adapters[sheet.query.game_id]
        if not sheet.current(adapter, self.paths):
            self._check_preview(sheet.query)
            raise MaterialError(_CHANGED)

    async def _validate(self, scope: Scope, sheet: MaterialMenu) -> None:
        await asyncio.to_thread(self._check_sources, scope, sheet)
        self._check_preview(sheet.query)

    @contextmanager
    def _write_guard(self, scope: Scope, menu: Menu) -> Iterator[None]:
        """库存锁内按计划、档案的顺序复查并保护来源，直到本次库存提交结束。"""
        sheet = menu.materials
        if not sheet:
            raise MaterialError(_EXPIRED)
        saved = sheet.saved_name or isinstance(sheet.query, CombinedQuery)
        with (self.plans.locked() if saved else nullcontext()), card_guard(self.paths.for_game(sheet.query.game_id)):
            self._check_sources(scope, sheet)
            self._check_preview(sheet.query)
            if self.menus.get(scope) is not menu:
                raise MaterialError(_CHANGED)
            yield

    async def _manage_plans(self, scope: Scope, action: str, args: str) -> str:
        if not all(scope):
            raise MaterialError("无法确认当前会话和发送者，未读取或修改计划。")
        menu = self.menus.get(scope)
        active = menu.materials if menu else None
        sources = active.query.titles if active and isinstance(active.query, CombinedQuery) else ()
        if action == "保存计划":
            parts = args.split()
            if not parts or len(parts) > 2 or (len(parts) == 2 and parts[1] != "覆盖"):
                raise MaterialError("查材料后发 /card 保存计划 主队。更新同名目标请在最后加 覆盖。")
            name = parts[0]
            check_title(name)
            if not active:
                raise MaterialError(_EXPIRED)
            if sources:
                raise MaterialError("合算只用于查看共同需求。请打开单个计划后保存修改。")
            await self._validate(scope, active)
            if self.menus.get(scope) is not menu:
                raise MaterialError(_CHANGED)
            expected = (active.original or active.query.target()) if name == active.saved_name else None
            changed = await asyncio.to_thread(self.plans.save, scope, name, active.query,
                                              overwrite=len(parts) == 2, expected=expected)
            if self.menus.get(scope) is menu:
                saved = replace(active, saved_name=name, original=None)
                self.menus.put(scope, replace(menu, materials=saved))
            status = "已保存" if changed else "已存在，目标未变"
            return (f"「{name}」{status}。{self.labels[active.query.game_id]} · {active.query.describe()}\n"
                    f"发送 /card 计划 {name} 缺口 按最新档案和库存重算。")
        if action == "删除计划":
            if len(args.split()) != 1:
                raise MaterialError("请指定一个计划名，例如 /card 删除计划 主队。")
            await asyncio.to_thread(self.plans.delete, scope, args)
            if active and (active.saved_name == args or args in sources) and self.menus.get(scope) is menu:
                self.menus.forget(scope)
            return f"已删除当前会话的计划「{args}」。角色库和库存未变。"
        game = resolve_game_id(args, adapters=list(self.adapters.values())) if len(args.split()) == 1 else None
        if action == "清空计划":
            if not game and args not in ("全部", "all"):
                raise MaterialError("请指定游戏，例如 /card 清空计划 鸣潮。清除当前会话全部计划请用 /card 清空计划 全部。")
            removed = await asyncio.to_thread(self.plans.clear, scope, game)
            if (active and (active.saved_name or sources) and (not game or game == active.query.game_id)
                    and self.menus.get(scope) is menu):
                self.menus.forget(scope)
            return f"已清除当前会话的{self.labels.get(game, '全部游戏')}计划，共 {removed} 个。角色库和库存未变。"
        if args and not game:
            raise MaterialError("请使用 /card 我的计划 或 /card 我的计划 鸣潮。")
        return plans_text(await asyncio.to_thread(self.plans.read, scope), self.labels, game)

    async def _open_plan(self, scope: Scope, args: str, *, trial: bool) -> tuple[str, MaterialQuery, MaterialQuery | None]:
        parts = args.split(maxsplit=1)
        usage = ("请指定计划和新进度，例如 /card 试算 主队 突破 2-4。" if trial else
                 "请使用 /card 计划 主队，可加 缺口、图片 或 第2页。调整目标用 /card 试算 主队 突破 2-4。")
        if not parts or (trial and len(parts) == 1):
            raise MaterialError(usage)
        name = parts[0]
        target = await asyncio.to_thread(self.plans.get, scope, name)
        if len(parts) == 1:
            return name, target, None
        if trial:
            view = parse_query(parts[1], (), game_id=target.game_id, fixed_names=target.names,
                               default_purpose=(target.group, target.slot))
            if not (view.group or view.slot):
                raise MaterialError(usage)
            return name, view, target
        try:
            view = parse_query(parts[1], (), game_id=target.game_id, fixed_names=target.names)
        except MaterialError as exc:
            raise MaterialError(usage) from exc
        if view.group or view.slot:
            raise MaterialError(usage)
        return name, replace(target, deficit=view.deficit, picture=view.picture, page=view.page), None

    async def _inventory(self, scope: Scope, action: str, args: str) -> str:
        if not all(scope):
            raise MaterialError(_SCOPE)
        if action in ("明细", "备齐") or (action == "库存" and ("=" in args or "＝" in args)):
            menu = self.menus.get(scope)
            if not menu or not menu.materials:
                raise MaterialError(_EXPIRED)
            sheet = menu.materials
            gid = sheet.query.game_id
            if action == "明细":
                key = page_name(args, sheet.names)
                if not key:
                    raise MaterialError("请指定当前材料页上的编号或完整材料名，例如 /card 明细 1。")
                row = sheet.rows[sheet.names.index(key)]
                stock = await asyncio.to_thread(self.inventory.read, scope)
                await self._validate(scope, sheet)
                if self.menus.get(scope) is not menu:
                    raise MaterialError(_CHANGED)
                return replace(row, held=stock.get(gid, {}).get(key, 0)).detail_text(self.labels[gid])
            updates = ready_amounts(args, sheet.rows) if action == "备齐" else parse_updates(args, sheet.names)
            guard = self._write_guard(scope, menu)
            if action == "备齐":
                changes = await asyncio.to_thread(self.inventory.mark_ready, scope, gid, updates, guard=guard)
                if not changes:
                    return "库存已满足所选用量，本次未修改。发送 /card 缺口 重新查看。"
                values = "、".join(f"{name} {before:,}→{after:,}" for name, (before, after) in changes.items())
                return (f"《{self.labels[gid]}》已按需求登记 {len(changes)} 种材料。{values}\n"
                        "原有更高库存已保留。发送 /card 缺口 重新查看。")
            changed = await asyncio.to_thread(self.inventory.set_amounts, scope, gid, updates, guard=guard)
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
        if action in _INVENTORY:
            return await self._inventory(scope, action, args)
        if action in _MANAGE:
            return await self._manage_plans(scope, action, args)
        previous = self.menus.get(scope)
        team = None
        saved_name = ""
        original = None
        if action in _OPEN and all(scope):
            # 保留本次请求的身份，旧图不能在新查询失败后恢复上一张清单的编号。
            previous = Menu(())
            self.menus.put(scope, previous)
        if selected:
            query = selected
        elif action in ("计划", "试算"):
            saved_name, query, original = await self._open_plan(scope, args, trial=action == "试算")
        elif action == "合算":
            query = await asyncio.to_thread(self.plans.combine, scope, args)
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
                if self.menus.get(scope) is not previous:
                    raise MaterialError(_CHANGED)
                return self._choices(scope, query, exc)
        else:
            if not previous or not previous.materials:
                raise MaterialError(_EXPIRED)
            query = _follow_up(previous, action, args)
            saved_name = previous.materials.saved_name
            original = previous.materials.original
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
            sheet = replace(sheet, query=query, rows=plan.rows)
        if saved_name:
            plan = replace(plan, saved_name=saved_name, trial=original is not None)
            sheet = replace(sheet, saved_name=saved_name, original=original)
        if query.page > plan.pages:
            raise MaterialError(f"清单共 {plan.pages} 页，请使用 " + plan.last_page_command)
        if not all(scope):
            await self._validate(scope, sheet)
            return plan.text(interactive=False)
        image = await render(self.paths.for_game(gid), plan) if query.picture else None
        if (await asyncio.to_thread(self.inventory.read, scope)).get(gid, {}) != stock:
            raise MaterialError("库存已更新，请重新查询。")
        await self._validate(scope, sheet)
        if team:
            await self.teams.validate(scope, team)
        if self.menus.get(scope) is not previous:
            raise MaterialError(_CHANGED)
        self.menus.put(scope, Menu((), pages=plan.pages, materials=sheet))
        return image if image is not None else plan.text()
