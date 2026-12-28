"""按角色核实同步实际写入的资料和图片，排除旧缓存和并发离线重绘。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .aliases import safe_filename
from .card_transaction import card_guard, guard_directory
from .paths import GameRuntimePaths
from .quality import has_profile_mismatch
from .renderer import _file_revision


def read_local_profile(path: Path) -> dict[str, Any] | None:
    """读取本地旧资料用于缺项复查与防降级。恢复失败不能按缺资料处理。"""
    with guard_directory(path.parent):
        if path.is_symlink():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) else None


@dataclass(frozen=True)
class SyncSnapshot:
    json_revision: tuple[int, int, int] | None
    png_revision: tuple[int, int, int] | None
    catalog: str
    fetched: str
    json_digest: bytes = b""

    def matches_profile(self, path: Path) -> bool:
        """持卡片锁时仅复核本页命中项，避免等长原地改写在低精度时钟上误用旧需求。"""
        if not self.json_digest or path.is_symlink() or _file_revision(path) != self.json_revision:
            return False
        return hashlib.sha256(path.read_bytes()).digest() == self.json_digest

    @classmethod
    def read(cls, gp: GameRuntimePaths, name: str) -> tuple[SyncSnapshot, dict[str, Any]]:
        with card_guard(gp):
            return cls._read_locked(gp, name)

    @classmethod
    def _read_locked(cls, gp: GameRuntimePaths, name: str) -> tuple[SyncSnapshot, dict[str, Any]]:
        stem = safe_filename(name)
        jp = gp.chars_dir / f"{stem}.json"
        png = gp.cards_dir / f"{stem}.png"
        if not stem or jp.is_symlink() or png.is_symlink():
            return cls(None, None, "", ""), {}
        before = _file_revision(jp)
        image = _file_revision(png)
        try:
            raw = jp.read_bytes() if before else b""
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if (before != _file_revision(jp) or image != _file_revision(png)
                    or has_profile_mismatch(gp.game_id, data, file_stem=stem)
                    or not (data.get("character") or {}).get("name")):
                data = {}
        except (OSError, ValueError, TypeError, AttributeError):
            data = {}
        meta = data.get("meta") or {}
        return cls(before, image, str(meta.get("catalog_update_at") or ""),
                   str(meta.get("fetched_at") or ""), hashlib.sha256(raw).digest() if data else b""), data

    def refreshed(self, old: SyncSnapshot, expected_catalog: str = "") -> bool:
        if (not self.png_revision or not self.png_revision[1] or self.png_revision == old.png_revision
                or not self.json_revision or self.json_revision == old.json_revision):
            return False
        if expected_catalog and self.catalog != str(expected_catalog):
            return False
        # 换版也会替换 PNG 和 JSON，但不会更新采集时间或目录版本。
        return bool(not old.json_revision or (self.fetched and self.fetched != old.fetched)
                    or (self.catalog and self.catalog != old.catalog))
