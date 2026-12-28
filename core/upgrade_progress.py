"""按已校验的逐级用量推算升级上限。不修改目标或库存。"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from .material_steps import GROUPS, Amounts, Portion, portion_costs
from .materials import (
    CombinedQuery,
    Contribution,
    MaterialError,
    MaterialMenu,
    MaterialPlan,
    MaterialQuery,
    plan_with_steps,
    read_cards,
    select,
)
from .paths import RuntimePaths


@dataclass(frozen=True)
class MemberProgress:
    name: str
    purpose: str
    unit: str
    start: int
    end: int
    reached: int
    solo: int

    @property
    def next_level(self) -> int:
        return min(self.reached + 1, self.end)

    @property
    def stages(self) -> range:
        return range(self.start + 1, self.end + 1)


@dataclass(frozen=True)
class Progress:
    members: tuple[MemberProgress, ...]

    @property
    def completed(self) -> int:
        return sum(m.reached - m.start for m in self.members)

    @property
    def total(self) -> int:
        return sum(m.end - m.start for m in self.members)

    @property
    def note(self) -> str:
        if len(self.members) == 1:
            return "按登记库存逐步推算，不扣库存，不含角色经验。"
        return "未达标成员每轮各升一步。单独上限按各自独享库存计算，不能相加。推算不扣库存。"

    @property
    def caption(self) -> str:
        return ("下一步缺口" if len(self.members) == 1 else "下一轮缺口") + " · 累计需求包含前面可升的部分"

    def lines(self) -> list[str]:
        team = len(self.members) > 1
        lines = [f"{'整队同步' if team else '当前库存'}可升 {self.completed}/{self.total} 步"]
        for m in self.members:
            status = f"起点 {m.start} → 可到 {m.reached} {m.unit}，目标 {m.end} {m.unit}"
            if team:
                status += f"　单独可到 {m.solo} {m.unit}"
            lines.append(f"{m.name} · {m.purpose}　{status}")
        lines.append(self.note)
        if self.completed < self.total:
            lines.append(self.caption)
        return lines


def _rounds(steps: Sequence[Sequence[Amounts]], stock: Mapping[str, int]) -> int:
    """一轮所需全部材料都够才推进，到达目标的成员不再参与后续轮次。"""
    required: Counter[str] = Counter()
    limit = max(map(len, steps))
    for index in range(limit):
        for rows in steps:
            if index < len(rows):
                required.update(rows[index])
        if any(stock.get(key, 0) < count for key, count in required.items()):
            return index
    return limit


def build_progress(query: MaterialQuery | CombinedQuery, game: str, cards: Sequence[dict],
                   stock: Mapping[str, int]) -> MaterialPlan:
    sources = [q for _, q in query.sources] if isinstance(query, CombinedQuery) else [query]
    for source in sources:
        if source.ranges:
            continue
        selection = select(source)
        group, slot = selection.groups[0], selection.slot
        hint = ""
        if not group.end or slot in group.extras:
            hint = f"「{selection.label}」只有整组用量。"
            group, slot = GROUPS[source.game_id][0], ""
        example = MaterialQuery(source.game_id, source.names, group.title, slot, (group.start, group.end))
        raise MaterialError(f"{hint}进度需要明确的起点和目标。请先查区间，例如 {example.command(game)}，再发 /card 进度。")
    # 复用清单的档案身份、来源、完整性和逐级总量校验。图片也只沿用已核对的图标。
    plan, verified = plan_with_steps(query, game, cards, stock)
    members = []
    tracks = []
    for owner in query.names:
        if owner not in verified:
            raise MaterialError(f"「{owner}」包含不同用途或不连续区间，无法确定单一进度。请分开查看各计划的进度。")
        member = verified[owner]
        group, slot = member.group, member.slot
        start, end = member.interval
        rows = [portion_costs(group, member.steps, Portion(slot, (i, i + 1))) for i in range(start, end)]
        tracks.append(rows)
        purpose = select(MaterialQuery(query.game_id, (owner,), group.title, slot)).label
        if not slot and len(group.slots) > 1:
            purpose += f"（{len(group.slots)} 项同步）"
        unit = "级" if group.start else "阶"
        members.append(MemberProgress(owner, purpose, unit, start, end, start, start + _rounds([rows], stock)))

    rounds = _rounds(tracks, stock)
    progress = Progress(tuple(replace(m, reached=min(m.end, m.start + rounds)) for m in members))
    # 与原库存对照累计需求，沿用明细和库存登记的绝对数量语义。
    totals: Counter[str] = Counter()
    details: dict[str, list[Contribution]] = {}
    for member, track in zip(progress.members, tracks, strict=True):
        amounts: Counter[str] = Counter()
        for row in track[:rounds + 1]:
            amounts.update(row)
        totals.update(amounts)
        label = f"{member.purpose} {member.start} → {member.next_level} {member.unit}"
        for name, amount in amounts.items():
            details.setdefault(name, []).append(Contribution(member.name, label, amount, False))
    missing = tuple(replace(row, need=totals[row.name], contributions=tuple(details[row.name]), duplicate=0)
                    for row in plan.items if totals[row.name] > row.held)
    return replace(plan, items=missing, progress=progress)


def read_progress(query: MaterialQuery | CombinedQuery, adapter, paths: RuntimePaths,
                  stock: Mapping[str, int]) -> tuple[MaterialPlan, MaterialMenu]:
    cards, snapshots = read_cards(query, adapter, paths)
    plan = build_progress(query, adapter.display_name, cards, stock)
    return plan, MaterialMenu(query, snapshots, plan.rows, progress=True)
