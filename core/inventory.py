"""只登记当前材料清单中出现的条目。库存按绝对数量保存，查询永不消耗。"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext

from .choices import Scope
from .material_steps import Amounts, valid_count, valid_label
from .materials import Material, MaterialError
from .paths import RuntimePaths, checked_game_id
from .user_records import UserRecords

Inventory = dict[str, Amounts]


def _decode(games: dict) -> Inventory:
    for amounts in games.values():
        if not isinstance(amounts, dict) or not all(
            valid_label(k) and valid_count(v) for k, v in amounts.items()
        ):
            raise ValueError("库存数据异常")
    return games


class InventoryStore(UserRecords[Inventory]):
    def __init__(self, paths: RuntimePaths):
        super().__init__(paths.data_dir / "inventories", "材料库存", _decode, MaterialError)

    def set_amounts(self, scope: Scope, game: str, amounts: Amounts, *,
                    guard: AbstractContextManager[None] | None = None) -> int:
        return len(self._update(scope, game, amounts, minimum=False, guard=guard))

    def mark_ready(self, scope: Scope, game: str, amounts: Amounts, *,
                   guard: AbstractContextManager[None] | None = None) -> dict[str, tuple[int, int]]:
        """只补到用户确认的用量。在写锁内复查最新持有量，保留超出的部分。"""
        return self._update(scope, game, amounts, minimum=True, guard=guard)

    def _update(self, scope: Scope, game: str, amounts: Amounts, *,
                minimum: bool, guard: AbstractContextManager[None] | None) -> dict[str, tuple[int, int]]:
        checked_game_id(game)
        if not amounts or not all(
            valid_label(name) and (valid_count(n) or (not minimum and type(n) is int and n == 0))
            for name, n in amounts.items()
        ):
            raise MaterialError("库存数据无效，本次未修改。")
        path = self._path(scope)
        with self.locked():
            data = self._read(path)
            current = data.setdefault(game, {})
            changed = {}
            for name, n in amounts.items():
                before = current.get(name, 0)
                if before == n or (minimum and before > n):
                    continue
                changed[name] = (before, n)
                if n:
                    current[name] = n
                else:
                    current.pop(name)
            with guard if guard is not None else nullcontext():
                if changed:
                    if not current:
                        data.pop(game)
                    self._save(path, data)
            return changed


def _amount(raw: str) -> int:
    """接受分组数字和精确到个位的万单位写法。全程按十进制整数换算。"""
    raw = raw.replace("，", ",")
    if re.fullmatch(r"[0-9]{1,13}|[0-9]{1,3}(?:,[0-9]{3}){1,4}", raw):
        value = int(raw.replace(",", ""))
    elif m := re.fullmatch(r"([0-9]{1,9})(?:\.([0-9]{1,4}))?万", raw):
        value = int(m[1]) * 10000 + int((m[2] or "").ljust(4, "0"))
    else:
        raise MaterialError("请填写非负整数，例如 30000、30,000 或 3万。本次未修改。")
    if value > 10**12:
        raise MaterialError("单项库存超出上限，本次未修改。")
    return value


def page_name(key: str, names: Sequence[str]) -> str:
    """数字只代表上一张清单的本页编号，材料名必须完全匹配。"""
    if re.fullmatch(r"[0-9]{1,2}", key):
        number = int(key)
        return names[number - 1] if 1 <= number <= len(names) else ""
    return key if key in names else ""


def ready_amounts(args: str, rows: Sequence[Material]) -> Amounts:
    """只用上次展示的本页需求，绝不按库存变化后的新顺序解释编号。"""
    if not rows:
        raise MaterialError("本页没有待登记的材料。可发 /card 清单 查看完整需求。")
    if not args.strip() or len(args) > 1024:
        raise MaterialError("确认已持有后发 /card 备齐 1 3，或 /card 备齐 本页。")
    by_name = {row.name: row for row in rows}
    names = tuple(by_name)
    tokens = names if args == "本页" else re.split(r"[\s,，、]+", args.strip())
    amounts = {}
    for token in tokens:
        key = token if args == "本页" else page_name(token, names)
        if not key or key in amounts:
            raise MaterialError(f"「{token[:40]}」不在当前材料页或重复指定，本次未修改。")
        row = by_name[key]
        if not row.can_register_need:
            raise MaterialError(f"「{key}」的用量待核、含估算或超出登记上限，本次未修改。"
                                "请用 /card 库存 按实际持有量登记。")
        amounts[key] = row.need
    return amounts


def parse_updates(args: str, names: Sequence[str]) -> Amounts:
    """先核对整批输入，再执行一次原子替换。数字只代表上一张清单的本页编号。"""
    if len(args) > 1024:
        raise MaterialError("输入过长，请按本页材料分批登记。")
    changes = {}
    # 数字内部的千位逗号要保留。仅当后面跟下一组赋值时才用逗号分隔。
    for item in re.split(r"\s*[,，、]\s*(?=[^\s,，、=＝]+[=＝])|\s+", args.strip()):
        match = re.fullmatch(r"([^=＝]+)[=＝]([^=＝]+)", item)
        if not match:
            raise MaterialError("请填写本页编号和非负整数，例如 /card 库存 1=10 2=5。本次未修改。")
        key = page_name(match[1], names)
        if not key:
            raise MaterialError(f"「{match[1][:40]}」不在当前材料页，本次未修改。")
        if key in changes:
            raise MaterialError(f"「{key}」重复指定，本次未修改。")
        changes[key] = _amount(match[2])
    return changes


def inventory_text(data: Inventory, labels: Mapping[str, str], game: str | None, page: int = 1) -> str:
    rows = [(gid, name, count) for gid, group in sorted(data.items()) if not game or game == gid
            for name, count in sorted(group.items())]
    if not rows:
        return "当前会话暂无对应库存。先发 /card 材料 异环 妮夏，再按本页编号发 /card 库存 1=10。"
    size = 20
    pages = (len(rows) + size - 1) // size
    if not 1 <= page <= pages:
        raise MaterialError(f"库存共 {pages} 页，请指定有效页码。")
    lines = [f"我的材料库存 · 仅当前会话｜{len(rows)} 种｜{page}/{pages}"]
    last = ""
    for gid, name, n in rows[(page-1)*size:page*size]:
        if gid != last:
            lines.append(f"《{labels.get(gid, gid)}》")
            last = gid
        lines.append(f"{name}　{n:,}")
    if page < pages:
        prefix = f" {labels[game]}" if game else ""
        lines.append(f"下一页 /card 库存{prefix} 第{page+1}页")
    lines.append("重查材料后按本页编号设置库存，填 0 移除。查询不会消耗库存。")
    return "\n".join(lines)
