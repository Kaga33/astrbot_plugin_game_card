"""按会话保存个人养成目标。只保留全名、用途与区间，重开时再读档案和库存。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace

from .aliases import normalize_key, safe_filename
from .choices import Scope
from .materials import (
    MAX_CHARACTERS,
    MAX_COMBINED_PLANS,
    CombinedQuery,
    MaterialError,
    MaterialQuery,
    parse_query,
    select,
)
from .paths import RuntimePaths
from .storage import file_lock
from .user_records import UserRecords

MAX_PLANS = 10
Plans = dict[str, dict[str, MaterialQuery]]


def _valid_title(name: str) -> bool:
    return bool(isinstance(name, str) and re.fullmatch(r"[一-鿿A-Za-z0-9][一-鿿A-Za-z0-9_-]{0,19}", name)
                and name.lower() not in {"全部", "all"})


def check_title(name: str) -> None:
    if not _valid_title(name):
        raise MaterialError("计划名请以汉字、字母或数字开头，最多 20 字，可加短横线或下划线。不能用 全部 或 all。")


def _target_args(args: str, *, progress: bool = False) -> tuple[tuple[str, ...], str]:
    minimum = 1 if progress else 2
    usage = ("请发送 /card 进度 主队，或在材料页直接发 /card 进度。末尾可加 图片 或 文字。" if progress else
             f"请选择 2 至 {MAX_COMBINED_PLANS} 个不同计划，例如 /card 合算 主队 副队 缺口。")
    if len(args) > 512:
        raise MaterialError(usage)
    # 收齐必需的名字后再识别选项。可选名字与「图片」等选项同名时可用顿号连写。
    names = []
    parts = re.sub(r"\s*[、，,]\s*", "、", args).split()
    for i, word in enumerate(parts):
        view = word in ("图片", "文字")
        page = not progress and (word == "缺口" or re.fullmatch(r"第?[0-9]+页", word))
        if len(names) >= minimum and (view or page):
            break
        names.extend(word.split("、"))
    else:
        i = len(parts)
    if (not minimum <= len(names) <= MAX_COMBINED_PLANS or len(names) != len(set(names)) or not all(names)
            or (progress and len(parts[i:]) > 1)):
        raise MaterialError(usage)
    return tuple(names), " ".join(parts[i:])


def _fields(query: MaterialQuery) -> dict:
    return {"names": list(query.names), "group": query.group, "slot": query.slot,
            "ranges": [list(pair) for pair in query.ranges]}


def _restore(gid: str, raw: dict) -> MaterialQuery:
    if not isinstance(raw, dict) or set(raw) != {"names", "group", "slot", "ranges"}:
        raise ValueError("养成目标结构不完整")
    names = raw["names"]
    ranges = raw["ranges"]
    if (not isinstance(names, list) or not 1 <= len(names) <= MAX_CHARACTERS
            or not all(isinstance(n, str) and len(n) <= 64 and n.isprintable()
                       and safe_filename(n) == n and normalize_key(n) for n in names)
            or len(set(map(normalize_key, names))) != len(names)
            or not isinstance(raw["group"], str) or not isinstance(raw["slot"], str)
            or not isinstance(ranges, list) or len(ranges) not in (0, 1, len(names))
            or not all(isinstance(pair, list) and len(pair) == 2 and all(type(i) is int for i in pair)
                       for pair in ranges)):
        raise ValueError("养成目标内容无效")
    pairs = tuple((start, end) for start, end in ranges)
    query = MaterialQuery(gid, tuple(names), raw["group"], raw["slot"],
                          interval=pairs[0] if len(pairs) == 1 else None,
                          individual=pairs if len(pairs) > 1 else ())
    try:
        select(query)
    except MaterialError as exc:
        raise ValueError("养成目标的用途或区间无效") from exc
    return query


def _decode(games: dict) -> Plans:
    result: Plans = {}
    seen = set()
    for gid, group in games.items():
        if not isinstance(group, dict) or not group:
            raise ValueError("计划分组无效")
        for name, details in group.items():
            if not _valid_title(name) or name in seen or len(seen) >= MAX_PLANS:
                raise ValueError("计划名重复、无效或过多")
            seen.add(name)
            result.setdefault(gid, {})[name] = _restore(gid, details)
    return result


def _find(plans: Plans, name: str) -> MaterialQuery | None:
    return next((group[name] for group in plans.values() if name in group), None)


class PlanStore(UserRecords[Plans]):
    def __init__(self, paths: RuntimePaths):
        super().__init__(paths.data_dir / "material_plans", "养成计划", _decode, MaterialError)

    def _encode(self, current: Plans) -> dict:
        return {gid: {name: _fields(q) for name, q in group.items()} for gid, group in current.items()}

    def get(self, scope: Scope, name: str) -> MaterialQuery:
        return self.get_many(scope, (name,))[0][1]

    def get_many(self, scope: Scope, names: tuple[str, ...]) -> tuple[tuple[str, MaterialQuery], ...]:
        for name in names:
            check_title(name)
        plans = self.read(scope)
        sources = []
        for name in names:
            query = _find(plans, name)
            if not query:
                raise MaterialError(f"当前会话没有「{name}」。发送 /card 我的计划 查看已保存的计划。")
            sources.append((name, query))
        return tuple(sources)

    def combine(self, scope: Scope, args: str) -> CombinedQuery:
        names, display = _target_args(args)
        sources = self.get_many(scope, names)
        first = sources[0][1]
        view = parse_query(display, (), game_id=first.game_id, fixed_names=first.names)
        if view.group or view.slot:
            raise MaterialError("合算只使用已保存的目标，可加 缺口、图片、文字 或 第2页。")
        return CombinedQuery(sources, picture=view.picture, deficit=view.deficit, page=view.page)

    def progress_target(self, scope: Scope, args: str) -> tuple[str, MaterialQuery | CombinedQuery]:
        names, display = _target_args(args, progress=True)
        sources = self.get_many(scope, names)
        picture = display == "图片"
        if len(sources) == 1:
            return names[0], replace(sources[0][1], picture=picture)
        return "", CombinedQuery(sources, picture=picture)

    def save(self, scope: Scope, name: str, query: MaterialQuery, *, overwrite: bool = False,
             expected: MaterialQuery | None = None) -> bool:
        check_title(name)
        if isinstance(query, CombinedQuery):
            raise MaterialError("合算只用于查看共同需求。请打开单个计划后保存修改。")
        target = query.target()
        try:
            if _restore(target.game_id, _fields(target)) != target:
                raise ValueError("无法还原养成目标")
        except (ValueError, TypeError) as exc:
            raise MaterialError("养成目标无效，未保存。") from exc
        path = self._path(scope)
        with file_lock(self.folder / ".lock"):
            plans = self._read(path)
            previous = _find(plans, name)
            if expected is not None and previous != expected:
                raise MaterialError("原计划已变动，本次未保存。请重新打开计划。")
            if previous == target:
                return False
            if previous:
                if previous.game_id != target.game_id:
                    raise MaterialError("不能跨游戏覆盖同名计划。请换名或先删除旧计划。")
                if not overwrite:
                    raise MaterialError(f"「{name}」已有其他目标。请换名，或发 /card 保存计划 {name} 覆盖。")
            elif sum(map(len, plans.values())) >= MAX_PLANS:
                raise MaterialError(f"当前会话最多保存 {MAX_PLANS} 个计划。请先用 /card 删除计划 <名称> 腾出位置。")
            plans.setdefault(target.game_id, {})[name] = target
            self._save(path, plans)
            return True

    def delete(self, scope: Scope, name: str) -> None:
        check_title(name)
        path = self._path(scope)
        if path.exists():
            with file_lock(self.folder / ".lock"):
                plans = self._read(path)
                target = _find(plans, name)
                if target:
                    group = plans[target.game_id]
                    del group[name]
                    if not group:
                        del plans[target.game_id]
                    self._save(path, plans)
                    return
        raise MaterialError(f"当前会话没有「{name}」，未删除。")


def plans_text(plans: Plans, labels: Mapping[str, str], game: str | None) -> str:
    rows = [(name, q) for gid, group in plans.items() if not game or gid == game for name, q in group.items()]
    if not rows:
        return "当前会话暂无对应计划。查材料后，2 分钟内可发 /card 保存计划 主队。"
    first = rows[0][0]
    lines = [f"我的养成计划 · 仅当前会话｜共 {len(rows)} 个"]
    for name, target in rows:
        lines.append(f"「{name}」{labels.get(target.game_id, target.game_id)}｜{target.describe()}")
    lines.append(f"重算材料 /card 计划 {first}　可加 缺口 或 图片")
    with_ranges = next((name for name, target in rows if target.ranges), None)
    if with_ranges:
        lines.append(f"库存够升到哪一步 /card 进度 {with_ranges} 图片")
    for gid, group in plans.items():
        if (not game or gid == game) and len(group) > 1:
            a, b = tuple(group)[:2]
            lines.append(f"重叠阶段只算一次 /card 合算 {a} {b} 缺口")
            break
    lines.extend((f"换个目标试算 /card 试算 {first} 突破 2-4", f"移除目标 /card 删除计划 {first}"))
    return "\n".join(lines)
