"""短时选角。只接受明确的选择指令，不监听群内普通数字。"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .atlas import AtlasQuery
    from .materials import MaterialMenu, MaterialQuery
    from .team_materials import TeamPage

CHOICE_TTL = 30
ATLAS_TTL = 120
Scope = tuple[str, str]


@dataclass(frozen=True)
class Choice:
    game_id: str
    name: str
    online: bool = False
    mode: str = ""
    exclude: str = ""
    preview: bool = False
    picture: bool = False
    page: int = 1
    material: MaterialQuery | None = None


@dataclass(frozen=True)
class Menu:
    choices: tuple[Choice, ...]
    atlas: AtlasQuery | None = None
    pages: int = 1
    materials: MaterialMenu | None = None
    teams: TeamPage | None = None


class Menus:
    """每个会话里的每位发言人只保留一份不可变的编号映射，重载后自动失效。"""

    def __init__(self, limit: int = 512):
        self._limit = limit
        # 库存写入线程也需要复查当前页。只在内存映射操作期间持锁。
        self._lock = threading.Lock()
        self._menus: OrderedDict[Scope, tuple[float, Menu]] = OrderedDict()

    def _expire(self, now: float) -> None:
        for scope in [k for k, (end, _) in self._menus.items() if end <= now]:
            del self._menus[scope]

    def put(self, scope: Scope, menu: Menu) -> None:
        if not all(scope):
            return
        with self._lock:
            now = time.monotonic()
            self._expire(now)
            self._menus.pop(scope, None)
            ttl = ATLAS_TTL if menu.atlas or menu.materials or menu.teams else CHOICE_TTL
            self._menus[scope] = now + ttl, menu
            if len(self._menus) > self._limit:
                self._menus.popitem(last=False)

    def get(self, scope: Scope) -> Menu | None:
        with self._lock:
            self._expire(time.monotonic())
            item = self._menus.get(scope)
            return item[1] if item else None

    def forget(self, scope: Scope) -> None:
        with self._lock:
            self._menus.pop(scope, None)

    def clear(self) -> None:
        with self._lock:
            self._menus.clear()
