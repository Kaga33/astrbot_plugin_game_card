"""按本地角色档案计算材料。按来源的原名合并，不合成低阶材料，不分摊总量。"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from .aliases import MultiGameAliasResolver, normalize_key, safe_filename
from .card_transaction import card_guard
from .material_steps import (
    GROUPS,
    Amounts,
    Group,
    Portion,
    Steps,
    active_groups,
    distinct_portions,
    inspect_groups,
    material_conflicts,
    portion_costs,
    valid_count,
    valid_label,
)
from .paths import RuntimePaths, resolved_runtime_path
from .quality import character_slot, has_profile_mismatch
from .registry import resolve_game_id
from .sync_result import SyncSnapshot

if TYPE_CHECKING:
    from .games.base import BaseGameAdapter
    from .upgrade_progress import Progress

PAGE_SIZE = 12
MAX_CHARACTERS = 4
MAX_COMBINED_PLANS = 4
MAX_COMBINED_CHARACTERS = 2 * MAX_CHARACTERS
_GROUP_NAMES = {g.title for groups in GROUPS.values() for g in groups} | {"行迹"}
_SLOTS = {s for groups in GROUPS.values() for g in groups for s in g.slots + g.extras} - _GROUP_NAMES
_HELP = ("发送 /card 材料 异环 妮夏 查看合计，或 /card 材料 鸣潮 长离 突破 2-4 查区间。\n"
         "同款游戏最多合并 4 名角色。进度不同时按顺序写区间，例如 /card 材料 鸣潮 安娜 长离 突破 2-4 3-5。\n"
         "可加 图片、缺口 或 第2页。")


class MaterialError(Exception):
    """可向发起人展示的查询或清单错误。"""


class MaterialNotFound(MaterialError):
    """没有可用的本地角色档案。"""


class MaterialAmbiguity(MaterialError):
    def __init__(self, name: str, candidates: list[tuple[str, str]]):
        super().__init__(f"「{name}」匹配多个角色，请指定游戏和全名。")
        self.name = name
        self.candidates = candidates


def _view_flags(picture: bool, deficit: bool, page: int) -> tuple[str, ...]:
    return ("缺口" if deficit else "", "图片" if picture else "", f"第{page}页" if page > 1 else "")


@dataclass(frozen=True)
class MaterialQuery:
    game_id: str
    names: tuple[str, ...]
    group: str = ""
    slot: str = ""
    interval: tuple[int, int] | None = None
    picture: bool = False
    deficit: bool = False
    page: int = 1
    individual: tuple[tuple[int, int], ...] = ()

    @property
    def ranges(self) -> tuple[tuple[int, int], ...]:
        """空表示整组，一个表示全员共用，多个与角色一一对应。"""
        return self.individual or ((self.interval,) if self.interval else ())

    @property
    def goals(self) -> tuple[tuple[str, str], ...]:
        if not self.individual:
            return ()
        unit = "级" if select(self).groups[0].start == 1 else "阶"
        return tuple((name, f"{lo}→{hi} {unit}")
                     for name, (lo, hi) in zip(self.names, self.individual, strict=True))

    def target(self) -> MaterialQuery:
        """保存养成目标时去掉临时显示选项。"""
        return replace(self, picture=False, deficit=False, page=1)

    def describe(self, label: str = "") -> str:
        label = label or select(self).label
        if self.individual:
            return label + " · " + "、".join(f"{n} {goal}" for n, goal in self.goals)
        return "、".join(self.names) + " · " + label

    def command(self, game: str, *, page: int | None = None, saved_name: str = "", trial: bool = False) -> str:
        interval = " ".join(f"{lo}-{hi}" for lo, hi in self.ranges)
        flags = _view_flags(self.picture, self.deficit, self.page if page is None else page)
        if saved_name and not trial:
            return " ".join(filter(None, ("/card 计划", saved_name, *flags)))
        prefix = ("/card 试算", saved_name) if saved_name else ("/card 材料", game, *self.names)
        return " ".join(filter(None, (*prefix, self.group, self.slot, interval, *flags)))


@dataclass(frozen=True)
class CombinedQuery:
    """临时合算视图保留每个来源的原始目标，不可作为整队满级目标保存。"""
    sources: tuple[tuple[str, MaterialQuery], ...]
    picture: bool = False
    deficit: bool = False
    page: int = 1

    def __post_init__(self):
        if not 2 <= len(self.sources) <= MAX_COMBINED_PLANS or len(set(self.titles)) != len(self.sources):
            raise MaterialError(f"请指定 2 至 {MAX_COMBINED_PLANS} 个不同的计划，例如 /card 合算 主队 副队。")
        for _, target in self.sources:
            if target.game_id != self.game_id:
                raise MaterialError("只能合算同一游戏的计划。发送 /card 我的计划 查看所属游戏。")
            if (not 1 <= len(target.names) <= MAX_CHARACTERS or len(set(target.names)) != len(target.names)
                    or target.target() != target):
                raise MaterialError("计划目标无效，请重新保存。")
        if len(self.names) > MAX_COMBINED_CHARACTERS:
            raise MaterialError(f"一次合算最多包含 {MAX_COMBINED_CHARACTERS} 名不同角色，请分批计算。")
        if len(set(map(normalize_key, self.names))) != len(self.names):
            raise MaterialError("计划中有无法区分的角色名，请核对各计划中的全名。")

    @property
    def game_id(self) -> str:
        return self.sources[0][1].game_id

    @property
    def titles(self) -> tuple[str, ...]:
        return tuple(title for title, _ in self.sources)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(n for _, target in self.sources for n in target.names))

    def describe(self, label: str) -> str:
        return "\n".join([label, *(f"「{title}」{target.describe()}" for title, target in self.sources)])

    def command(self, game: str, *, page: int | None = None) -> str:
        flags = _view_flags(self.picture, self.deficit, self.page if page is None else page)
        return " ".join(filter(None, ("/card 合算", "、".join(self.titles), *flags)))


def parse_query(args: str, adapters: Sequence, *, game_id: str = "",
                fixed_names: tuple[str, ...] = (), default_purpose: tuple[str, str] = ("", ""),
                allow_display: bool = True) -> MaterialQuery:
    if len(args) > 512:
        raise MaterialError("输入过长，请一次查询 1 至 4 名角色。")
    tokens = [t for t in re.split(r"[\s,，、]+", args) if t]
    if not game_id and tokens:
        game_id = resolve_game_id(tokens[0], adapters=adapters) or ""
        if game_id:
            tokens.pop(0)
    names = list(fixed_names)
    group = slot = ""
    ranges = []
    picture = page = None
    deficit = False
    for word in tokens:
        word = {"普攻": "普通攻击", "三项主动技能": "主动技能", "分支强化": "分支"}.get(word, word)
        if game_id == "genshin" and word == "天赋":
            word = "技能"
        if not allow_display and (word in ("图片", "文字", "缺口") or word.endswith("页")):
            raise MaterialError("独立查询只输出全量需求，不支持图片、文字、缺口或页码选项。")
        if word in ("图片", "文字"):
            if picture is not None:
                raise MaterialError("请只指定一种输出形式，图片或文字。")
            picture = word == "图片"
        elif word == "缺口":
            deficit = True
        elif game_id == "hsr" and group == "行迹" and word in ("技能", "忆灵", "欢愉技", "行迹节点"):
            group = word
        elif word in _GROUP_NAMES:
            if group:
                raise MaterialError("请一次指定一组用途。省略用途可查看合计。")
            group = word
        elif word in _SLOTS:
            if slot:
                raise MaterialError("请只指定一项技能，或省略技能名查看整组。")
            slot = word
        elif word.endswith("页"):
            match = re.fullmatch(r"第?([0-9]{1,4})页", word)
            if page is not None or not match or int(match[1]) < 1:
                raise MaterialError("请指定一个正整数页码，例如 第2页。")
            page = int(match[1])
        elif m := re.fullmatch(r"([0-9]{1,2})(?:-|→|到|至|~|～)([0-9]{1,2})", word):
            if int(m[1]) >= int(m[2]):
                raise MaterialError("请给出一个递增区间，例如 突破 2-4。")
            ranges.append((int(m[1]), int(m[2])))
        elif word.isdecimal() or word.startswith("第") and word.endswith("阶"):
            raise MaterialError("按阶段计算请写明起点和终点，例如 突破 0-4。")
        elif fixed_names:
            raise MaterialError(f"角色名单已确定，无法识别「{word[:40]}」。请直接指定用途和区间。")
        else:
            names.append(word)
    if not names:
        raise MaterialError(_HELP)
    if len(names) > MAX_CHARACTERS:
        raise MaterialError("同款游戏一次最多合并 4 名角色，请分批查询。")
    if ranges and not (group or slot):
        group, slot = default_purpose
        if not (group or slot):
            raise MaterialError("区间需要指定用途，例如 突破 2-4 或 技能 6-8。")
    if len(ranges) > 1 and len(ranges) != len(names):
        raise MaterialError(f"共 {len(names)} 名角色，请写一个共用区间，或按角色顺序每人写一个区间。")
    return MaterialQuery(game_id, tuple(names), group, slot, ranges[0] if len(ranges) == 1 else None,
                         bool(picture), deficit, page or 1, tuple(ranges) if len(ranges) > 1 else ())


def resolve_query(query: MaterialQuery, resolver: MultiGameAliasResolver, paths: RuntimePaths,
                  enabled_games: Sequence[str], adapters: Mapping[str, BaseGameAdapter]) -> MaterialQuery:
    game = query.game_id
    names: list[str] = []
    for raw in query.names:
        hits, ambiguous = resolver.resolve_any_game_detailed(
            raw, paths, enabled_games=[game] if game else enabled_games, include_json=True,
            allow_prefix=len(query.names) == 1, allow_substring=len(query.names) == 1,
        )
        if ambiguous or len(hits) > 1:
            options = [(g, n) for g, n, _ in hits]
            options.extend((g, n) for g, group in ambiguous.items() for n in group)
            if len(query.names) == 1:
                raise MaterialAmbiguity(raw, options)
            raise MaterialError(f"「{raw}」匹配多个角色，请指定游戏并使用全名。未合并本次清单。")
        if not hits:
            label = ""
            if game:
                label = adapters[game].display_name
                if game not in enabled_games:
                    raise MaterialError(f"《{label}》未启用，且没有「{raw}」的本地资料。")
                adapters[game].check_card_delivery(resolver.resolve_name(game, raw), paths)
            lookup = " ".join(filter(None, ("/card", label, raw)))
            raise MaterialNotFound(f"本地没有「{raw}」的明确匹配。请先查完整卡 {lookup}")
        game, name, _ = hits[0]
        if normalize_key(name) in {normalize_key(n) for n in names}:
            raise MaterialError(f"「{name}」重复出现，请只保留一次，未合并本次清单。")
        names.append(name)
    return replace(query, game_id=game, names=tuple(names))


@dataclass(frozen=True)
class Selection:
    groups: tuple[Group, ...]
    slot: str
    label: str

    @property
    def note(self) -> str:
        if self.slot == "核心技":
            return "仅核心技至 F 级。"
        if self.slot == "主动技能":
            return "按三项常用主动技能满级估算。"
        if self.slot == "分支":
            return "五项技能的分支强化合计，不含技能升级。"
        if self.slot in ("额外能力", "属性加成"):
            return f"仅行迹中的{self.slot}。"
        return " · ".join(group.description for group in self.groups)


def select(query: MaterialQuery) -> Selection:
    if not isinstance(query, MaterialQuery):
        raise MaterialError("请选择单个材料目标。")
    options = GROUPS.get(query.game_id)
    if not options:
        raise MaterialError("此游戏暂未支持材料清单。")
    if query.individual and (query.interval or len(query.individual) != len(query.names) or len(query.names) < 2):
        raise MaterialError("请写一个共用区间，或按角色顺序每人写一个区间。")
    slot = query.slot
    title = query.group or ("技能" if slot else "")
    if query.game_id == "genshin" and slot == "天赋" and title == "技能":
        # 未指定游戏时，「天赋」也可能是星铁的一个技能槽，在角色匹配后区分。
        slot = ""
    if query.game_id == "hsr":
        if title == "行迹" and not slot:
            if query.ranges:
                raise MaterialError("行迹各项上限不同，请指定普攻、战技、终结技、天赋等具体技能。")
            return Selection(options[1:], "", "行迹合计")
        if slot and title in ("技能", "行迹"):
            title = next((g.title for g in options[1:] if slot in g.slots + g.extras), title)
    if not title:
        if query.ranges:
            raise MaterialError("请指定区间对应的材料组。")
        return Selection(options, "", "养成合计")
    if title == "突破":
        title = options[0].title
    group = next((g for g in options if g.title == title), None)
    if not group:
        raise MaterialError("该游戏支持的材料组为 " + "、".join(g.title for g in options) + "。")
    if slot == "普通攻击" and query.game_id == "wuthering_waves":
        slot = "常态攻击"
    if slot and slot not in group.slots + group.extras:
        allowed = "、".join(group.slots + group.extras)
        raise MaterialError(f"「{group.title}」不含「{slot}」。可选项为 {allowed}。")
    label = (f"{slot}专精" if slot and title == "专精" else slot) or title
    if query.ranges:
        if not group.end or slot in group.extras:
            raise MaterialError(f"「{label}」只有整组用量，不支持等级区间。")
        for i, (lo, hi) in enumerate(query.ranges):
            if not group.start <= lo < hi <= group.end:
                who = f"「{query.names[i]}」的" if query.individual else ""
                raise MaterialError(f"{who}{label}可用范围为 {group.start} 到 {group.end}。")
        if query.interval:
            label += f" {query.interval[0]} → {query.interval[1]} " + ("级" if group.start == 1 else "阶")
    return Selection((group,), slot, label)


def _amount_text(need: int, partial: bool) -> str:
    return (("≥" if partial else "") + f"{need:,}") if need else "待补"


@dataclass(frozen=True)
class Contribution:
    owner: str
    purpose: str
    need: int
    partial: bool
    estimated: bool = False


@dataclass(frozen=True)
class Material:
    name: str
    need: int
    held: int
    partial: bool
    icon: str = ""
    contributions: tuple[Contribution, ...] = ()
    duplicate: int = 0

    @property
    def missing(self) -> int:
        return max(0, self.need - self.held)

    @property
    def ready(self) -> bool:
        return not self.partial and self.missing == 0

    @property
    def can_register_need(self) -> bool:
        return not self.partial and valid_count(self.need) and not any(c.estimated for c in self.contributions)

    @property
    def amount_text(self) -> str:
        return _amount_text(self.need, self.partial)

    @property
    def balance(self) -> str:
        if self.ready:
            return "已齐"
        if not self.missing:
            return "待核"
        return ("≥" if self.partial else "") + f"{self.missing:,}"

    def detail_text(self, game: str) -> str:
        lines = [f"{game} · {self.name}｜用量明细"]
        for cost in self.contributions:
            estimate = "（估算）" if cost.estimated else ""
            lines.append(f"{cost.owner} · {cost.purpose}{estimate}　{_amount_text(cost.need, cost.partial)}")
        if self.duplicate:
            lines.append(f"重叠部分已扣除 {_amount_text(self.duplicate, self.partial)}，上面只列去重后的用量。")
        balance = f"缺 {self.balance}" if self.missing else self.balance
        lines.append(f"合计需 {self.amount_text}　有 {self.held:,}　{balance}")
        if self.partial:
            lines.append("仅列已知用量。≥ 表示下限，资料不全时不能确认备齐。")
        return "\n".join(lines)


@dataclass(frozen=True)
class MaterialPlan:
    query: MaterialQuery | CombinedQuery
    game: str
    label: str
    note: str
    warnings: tuple[str, ...]
    items: tuple[Material, ...]
    saved_name: str = ""
    trial: bool = False
    progress: Progress | None = None
    can_progress: bool = False

    @property
    def combined(self) -> bool:
        return isinstance(self.query, CombinedQuery)

    @property
    def progress_hint(self) -> str:
        if self.progress:
            return "/card 刷新"
        if self.can_progress:
            return "/card 进度"
        return ""

    @property
    def trial_hint(self) -> str:
        if not self.trial:
            return ""
        if self.progress:
            return "试算未保存。先发 /card 清单 核对完整目标，再决定是否覆盖。"
        return f"试算未保存。更新原计划请发 /card 保存计划 {self.saved_name} 覆盖"

    @property
    def visible(self) -> tuple[Material, ...]:
        return tuple(r for r in self.items if not self.query.deficit or not r.ready)

    @property
    def pages(self) -> int:
        return max(1, (len(self.visible) + PAGE_SIZE - 1) // PAGE_SIZE)

    @property
    def rows(self) -> tuple[Material, ...]:
        start = (self.query.page - 1) * PAGE_SIZE
        return self.visible[start:start + PAGE_SIZE]

    @property
    def ready(self) -> int:
        return sum(r.ready for r in self.items)

    @property
    def title(self) -> str:
        return self.query.describe(self.label)

    @property
    def registration(self) -> str:
        return "/card 库存 1=10" + (" 2=5" if len(self.rows) > 1 else "")

    @property
    def ready_command(self) -> str:
        for i, row in enumerate(self.rows, 1):
            if row.missing and row.can_register_need:
                return f"/card 备齐 {i}"
        return ""

    @property
    def detail_command(self) -> str:
        if not self.rows:
            return ""
        # 优先举出需要合并多项用量的材料。
        rows = self.rows
        index = max(range(len(rows)), key=lambda i: (bool(rows[i].duplicate), len(rows[i].contributions)))
        return f"/card 明细 {index + 1}"

    @property
    def navigation(self) -> str:
        return "　".join(cmd for cmd, ok in (("/card 上一页", self.query.page > 1),
                                            ("/card 下一页", self.query.page < self.pages)) if ok)

    @property
    def last_page_command(self) -> str:
        if isinstance(self.query, CombinedQuery):
            return self.query.command(self.game, page=self.pages)
        return self.query.command(self.game, page=self.pages, saved_name=self.saved_name, trial=self.trial)

    def text(self, *, interactive: bool = True) -> str:
        heading = "材料缺口" if self.query.deficit else "材料清单"
        if self.progress:
            heading = "升级进度"
        if self.saved_name:
            heading += f" · {self.saved_name}"
        if self.trial:
            heading += "（试算）"
        lines = [f"{self.game} · {heading}｜{self.query.page}/{self.pages}"]
        if self.progress:
            if self.combined:
                lines.append("合算 · " + "、".join(self.query.titles))
            lines.extend(self.progress.lines())
        else:
            lines.extend((self.title, self.note))
        lines.extend(self.warnings)
        if self.query.page > self.pages:
            lines.append("页码超出范围，请使用 " + self.last_page_command)
            return "\n".join(lines)
        if interactive:
            if not self.progress:
                lines.append(f"已备齐 {self.ready}/{len(self.items)} 种 · 仅对照登记库存")
            if self.trial:
                lines.append(self.trial_hint)
        if interactive and not self.rows:
            if self.progress:
                lines.append("按登记库存，目标范围所需的材料已全部备齐。")
            else:
                lines.append("已知用量已满足，仍有资料待补。" if self.warnings else "清单中的材料已全部备齐。")
            lines.append("发送 /card 清单 查看全部材料。")
            return "\n".join(lines)
        for i, row in enumerate(self.rows, 1):
            stock = ""
            if interactive:
                balance = f"缺 {row.balance}" if row.missing else row.balance
                stock = f"　有 {row.held:,}　{balance}"
            need = "累计需" if self.progress else "需"
            lines.append(f"{i:02} {row.name}　{need} {row.amount_text}{stock}")
        if interactive:
            follow = "/card 刷新" if self.progress else "/card 缺口"
            lines.append(f"2 分钟内按本页编号登记 {self.registration}，再发 {follow}")
            more = f"查看分项用量 {self.detail_command}"
            if self.ready_command:
                more += f"　确认已备齐 {self.ready_command}"
            if self.progress:
                more += "　完整目标 /card 清单"
            elif not self.saved_name and not self.combined:
                more += "　保存目标 /card 保存计划 主队"
            if not self.progress and self.progress_hint:
                more += "　" + self.progress_hint
            lines.append(more)
            if self.navigation:
                lines.append(self.navigation)
        return "\n".join(lines)


def _progress_note(query: MaterialQuery, selection: Selection) -> str:
    group = selection.groups[0]
    if group.start == 1 and (query.ranges or selection.slot in group.slots):
        target = "仅该技能" if selection.slot else f"{len(group.slots)} 项技能同步升级"
        if query.game_id == "hsr" and not selection.slot:
            target = "、".join(group.slots) + ("同步升级" if len(group.slots) > 1 else "升级")
        excluded = "，不含分支" if query.game_id == "wuthering_waves" else ""
        if query.ranges:
            return target + excluded + "。"
        return f"{target} {group.start} 到 {group.end} 级{excluded}。"
    if query.ranges and group.title == "专精":
        return ("仅该技能" if selection.slot else "四项技能") + "专精，不含升级材料。"
    if group.title == "专精" and selection.slot:
        return "仅该技能从未专精至专精三。"
    if query.individual:
        return "从各自已完成的阶段算到目标阶段，不含角色经验。"
    if query.interval:
        return f"已完成 {query.interval[0]} 阶，计算至 {query.interval[1]} 阶。不含角色经验。"
    if query.group and group.start == 0 and group.end and group.title != "专精":
        return group.description + "，不含角色经验。"
    return selection.note + ("。不含角色经验。" if not query.group and not query.slot else "")


def _icon_path(gid: str, owner: str, group: str, position: int, name: str, value: object) -> str:
    """仅接受适配器原有的材料图标路径，禁止从档案引用任意文件或网络图片。"""
    if not isinstance(value, str):
        return ""
    path = value.replace("\\", "/")
    if gid == "wuthering_waves":
        if re.fullmatch(r"assets/shared/mat_[a-f0-9]{12}\.(?:png|webp|jpg|jpeg)", path):
            return path
    elif gid == "nte":
        if safe_filename(owner) == owner and path == f"assets/chars/{owner}/{group}_{position}.png":
            return path
    elif gid in ("zzz", "endfield", "genshin", "hsr"):
        digest = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        if path == f"assets/shared/mat_{digest}.png":
            return path
    return ""


def _group_costs(gid: str, owner: str, group: str, items: object) -> tuple[Amounts, set[str], dict[str, str]]:
    """无数量的材料保留名称。同一汇总组出现同名多行时没有可确认的唯一数量。"""
    if not isinstance(items, list):
        return {}, set(), {}
    totals, unknown, icons = {}, set(), {}
    for position, item in enumerate(items):
        if not isinstance(item, dict) or not valid_label(item.get("name")):
            continue
        name = item["name"]
        n = item.get("count")
        if name in totals or not valid_count(n):
            unknown.add(name)
            totals[name] = 0
            continue
        totals[name] = n
        icons[name] = _icon_path(gid, owner, group, position, name, item.get("icon_local"))
    return totals, unknown, icons


def _group_requests(targets: Sequence[tuple[MaterialQuery, Selection]], owner: str,
                    card: dict) -> dict[Group, list[Portion]]:
    groups: dict[Group, list[Portion]] = {}
    for target, selection in targets:
        if owner in target.names:
            interval = target.individual[target.names.index(owner)] if target.individual else target.interval
            for group in selection.groups:
                if group.path and group not in active_groups(target.game_id, card):
                    if len(selection.groups) == 1:
                        raise MaterialError(f"「{owner}」不适用{group.path}命途的{group.title}目标。")
                    continue
                groups.setdefault(group, []).append(Portion(selection.slot, interval))
    return groups


def _check_shared(gid: str, owner: str, groups: dict[Group, list[Portion]],
                  forms: set[str], promoted: set[str]) -> None:
    """同一主角切换形态时共用突破，男女主角的同一形态也不能重复计入技能。"""
    if gid not in ("wuthering_waves", "genshin", "hsr"):
        return
    slot = character_slot(gid, owner)
    if slot in ("漂泊者", "旅行者", "开拓者"):
        # 漂泊者的性别在属性前，另两款游戏的性别在形态名末尾。
        form = normalize_key(re.sub(r"^漂泊者-[男女]-|[（(][男女][）)]$", "", owner))
        if form in forms:
            raise MaterialError(f"「{owner}」与已选角色是同一形态，请用同一全名保存各项目标。")
        forms.add(form)
    ascension = GROUPS[gid][0]
    if ascension in groups:
        if slot in promoted:
            raise MaterialError(f"「{owner}」与已选形态共用{ascension.title}，请只选一次{ascension.title}，各形态技能可分别计算。")
        promoted.add(slot)


def _purpose(query: MaterialQuery | CombinedQuery, owner: str, group: Group, part: Portion,
             selection: Selection) -> str:
    if isinstance(query, CombinedQuery):
        # 合算后区间可能不同于任意一个原计划，按实际计入的范围重新生成用途。
        return select(MaterialQuery(query.game_id, (owner,), group.title, part.slot, part.interval)).label
    purpose = group.title if len(selection.groups) > 1 else selection.label
    if query.individual:
        purpose += " " + query.goals[query.names.index(owner)][1]
    return purpose


def _combined_note(overlap: bool, estimated: bool) -> str:
    note = "同一角色的重叠阶段已去重" if overlap else "各计划没有重复阶段"
    note += "，库存只抵扣一次。不含角色经验。"
    if estimated:
        note += "主动技能按三项满级估算。"
    return note


def build_plan(query: MaterialQuery | CombinedQuery, game: str, cards: Sequence[dict],
               stock: Mapping[str, int] | None = None) -> MaterialPlan:
    return plan_with_steps(query, game, cards, stock)[0]


@dataclass(frozen=True)
class UpgradeSteps:
    """角色只有一种用途且区间连续时，保留去重后的目标和已核对的明细。"""
    group: Group
    slot: str
    interval: tuple[int, int]
    steps: dict[str, Steps]


def plan_with_steps(query: MaterialQuery | CombinedQuery, game: str, cards: Sequence[dict],
                    stock: Mapping[str, int] | None = None) -> tuple[MaterialPlan, dict[str, UpgradeSteps]]:
    """汇总和进度共用一轮区间去重、明细校验。明细不放入个人菜单。"""
    by_owner = {}
    combined = isinstance(query, CombinedQuery)
    limit = MAX_COMBINED_CHARACTERS if combined else MAX_CHARACTERS
    if (not 1 <= len(cards) == len(query.names) <= limit
            or len(set(map(normalize_key, query.names))) != len(query.names) or query.page < 1):
        raise MaterialError("角色名单或页码无效，请重新查询。")
    targets = [(q, select(q)) for _, q in query.sources] if combined else [(query, select(query))]
    selection = targets[0][1]
    total: Counter[str] = Counter()
    duplicates: Counter[str] = Counter()
    contributions: dict[str, list[Contribution]] = {}
    uncertain: set[str] = set()
    icons: dict[str, str] = {}
    warnings: list[str] = []
    included: set[Group] = set()
    forms: set[str] = set()
    promoted: set[str] = set()
    overlap = estimated = False
    for owner, card in zip(query.names, cards, strict=True):
        if (not card or has_profile_mismatch(query.game_id, card, file_stem=owner)
                or (card.get("character") or {}).get("name") != owner):
            raise MaterialError(f"「{owner}」的本地档案缺失或身份不符，请先查完整卡 /card {game} {owner}")
        meta = card.get("meta") or {}
        mats = card.get("materials")
        if not isinstance(mats, dict) or meta.get("hoyowiki_materials_pending"):
            raise MaterialError(f"「{owner}」暂无可确认的材料，未生成清单。请先查完整卡 /card {game} {owner}")
        partial, steps = inspect_groups(query.game_id, card)
        gaps, has_rows = [], False
        groups = _group_requests(targets, owner, card)
        included.update(groups)
        _check_shared(query.game_id, owner, groups, forms, promoted)
        blocked = material_conflicts(query.game_id, card)
        conflicts = [g.title for g in groups if g.key in blocked]
        if conflicts:
            note = f"「{owner}」的{'、'.join(conflicts)}材料来源不一致，整组暂不计入。"
            if len(conflicts) == len(groups) or any(
                any(not req.whole for req in requests) or
                any(owner in q.names and sel.groups == (g,) for q, sel in targets)
                for g, requests in groups.items() if g.title in conflicts
            ):
                raise MaterialError(note)
            warnings.append(note)
        for group, requests in groups.items():
            raw = None if group.key in blocked else mats.get(group.key)
            whole, unknown, paths = _group_costs(query.game_id, owner, group.key, raw)
            # 即使完整目标覆盖了另一计划的区间，也必须能独立核对每个原目标。
            if any(not p.whole for p in requests) and group.key not in steps:
                raise MaterialError(
                    f"「{owner}」没有可核对的{group.title}明细，不能拆分计算。"
                    f"查看已有整组用量请发 /card 材料 {game} {owner} {group.title}\n"
                    f"管理员可单独更新 /card sync {game} 单人 {owner}"
                )
            if not whole and any(owner in q.names and sel.groups == (group,) for q, sel in targets):
                raise MaterialError(f"「{owner}」没有可用的{group.title}材料，未合并。请先查完整卡 /card {game} {owner}")
            incomplete = not whole or len(whole) != len(raw) or group.key in partial
            if (incomplete or unknown) and group.title not in conflicts:
                gaps.append(group.title)
            if incomplete:
                uncertain.update(whole)
            uncertain.update(unknown)
            has_rows |= bool(whole)

            if len(requests) > 1:
                for req in requests:
                    duplicates.update(whole if req.whole else portion_costs(group, steps, req))
            portions = distinct_portions(group, requests)
            if len(groups) == len(portions) == 1 and portions[0].interval and all(p.interval for p in requests):
                by_owner[owner] = UpgradeSteps(group, portions[0].slot, portions[0].interval, steps)
            for part in portions:
                amounts = whole if part.whole else portion_costs(group, steps, part)
                if len(requests) > 1:
                    duplicates.subtract(amounts)
                total.update(amounts)
                purpose = _purpose(query, owner, group, part, selection)
                estimate = query.game_id == "zzz" and group.key == "skill_upgrade" and part.slot != "核心技"
                estimated |= estimate
                for item, count in amounts.items():
                    cost = Contribution(owner, purpose, count, incomplete or item in unknown, estimate)
                    contributions.setdefault(item, []).append(cost)
                    if paths.get(item):
                        icons.setdefault(item, paths[item])
            overlap |= len(requests) > 1 and any(p.whole for p in requests)
        if not has_rows:
            raise MaterialError(f"「{owner}」没有可用的养成材料，未合并。请先查完整卡 /card {game} {owner}")
        if gaps:
            if query.game_id == "zzz" and meta.get("schema_version") in (1, 2):
                warnings.append(f"{owner}为旧版档案，材料完整性待核。")
            else:
                warnings.append(f"{owner}的{'、'.join(gaps)}资料不全。")
    if warnings:
        # 缺一整组时无法证明它不消耗另一组的同名材料，合计只能是下限。
        if combined or len(selection.groups) > 1 or len(cards) > 1:
            uncertain.update(total)
        warnings.append("仅列已知用量。≥ 表示至少需要，待补项不计为备齐。")
    inventory = stock or {}
    items = tuple(Material(name, amount, inventory.get(name, 0), name in uncertain, icons.get(name, ""),
                           tuple(contributions[name]), duplicates[name])
                  for name, amount in total.items())
    if combined:
        label = f"计划合算 · {len(targets)} 个计划 · {len(cards)} 名角色"
        note = _combined_note(overlap or any(duplicates.values()), estimated)
    else:
        if query.game_id == "hsr":
            selection = replace(selection, groups=tuple(g for g in selection.groups if g in included))
        label, note = selection.label, _progress_note(query, selection)
    plan = MaterialPlan(query, game, label, note, tuple(warnings), items, can_progress=len(by_owner) == len(cards))
    return plan, by_owner


@dataclass(frozen=True)
class MaterialMenu:
    """上次实际展示的编号。库存变化不改动旧页面的编号映射。"""
    query: MaterialQuery | CombinedQuery
    snapshots: tuple[SyncSnapshot, ...]
    rows: tuple[Material, ...]
    saved_name: str = ""
    # 试算页的区间可能不同于原计划。发送和覆盖前都要复核起初打开的目标。
    original: MaterialQuery | None = None
    progress: bool = False

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(row.name for row in self.rows)

    def current(self, adapter, paths: RuntimePaths) -> bool:
        if adapter.game_id != self.query.game_id or len(self.snapshots) != len(self.query.names):
            return False
        gp = paths.for_game(self.query.game_id)
        with card_guard(gp):
            for name, snap in zip(self.query.names, self.snapshots, strict=True):
                path = gp.chars_dir / (name + ".json")
                if resolved_runtime_path(path) != path or not snap.matches_profile(path):
                    return False
        return all(adapter.allows_card_delivery(n, paths) for n in self.query.names)


def read_cards(query: MaterialQuery | CombinedQuery, adapter,
               paths: RuntimePaths) -> tuple[list[dict], tuple[SyncSnapshot, ...]]:
    """读取明确选择的单卡或小队，整个过程不触发同步，也不遍历资料库。"""
    limit = MAX_COMBINED_CHARACTERS if isinstance(query, CombinedQuery) else MAX_CHARACTERS
    if query.game_id != adapter.game_id or not 1 <= len(query.names) <= limit:
        raise MaterialError("游戏或角色名单错误，请重新查询。")
    cards, snapshots = [], []
    gp = paths.for_game(query.game_id)
    if resolved_runtime_path(gp.chars_dir) != gp.chars_dir:
        raise MaterialError("档案目录异常，请联系管理员。")
    for name in query.names:
        if not name or safe_filename(name) != name:
            raise MaterialError("角色名无效。")
        adapter.check_card_delivery(name, paths)
        snap, data = SyncSnapshot.read(gp, name)
        cards.append(data)
        snapshots.append(snap)
    missing = [name for name, data in zip(query.names, cards, strict=True) if not data]
    if len(missing) > 1:
        lookups = "\n".join(f"/card {adapter.display_name} {name}" for name in missing)
        raise MaterialNotFound(f"有 {len(missing)} 份本地档案缺失或无法读取，未合并。请先逐一查完整卡。\n{lookups}")
    if missing:
        raise MaterialNotFound(f"「{missing[0]}」的本地档案缺失或无法读取，请先查完整卡 /card {adapter.display_name} {missing[0]}")
    return cards, tuple(snapshots)


def read_plan(query: MaterialQuery | CombinedQuery, adapter, paths: RuntimePaths,
              stock: Mapping[str, int] | None = None) -> tuple[MaterialPlan, MaterialMenu]:
    cards, snapshots = read_cards(query, adapter, paths)
    result = build_plan(query, adapter.display_name, cards, stock)
    return result, MaterialMenu(query, snapshots, result.rows)
