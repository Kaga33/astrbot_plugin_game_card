"""游戏适配器自动发现与全局注册表（零 AstrBot 依赖）。"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from typing import Sequence

from .aliases import normalize_key
from .games.base import BaseGameAdapter

_PRIORITY_ORDER: tuple[str, ...] = ("wuthering_waves", "zzz", "endfield", "nte")
_ADAPTER_CACHE: dict[str, BaseGameAdapter] | None = None


def _sort_key(adapter: BaseGameAdapter) -> tuple[int, str]:
    gid = adapter.game_id
    if gid in _PRIORITY_ORDER:
        return (_PRIORITY_ORDER.index(gid), gid)
    return (len(_PRIORITY_ORDER), gid)


def _iter_adapter_classes() -> list[type[BaseGameAdapter]]:
    from . import games as games_pkg

    found: list[type[BaseGameAdapter]] = []
    seen_cls: set[type[BaseGameAdapter]] = set()

    for mod_info in pkgutil.iter_modules(games_pkg.__path__, f"{games_pkg.__name__}."):
        if mod_info.name.endswith(".base"):
            continue
        module = importlib.import_module(mod_info.name)
        if mod_info.ispkg:
            try:
                adapter_mod = importlib.import_module(f"{mod_info.name}.adapter")
                modules_to_scan = [module, adapter_mod]
            except ModuleNotFoundError as exc:
                if exc.name != f"{mod_info.name}.adapter":
                    raise
                modules_to_scan = [module]
        else:
            modules_to_scan = [module]

        for mod in modules_to_scan:
            for _, obj in inspect.getmembers(mod, inspect.isclass):
                if (
                    issubclass(obj, BaseGameAdapter)
                    and obj is not BaseGameAdapter
                    and not inspect.isabstract(obj)
                    and getattr(obj, "game_id", "")
                    and obj not in seen_cls
                ):
                    seen_cls.add(obj)
                    found.append(obj)
    return found


def discover_adapters(*, refresh: bool = False) -> list[BaseGameAdapter]:
    """自动扫描 core/games/ 并返回有序的已注册游戏适配器实例列表。"""
    global _ADAPTER_CACHE
    if _ADAPTER_CACHE is None or refresh:
        instances = [cls() for cls in _iter_adapter_classes()]
        instances.sort(key=_sort_key)
        _ADAPTER_CACHE = {inst.game_id: inst for inst in instances}
    return list(_ADAPTER_CACHE.values())


def resolve_game_id(token: str, *, adapters: Sequence[BaseGameAdapter] | None = None) -> str | None:
    """将游戏 ID、中文名或别名归一化为标准 game_id；未识别返回 None。"""
    raw = (token or "").strip()
    if not raw:
        return None
    norm_raw = normalize_key(raw)
    candidates = list(adapters) if adapters is not None else discover_adapters()
    for adapter in candidates:
        tokens = [adapter.game_id, adapter.display_name, *adapter.aliases]
        for t in tokens:
            if not t:
                continue
            if raw.lower() == t.lower() or norm_raw == normalize_key(t):
                return adapter.game_id
    return None


def get_adapter(game_id_or_alias: str) -> BaseGameAdapter:
    """根据标准 game_id 或别名获取适配器实例，不存在则抛出 KeyError。"""
    adapters = discover_adapters()
    gid = resolve_game_id(game_id_or_alias, adapters=adapters)
    if gid:
        for adapter in adapters:
            if adapter.game_id == gid:
                return adapter
    raise KeyError(f"未注册的游戏标识或别名: {game_id_or_alias}")


def list_game_ids() -> list[str]:
    """返回所有已注册的标准 game_id 列表。"""
    return [a.game_id for a in discover_adapters()]
