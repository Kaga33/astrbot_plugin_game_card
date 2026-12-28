"""仅比较本地已就绪攻略中明确列出的队伍，保留原始成员和顺序。"""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .aliases import normalize_key, safe_filename
from .quality import valid_team_members

_PAGE_SIZE = 6
_TEAM_SIZE = {"wuthering_waves": 3, "zzz": 3, "nte": 4, "endfield": 4}


def parse_view(args: str) -> tuple[str, bool, int]:
    """只从末尾拆出形式和页码，保留角色名。"""
    parts = args.split()
    page = picture = None
    while parts:
        token = parts[-1]
        if token in {"图片", "文字"}:
            if picture is not None:
                raise ValueError("图片和文字只能指定一次。")
            picture = token == "图片"
        elif token.endswith("页"):
            match = re.fullmatch(r"(?:第)?([0-9]{1,4})页", token)
            if page is not None or not match or int(match[1]) < 1:
                raise ValueError("页码只能指定一次，请输入正整数，例如 /card 我的配队 异环 第2页。")
            page = int(match[1])
        else:
            break
        parts.pop()
    return " ".join(parts), bool(picture), page or 1


@dataclass(frozen=True)
class Lineup:
    source: str
    members: tuple[str, ...]
    tag: str
    full: bool
    bangboo: str = ""
    avatars: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    slots: frozenset[str] = frozenset()

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(normalize_key(name) for name in self.members)

    def describe(self) -> str:
        support = f"（邦布：{self.bangboo}）" if self.bangboo else ""
        return " / ".join(self.members) + support


def lineups_from_guide(gid: str, name: str, data: dict) -> tuple[Lineup, ...]:
    """调用方已核对角色、来源及攻略就绪状态。短编队只作为协同参考。"""
    size = _TEAM_SIZE.get(gid)
    meta = data.get("meta") or {}
    if not size or meta.get("guide_pending") or meta.get("degraded"):
        return ()
    result = []
    for t in (data.get("teams") or {}).get("items") or []:
        if not isinstance(t, dict):
            continue
        members = t.get("members")
        if not valid_team_members(name, members) or len(members) > size:
            continue
        if gid == "zzz" and len(members) != size:
            continue
        names = tuple(m["name"].strip() for m in members)
        if any(len(n) > 64 or not n.isprintable() or safe_filename(n) != n for n in names):
            continue
        # 按登记的具体形态查缺，跨队占位时所有漂泊者形态共用一个主角。
        slots = frozenset(
            "漂泊者" if gid == "wuthering_waves" and n.startswith(("漂泊者-女-", "漂泊者-男-"))
            else normalize_key(n) for n in names
        )
        if len(slots) != len(names):
            continue
        tag = " ".join(str(t.get("tag") or "").split())[:24]
        extra = t.get("bangboo") if gid == "zzz" else None
        support = " ".join(str(extra.get("name") or "").split())[:32] if isinstance(extra, dict) else ""
        avatars = tuple(str(m.get("avatar_local") or "") for m in members)
        roles = tuple(" ".join(str(m.get("role") or "").split())[:20] for m in members)
        result.append(Lineup(name, names, tag, len(names) == size, support, avatars, roles, slots))
    return tuple(result)


@dataclass(frozen=True)
class Plan:
    game: str
    owner: str
    owned: int
    complete: int
    total: int
    double: bool
    pending: int
    choices: tuple[tuple[Lineup, tuple[str, ...]], ...]
    page: int = 1

    @property
    def pages(self) -> int:
        return 1 if self.double else max(1, (self.total + _PAGE_SIZE - 1) // _PAGE_SIZE)

    @property
    def offset(self) -> int:
        return (self.page - 1) * _PAGE_SIZE

    def navigation(self, picture: bool = False) -> str:
        if self.double or self.pages == self.page == 1:
            return ""
        target = self.page + 1 if self.page < self.pages else 1
        args = " ".join(filter(None, (self.game, self.owner, f"第{target}页", "图片" if picture else "")))
        label = f"第 {self.page} / {self.pages} 页" if self.page <= self.pages else f"页码超出范围，共 {self.pages} 页"
        return f"{label}　/card 我的配队 {args}"

    @property
    def title(self) -> str:
        return "双队" if self.double else f"{self.owner} · 我的配队" if self.owner else "我的配队"

    @property
    def note(self) -> str:
        return f"还有 {self.pending} 份资料正在整理，稍后可重新查询。" if self.pending else ""

    @property
    def material_hint(self) -> str:
        if not self.choices:
            return ""
        return f"2 分钟内按队号查全队材料　/card 队伍材料 {self.offset + 1}　可加 已登记"

    def text(self) -> str:
        lines = [f"{self.game} · {self.title}", f"已登记 {self.owned} 位角色，有 {self.complete} 套队伍已集齐。"]
        if self.note:
            lines.append(self.note)
        if self.page > self.pages:
            lines.append(self.navigation())
            return "\n".join(lines)
        if self.double and not self.choices:
            lines.append("还找不到两套角色齐全且互不重复的队伍。")
        elif not self.choices:
            lines.append("暂无可用的攻略配队。请先查完整卡，确认攻略就绪且已登记相关角色。")
        for i, (row, missing) in enumerate(self.choices):
            if self.double:
                lines.append(("一队" if i == 0 else "二队") + "　" + row.describe())
                continue
            state = "已集齐" if not missing else "缺 " + "、".join(missing)
            if not row.full:
                state = "协同参考 · " + state
            label = row.tag or row.source
            if not self.owner and row.tag:
                label = f"{row.source} · {row.tag}"
            lines.append(f"{self.offset + i + 1}. {label}｜{state}\n{row.describe()}")
        if self.pages > 1:
            lines.append(self.navigation())
        if self.material_hint:
            lines.append(self.material_hint)
        lines.append("按登记角色和本地攻略匹配，未检查武器、装备或练度。")
        return "\n".join(lines)


def plan(game: str, rows: Iterable[Lineup], owned: Sequence[str], *, double: bool = False,
         owner: str = "", pending: int = 0, page: int = 1) -> Plan:
    if page < 1 or (double and page != 1):
        raise ValueError("配队页码无效")
    available = {normalize_key(n) for n in owned}
    seen = set()
    ranked = []
    for row in rows:
        keys = row.keys
        if keys in seen:
            continue
        seen.add(keys)
        missing = tuple(n for n in row.members if normalize_key(n) not in available)
        if len(missing) != len(keys) or owner:
            ranked.append((row, missing))
    # 保留攻略原顺序作为同分时的选择依据，避免暗示队伍强度。
    ranked.sort(key=lambda pair: (not pair[0].full, len(pair[1])))
    complete = [r for r, missing in ranked if r.full and not missing]
    if double:
        occupied = [row.slots or row.keys for row in complete]
        duo = next(((complete[i], complete[j]) for i in range(len(complete)) for j in range(i + 1, len(complete))
                    if occupied[i].isdisjoint(occupied[j])), ())
        choices = tuple((row, ()) for row in duo)
    else:
        start = (page - 1) * _PAGE_SIZE
        choices = tuple(ranked[start:start + _PAGE_SIZE])
    return Plan(game, owner, len(available), len(complete), len(ranked), double, pending, choices, page)
