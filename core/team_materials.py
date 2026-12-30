"""短期保留实际展示的配队页。队号不占用图鉴、选角和材料页的编号。"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .atlas import AtlasIndex
from .choices import Menu, Menus, Scope
from .lineups import Lineup, Plan, hero_variants
from .materials import MaterialError, MaterialQuery, parse_query
from .roster import RosterStore

_EXPIRED = "配队编号未打开或已过期，请先发 /card 我的配队 <游戏> 或 /card 双队 <游戏>。"
_CHANGED = "配队或角色库已更新，请重新查看配队。"


@dataclass(frozen=True)
class TeamPage:
    game_id: str
    owned: tuple[str, ...]
    offset: int
    choices: tuple[tuple[Lineup, tuple[str, ...]], ...]


@dataclass(frozen=True)
class TeamSelection:
    page: TeamPage
    row: Lineup
    query: MaterialQuery


class TeamMaterials:
    def __init__(self, rosters: RosterStore, indices: Mapping[str, AtlasIndex],
                 previews: Callable[[str], set[str]]):
        self.rosters = rosters
        self.indices = indices
        self.previews = previews
        self.pages = Menus()

    def begin(self, scope: Scope) -> Menu:
        # 新请求即使失败，上一页的队号也不能继续使用。慢图片不可覆盖新结果。
        marker = Menu(())
        self.pages.put(scope, marker)
        return marker

    def publish(self, scope: Scope, marker: Menu, game_id: str, owned: Sequence[str], plan: Plan) -> None:
        if self.pages.get(scope) is not marker:
            raise MaterialError(_CHANGED)
        if plan.choices:
            page = TeamPage(game_id, tuple(owned), plan.offset, plan.choices)
            self.pages.put(scope, Menu((), teams=page))
        else:
            self.pages.forget(scope)

    def choose(self, scope: Scope, args: str) -> TeamSelection:
        menu = self.pages.get(scope)
        if not menu or not menu.teams:
            raise MaterialError(_EXPIRED)
        page = menu.teams
        if len(args) > 512:
            raise MaterialError("输入过长，请只写队号、用途和查询条件。")
        words = args.split()
        number = words.pop(0) if words else ""
        number = {"一队": "1", "二队": "2"}.get(number, number)
        if not re.fullmatch(r"[0-9]{1,5}", number):
            raise MaterialError(f"请写本页队号，例如 /card 队伍材料 {page.offset + 1} 突破 2-4。")
        index = int(number) - page.offset - 1
        if not 0 <= index < len(page.choices):
            options = "、".join(str(page.offset + i + 1) for i in range(len(page.choices)))
            raise MaterialError(f"本页可选队号为 {options}，请按配队上的编号查询。")
        row, missing = page.choices[index]
        names = row.members
        if "已登记" in words:
            words.remove("已登记")
            names = tuple(n for n in names if n not in missing)
            if not names:
                raise MaterialError("这支队伍还没有已登记的成员。去掉 已登记 可查询全队。")
        for name in names:
            if hero_variants(name):
                raise MaterialError(f"「{name}」尚未确认性别。请按该形态只登记一位主角，再查配队。"
                                    "也可加 已登记 只查已确认的队员。")
        query = parse_query(" ".join(words), (), game_id=page.game_id, fixed_names=names)
        return TeamSelection(page, row, query)

    async def validate(self, scope: Scope, choice: TeamSelection) -> None:
        """只复查所选攻略，不在旧页上重新排序或模糊匹配队员。"""
        gid = choice.page.game_id
        index = self.indices.get(gid)
        if index is None:
            raise MaterialError(_CHANGED)
        owned = await asyncio.to_thread(self.rosters.read, scope)
        rows, _ = await asyncio.to_thread(index.lineups, choice.row.source)
        menu = self.pages.get(scope)
        original = choice.row.original
        if (not menu or menu.teams is not choice.page or tuple(owned.get(gid, ())) != choice.page.owned
                or original not in rows or original.for_roster(choice.page.owned) != choice.row
                or not (choice.row.keys | original.keys).isdisjoint(self.previews(gid))):
            if menu and menu.teams is choice.page:
                self.pages.forget(scope)
            raise MaterialError(_CHANGED)
