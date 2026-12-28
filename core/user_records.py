"""按会话和发送者隔离的本地记录。兼容最初的角色库文件名与版本。"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Generic, TypeVar

from .choices import Scope
from .paths import checked_game_id, resolved_runtime_path
from .storage import DurabilityError, durable_write_text, file_lock, sync_directory

T = TypeVar("T", bound=dict)


def _unique(pairs):
    # json.loads 默认只保留最后一个同名字段。含重复材料、计划或游戏名的原件必须可恢复。
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("个人记录包含重复字段")
    return data


class UserRecords(Generic[T]):
    def __init__(self, folder: Path, label: str, decode: Callable[[dict], T], error: type[Exception]):
        self.folder = folder
        self.label = label
        self._decode = decode
        self._error = error

    def _path(self, scope: Scope) -> Path:
        if len(scope) != 2 or not all(s and s.strip() for s in scope):
            raise self._error(f"无法确认当前会话和发送者，未读取或修改{self.label}。")
        key = hashlib.sha256(json.dumps(scope, ensure_ascii=False).encode("utf-8")).hexdigest()
        path = self.folder / (key + ".json")
        if resolved_runtime_path(path) != path or path.is_symlink():
            raise self._error(f"{self.label}路径异常，请联系管理员检查。")
        return path

    def _read(self, path: Path) -> T:
        try:
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
            if (not isinstance(data, dict) or type(data.get("format")) is not int
                    or data["format"] != 1 or not isinstance(data.get("games"), dict)):
                raise ValueError("个人记录格式无效")
            for gid in data["games"]:
                checked_game_id(gid)
            return self._decode(data["games"])
        except FileNotFoundError:
            return {}
        except (ValueError, RecursionError) as exc:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            path.replace(path.with_name(f"{path.name}.corrupt-{stamp}"))
            sync_directory(path.parent)
            raise self._error(f"{self.label}损坏，原文件已备份。本次操作未执行，请联系管理员恢复。") from exc

    def locked(self) -> AbstractContextManager[None]:
        """同一线程可在锁内复查来源并提交关联记录。"""
        return file_lock(self.folder / ".lock")

    def read(self, scope: Scope) -> T:
        path = self._path(scope)
        if not path.exists():
            return {}
        with self.locked():
            return self._read(path)

    def _encode(self, current: T) -> dict:
        return current

    def _save(self, path: Path, current: T) -> None:
        """调用方在同一文件锁内完成读取、修改与保存。"""
        if current:
            durable_write_text(path, json.dumps({"format": 1, "games": self._encode(current)}, ensure_ascii=False))
        else:
            path.unlink(missing_ok=True)
            try:
                sync_directory(path.parent)
            except OSError as exc:
                raise DurabilityError(*exc.args) from exc

    def clear(self, scope: Scope, game: str | None) -> int:
        path = self._path(scope)
        if game is not None:
            checked_game_id(game)
        # 首次写入可能已持锁但还没有发布文件。清空须等待它完成后再判断。
        if not self.folder.exists():
            return 0
        with self.locked():
            data = self._read(path)
            if game is None:
                count = sum(map(len, data.values()))
                data.clear()
            else:
                count = len(data.pop(game, {}))
            if count:
                self._save(path, data)
            return count
