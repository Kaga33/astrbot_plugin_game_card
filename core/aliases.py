"""角色名称归一化、多游戏作用域别名解析与本地卡片/JSON 文件定位。"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path

from .paths import (
    ALIASES_PATH,
    DEFAULT_GAME_ID,
    RuntimePaths,
    get_runtime_paths,
)


def normalize_key(text: str) -> str:
    """去除空白、间隔号与常见符号后转小写，用于模糊匹配。"""
    return re.sub(r"[\s·•\-_.]+", "", str(text or "")).lower()


def safe_filename(name: str) -> str:
    """将角色名清洗为安全的文件名（不含路径分隔符或非法字符）。"""
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip()


class AliasResolver:
    """基于 aliases.json 的角色外号/简称归一化解析器（支持单文件或多文件合并）。"""

    def __init__(self, aliases_path: Path | Sequence[Path] | None = ALIASES_PATH):
        if aliases_path is None:
            self.aliases_paths: list[Path] = []
        elif isinstance(aliases_path, (str, Path)):
            self.aliases_paths = [Path(aliases_path)]
        else:
            self.aliases_paths = [Path(p) for p in aliases_path if p]
        self.aliases_path: Path = self.aliases_paths[0] if self.aliases_paths else ALIASES_PATH
        self.exact: dict[str, str] = {}
        self.lower: dict[str, str] = {}
        self.norm: dict[str, str] = {}
        self.reload()

    def reload(self) -> int:
        """重新从磁盘加载别名映射表，返回加载的条目数量。"""
        self.exact.clear()
        self.lower.clear()
        self.norm.clear()
        for path in self.aliases_paths:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for alias, canonical in data.items():
                    a = str(alias).strip()
                    c = str(canonical).strip()
                    if a and c:
                        self.exact[a] = c
                        self.lower[a.lower()] = c
                        self.norm[normalize_key(a)] = c
        return len(self.exact)

    def resolve_name(self, raw_name: str) -> str:
        """将外号或简称映射为标准角色名；未命中别名时原样返回。"""
        query = (raw_name or "").strip()
        if not query:
            return ""
        return (
            self.exact.get(query)
            or self.lower.get(query.lower())
            or self.norm.get(normalize_key(query))
            or query
        )

    def _resolve_in_dir(
        self,
        raw_name: str,
        target_dir: Path,
        suffix: str,
    ) -> tuple[str, Path | None]:
        query = (raw_name or "").strip()
        if not query or any(ch in query for ch in ("/", "\\", "..")):
            return query, None

        canonical = self.resolve_name(query)
        base_dir = Path(target_dir).resolve()
        safe_name = safe_filename(canonical)
        if not safe_name:
            return canonical, None

        candidate = (base_dir / f"{safe_name}{suffix}").resolve()
        if candidate.parent == base_dir and candidate.is_file() and candidate.stat().st_size > 0:
            return canonical, candidate

        if base_dir.is_dir():
            target_norm = normalize_key(canonical)
            for p in base_dir.iterdir():
                if not p.is_file() or p.suffix.lower() != suffix.lower():
                    continue
                if normalize_key(p.stem) == target_norm and p.stat().st_size > 0:
                    matched = p.resolve()
                    if matched.parent == base_dir:
                        return p.stem, matched

        return canonical, None

    def resolve_card_path(
        self,
        raw_name: str,
        cards_dir: Path | None = None,
    ) -> tuple[str, Path | None]:
        """定位已渲染的本地 PNG 卡片文件路径。"""
        target_dir = Path(cards_dir) if cards_dir is not None else get_runtime_paths().cards_dir
        return self._resolve_in_dir(raw_name, target_dir, ".png")

    def resolve_json_path(
        self,
        raw_name: str,
        data_chars_dir: Path | None = None,
    ) -> tuple[str, Path | None]:
        """定位已抓取的本地角色结构化 JSON 文件路径。"""
        target_dir = Path(data_chars_dir) if data_chars_dir is not None else get_runtime_paths().chars_dir
        return self._resolve_in_dir(raw_name, target_dir, ".json")

    @staticmethod
    def list_available_cards(cards_dir: Path | None = None) -> list[str]:
        """列出所有本地已渲染的卡片角色名。"""
        d = Path(cards_dir) if cards_dir is not None else get_runtime_paths().cards_dir
        if not d.is_dir():
            return []
        return sorted(p.stem for p in d.glob("*.png") if p.is_file() and p.stat().st_size > 0)

    @staticmethod
    def list_available_chars(data_chars_dir: Path | None = None) -> list[str]:
        """列出所有本地已同步的角色 JSON 名称。"""
        d = Path(data_chars_dir) if data_chars_dir is not None else get_runtime_paths().chars_dir
        if not d.is_dir():
            return []
        return sorted(p.stem for p in d.glob("*.json") if p.is_file() and p.stat().st_size > 0)


class MultiGameAliasResolver:
    """按 game_id 隔离作用域的多游戏别名与本地卡片解析器。"""

    def __init__(self, resolvers: dict[str, AliasResolver] | None = None):
        self._resolvers: dict[str, AliasResolver] = dict(resolvers or {})

    @classmethod
    def from_adapters(cls, adapters: Sequence) -> MultiGameAliasResolver:
        """基于已注册游戏适配器构建分游戏作用域的解析器集合。"""
        mapping: dict[str, AliasResolver] = {}
        for adapter in adapters:
            mapping[adapter.game_id] = adapter.get_resolver()
        return cls(mapping)

    def get_resolver(self, game_id: str) -> AliasResolver:
        gid = (game_id or DEFAULT_GAME_ID).strip() or DEFAULT_GAME_ID
        if gid not in self._resolvers:
            fallback = [ALIASES_PATH] if gid == DEFAULT_GAME_ID else []
            self._resolvers[gid] = AliasResolver(fallback)
        return self._resolvers[gid]

    def reload_all(self) -> dict[str, int]:
        """重载全部游戏别名表并返回各游戏加载条目数。"""
        return {gid: res.reload() for gid, res in self._resolvers.items()}

    def resolve_name(self, game_id: str, raw_name: str) -> str:
        return self.get_resolver(game_id).resolve_name(raw_name)

    def resolve_card_path(
        self,
        game_id: str,
        raw_name: str,
        runtime_paths: RuntimePaths | None = None,
    ) -> tuple[str, Path | None]:
        paths = runtime_paths or get_runtime_paths()
        game_paths = paths.for_game(game_id)
        return self.get_resolver(game_id).resolve_card_path(raw_name, game_paths.cards_dir)

    def resolve_any_game(
        self,
        raw_name: str,
        runtime_paths: RuntimePaths | None = None,
        *,
        enabled_games: Sequence[str] | None = None,
    ) -> list[tuple[str, str, Path]]:
        """在多个游戏作用域内搜索匹配卡片，返回 [(game_id, canonical_name, card_path)]。"""
        paths = runtime_paths or get_runtime_paths()
        candidates = list(enabled_games) if enabled_games is not None else list(self._resolvers.keys())
        hits: list[tuple[str, str, Path]] = []
        for gid in candidates:
            canonical, card_path = self.resolve_card_path(gid, raw_name, paths)
            if card_path is not None:
                hits.append((gid, canonical, card_path))
        return hits
