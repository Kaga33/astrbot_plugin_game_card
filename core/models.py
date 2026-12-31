"""多游戏统一数据结构与 Layer C 手动覆盖合并工具（零 AstrBot 依赖）。"""

from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .aliases import normalize_key, safe_filename
from .paths import BUNDLED_OVERRIDES_DIR, checked_game_id


@dataclass(frozen=True)
class CatalogEntry:
    """阶段一轻量目录探测返回的标准角色条目。"""

    entry_id: str
    name: str
    update_at: str = ""
    rarity: int = 5
    element: str = ""
    icon_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    # 仅用目标区服的明确预告标记和已核实的开放时间。None 不等于预告已解除。
    is_preview: bool | None = None
    released_at: str = ""
    # 计划时间只约束最早复查时刻，不充当实际开放记录。
    review_after: str = ""


def unique_catalog_entries(entries: Sequence[CatalogEntry]) -> list[CatalogEntry]:
    """同一批目录只允许 ID 和归一化角色名一一对应。跨批次换 ID 由状态机处理。"""
    by_id: dict[str, CatalogEntry] = {}
    by_name: dict[str, str] = {}
    for entry in entries:
        eid = str(entry.entry_id or entry.name).strip()
        name = normalize_key(entry.name)
        if not eid or not name:
            continue
        if ((eid in by_id and normalize_key(by_id[eid].name) != name)
                or (name in by_name and by_name[name] != eid)):
            raise ValueError(f"目录存在冲突的角色名或 ID：{entry.name}")
        previous = by_id.get(eid)
        if previous and (previous.is_preview != entry.is_preview or previous.review_after != entry.review_after):
            raise ValueError(f"目录中同一角色的预告状态冲突：{entry.name}")
        by_id[eid] = entry
        by_name[name] = eid
    return list(by_id.values())


@dataclass(frozen=True)
class ReadinessResult:
    """攻略就绪门控检查结果。"""

    ready: bool
    missing_fields: list[str] = field(default_factory=list)


def deep_merge_override(base: Any, override: Any) -> Any:
    """递归合并覆盖补丁：字典按 key 递归覆盖，列表与标量直接替换。"""
    if isinstance(base, dict) and isinstance(override, dict):
        merged = copy.deepcopy(base)
        for key, val in override.items():
            if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
                merged[key] = deep_merge_override(merged[key], val)
            else:
                merged[key] = copy.deepcopy(val)
        return merged
    return copy.deepcopy(override)


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file() or path.stat().st_size == 0:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def apply_char_overrides(
    char_json: dict[str, Any],
    game_id: str,
    char_name: str,
    *,
    runtime_overrides_dir: Path | None = None,
    bundled_overrides_dir: Path = BUNDLED_OVERRIDES_DIR,
    applied_patch: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """依次合并内置和运行时覆盖，可选返回手工明确提供的字段，不混入自动抓取的值。"""
    checked_game_id(game_id)
    safe_name = safe_filename(char_name)
    if not safe_name:
        return char_json

    result = copy.deepcopy(char_json)
    candidates: list[Path] = []
    if bundled_overrides_dir:
        candidates.append(Path(bundled_overrides_dir) / game_id / f"{safe_name}.json")
    if runtime_overrides_dir is not None:
        r_dir = Path(runtime_overrides_dir)
        # 兼容直接传入 overrides/<game_id> 或根 overrides/
        if r_dir.name == game_id:
            candidates.append(r_dir / f"{safe_name}.json")
        else:
            candidates.append(r_dir / game_id / f"{safe_name}.json")

    applied_sources: list[str] = []
    for path in candidates:
        if path.is_symlink() or path.parent.is_symlink() or path.resolve().parent != path.parent.absolute():
            continue
        patch = _load_json_dict(path)
        if patch is not None:
            if applied_patch is not None:
                applied_patch.update(deep_merge_override(applied_patch, patch))
            result = deep_merge_override(result, patch)
            applied_sources.append(str(path.name))

    if applied_sources:
        result.setdefault("meta", {})["overrides_applied"] = applied_sources
    return result
