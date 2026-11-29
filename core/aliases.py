"""角色名称归一化、别名解析与本地卡片/JSON 文件定位。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .paths import ALIASES_PATH, get_runtime_paths


def normalize_key(text: str) -> str:
    """去除空白、间隔号与常见符号后转小写，用于模糊匹配。"""
    return re.sub(r"[\s·•\-_.]+", "", str(text or "")).lower()


def safe_filename(name: str) -> str:
    """将角色名清洗为安全的文件名（不含路径分隔符或非法字符）。"""
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip()


class AliasResolver:
    """基于 aliases.json 的角色外号/简称归一化解析器。"""

    def __init__(self, aliases_path: Path = ALIASES_PATH):
        self.aliases_path = Path(aliases_path)
        self.exact: dict[str, str] = {}
        self.lower: dict[str, str] = {}
        self.norm: dict[str, str] = {}
        self.reload()

    def reload(self) -> int:
        """重新从磁盘加载别名映射表，返回加载的条目数量。"""
        self.exact.clear()
        self.lower.clear()
        self.norm.clear()
        if not self.aliases_path.is_file():
            return 0
        data = json.loads(self.aliases_path.read_text(encoding="utf-8"))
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
