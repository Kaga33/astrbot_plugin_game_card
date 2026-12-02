"""多游戏统一数据结构与 Layer C 手动覆盖合并工具（零 AstrBot 依赖）。"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import BUNDLED_OVERRIDES_DIR


def _safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip()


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
) -> dict[str, Any]:
    """按优先级依次合并 Layer C 覆盖层（内置 data/overrides -> 运行时 data_dir/overrides）。"""
    safe_name = _safe_filename(char_name)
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
        patch = _load_json_dict(path)
        if patch is not None:
            result = deep_merge_override(result, patch)
            applied_sources.append(str(path.name))

    if applied_sources:
        result.setdefault("meta", {})["overrides_applied"] = applied_sources
    return result
