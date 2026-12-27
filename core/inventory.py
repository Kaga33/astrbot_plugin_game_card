"""只登记当前材料清单中出现的条目。库存按绝对数量保存，查询永不消耗。"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from .choices import Scope
from .material_steps import Amounts, valid_count, valid_label
from .materials import MaterialError
from .paths import RuntimePaths, checked_game_id
from .storage import file_lock
from .user_records import UserRecords

Inventory = dict[str, Amounts]


def _decode(raw: str) -> Inventory:
    data = json.loads(raw)
    if (not isinstance(data, dict) or type(data.get("format")) is not int
            or data["format"] != 1 or not isinstance(data.get("games"), dict)):
        raise ValueError("库存结构不完整")
    for gid, amounts in data["games"].items():
        checked_game_id(gid)
        if not isinstance(amounts, dict) or not all(
            valid_label(k) and valid_count(v) for k, v in amounts.items()
        ):
            raise ValueError("库存数据异常")
    return data["games"]


class InventoryStore(UserRecords[Inventory]):
    def __init__(self, paths: RuntimePaths):
        super().__init__(paths.data_dir / "inventories", "材料库存", _decode, MaterialError)

    def set_amounts(self, scope: Scope, game: str, amounts: Amounts) -> int:
        checked_game_id(game)
        if not amounts or not all(
            valid_label(name) and type(n) is int and 0 <= n <= 10**12 for name, n in amounts.items()
        ):
            raise MaterialError("库存数据无效，本次未修改。")
        path = self._path(scope)
        with file_lock(self.folder / ".lock"):
            data = self._read(path)
            current = data.setdefault(game, {})
            changed = 0
            for name, n in amounts.items():
                if current.get(name, 0) != n:
                    changed += 1
                    if n:
                        current[name] = n
                    else:
                        current.pop(name)
            if changed:
                if not current:
                    data.pop(game)
                self._save(path, data)
            return changed

    def clear(self, scope: Scope, game: str | None) -> int:
        path = self._path(scope)
        if game is not None:
            checked_game_id(game)
        if not path.exists():
            return 0
        with file_lock(self.folder / ".lock"):
            data = self._read(path)
            if game is None:
                removed = sum(len(group) for group in data.values())
                data.clear()
            else:
                removed = len(data.pop(game, {}))
            if removed:
                self._save(path, data)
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
        key = match[1]
        if re.fullmatch(r"[0-9]{1,2}", key):
            number = int(key)
            key = names[number - 1] if 1 <= number <= len(names) else ""
        if key not in names:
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
