"""只登记当前材料清单中出现的条目。库存按绝对数量保存，查询永不消耗。"""
from __future__ import annotations

import hashlib
import re
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .choices import ATLAS_TTL, Scope
from .material_steps import Amounts, valid_count, valid_label
from .materials import Material, MaterialError
from .paths import RuntimePaths, checked_game_id
from .renderer import _file_revision
from .storage import file_lock
from .user_records import UserRecords

Inventory = dict[str, Amounts]
Changes = dict[str, tuple[int, int]]


@dataclass(frozen=True)
class Delta:
    amount: int


@dataclass(frozen=True)
class _Undo:
    expires: float
    game: str
    changes: tuple[tuple[str, int, int], ...]
    revision: tuple[int, int, int] | None


def _apply(current: Amounts, updates: Mapping[str, int | Delta], minimum: bool) -> Changes:
    """不落盘也不修改传入值。整批通过后才交给写入逻辑。"""
    if not updates:
        raise MaterialError("库存数据为空，本次未修改。")
    changes = {}
    for name, entry in updates.items():
        if not valid_label(name):
            raise MaterialError("材料名无效，本次未修改。")
        before = current.get(name, 0)
        if isinstance(entry, Delta):
            if minimum or type(entry.amount) is not int or not valid_count(abs(entry.amount)):
                raise MaterialError("增减数量必须是非零整数，本次未修改。")
            after = before + entry.amount
            if after < 0:
                raise MaterialError(f"「{name}」现有 {before:,}，不足以扣除 {-entry.amount:,}，本次未修改。")
        else:
            after = entry
        if not valid_count(after) and not (not minimum and type(after) is int and after == 0):
            raise MaterialError(f"「{name}」库存数值无效或超出上限，本次未修改。")
        if after != before and (not minimum or after > before):
            changes[name] = (before, after)
    return changes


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

        # 与库存文件共用写锁。只在本实例中短时保留，不写聊天标识、消息或历史库存到磁盘。
        self._last: OrderedDict[Path, _Undo] = OrderedDict()
        self._seen: OrderedDict[bytes, float] = OrderedDict()

    def _check_event(self, path: Path, message_id: str) -> bytes:
        now = time.monotonic()
        while self._last and next(iter(self._last.values())).expires <= now:
            self._last.popitem(last=False)
        while self._seen and next(iter(self._seen.values())) <= now:
            self._seen.popitem(last=False)
        if not message_id:
            return b""
        key = hashlib.sha256((path.stem + ":" + message_id).encode("utf-8")).digest()
        if key in self._seen:
            raise MaterialError("这条库存指令已处理，重复投递未再次修改。")
        return key

    def _record_event(self, key: bytes) -> None:
        if key:
            self._seen[key] = time.monotonic() + ATLAS_TTL
            if len(self._seen) > 4096:
                self._seen.popitem(last=False)

    def _commit(self, path: Path, data: Inventory, game: str, changes: Changes) -> None:
        current = data.setdefault(game, {})
        for name, (_, n) in changes.items():
            if n:
                current[name] = n
            else:
                current.pop(name, None)
        if not current:
            data.pop(game)
        self._save(path, data)

    def set_amounts(self, scope: Scope, game: str, amounts: Amounts) -> int:
        return len(self.edit(scope, game, amounts))

    def mark_ready(self, scope: Scope, game: str, amounts: Amounts, *, message_id: str = "") -> Changes:
        """只补到用户确认的用量。在写锁内复查最新持有量，保留超出的部分。"""
        return self.edit(scope, game, amounts, minimum=True, message_id=message_id)

    def edit(self, scope: Scope, game: str, updates: Mapping[str, int | Delta], *,
             minimum: bool = False, message_id: str = "") -> Changes:
        checked_game_id(game)
        path = self._path(scope)
        with file_lock(self.folder / ".lock"):
            event = self._check_event(path, message_id)
            data = self._read(path)
            changes = _apply(data.get(game, {}), updates, minimum)
            if changes:
                self._commit(path, data, game, changes)
                self._last.pop(path, None)
                entries = tuple((name, old, new) for name, (old, new) in changes.items())
                self._last[path] = _Undo(time.monotonic() + ATLAS_TTL, game, entries, _file_revision(path))
                if len(self._last) > 512:
                    self._last.popitem(last=False)
            self._record_event(event)
            return changes

    def undo(self, scope: Scope, *, message_id: str = "") -> tuple[str, Changes]:
        path = self._path(scope)
        expired = "当前会话没有可撤销的库存登记。只可在 2 分钟内撤销最近一次实际修改。"
        if not self.folder.exists():
            raise MaterialError(expired)
        with file_lock(self.folder / ".lock"):
            event = self._check_event(path, message_id)
            previous = self._last.get(path)
            if not previous:
                raise MaterialError(expired)
            data = self._read(path)
            current = data.get(previous.game, {})
            if (_file_revision(path) != previous.revision
                    or any(current.get(name, 0) != new for name, _, new in previous.changes)):
                self._last.pop(path, None)
                raise MaterialError("库存已变动，未撤销。请用 /card 库存 核对最新记录。")
            changes = {name: (new, old) for name, old, new in previous.changes}
            self._commit(path, data, previous.game, changes)
            self._last.pop(path)
            self._record_event(event)
            return previous.game, changes

    def clear(self, scope: Scope, game: str | None, *, message_id: str = "") -> int:
        path = self._path(scope)
        # 即使首次清空没有库存，也要记住消息，重投时不能删掉随后登记的库存。
        if not message_id and not self.folder.exists():
            return super().clear(scope, game)
        with file_lock(self.folder / ".lock"):
            event = self._check_event(path, message_id)
            removed = super().clear(scope, game)
            # 主动清空后即使文件已经不存在，也不能从上次归零操作中恢复旧值。
            self._last.pop(path, None)
            self._record_event(event)
            return removed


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


def parse_updates(args: str, names: Sequence[str]) -> dict[str, int | Delta]:
    """先核对整批输入，再执行一次原子替换。数字只代表上一张清单的本页编号。"""
    if len(args) > 1024:
        raise MaterialError("输入过长，请按本页材料分批登记。")
    changes = {}
    # 数字内部的千位逗号要保留。仅当后面跟下一组赋值时才用逗号分隔。
    for item in re.split(r"\s*[,，、]\s*(?=[^\s,，、=＝]+[=＝])|\s+", args.strip()):
        match = re.fullmatch(r"([^=＝]+?)([+＋－-]?)[=＝]([^=＝]+)", item)
        if not match:
            raise MaterialError("请填写本页编号和非负整数，例如 /card 库存 1=10 2=5。本次未修改。")
        label, sign, raw = match.groups()
        key = page_name(label, names)
        if sign and label + sign in names:
            if key:
                raise MaterialError("材料名与增减符号有歧义，请用本页编号。本次未修改。")
            key, sign = label + sign, ""
        if not key:
            raise MaterialError(f"「{match[1][:40]}」不在当前材料页，本次未修改。")
        if key in changes:
            raise MaterialError(f"「{key}」重复指定，本次未修改。")
        amount = _amount(raw)
        if sign and not amount:
            raise MaterialError("请写明实际增减数量，例如 1+=5 或 2-=3。本次未修改。")
        changes[key] = Delta(amount if sign in ("+", "＋") else -amount) if sign else amount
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
    lines.append("重查材料后按材料页编号登记。1=10 设置，1+=5 增加，1-=3 扣除，1=0 移除。查询不会消耗库存。")
    return "\n".join(lines)
