"""外部词典持久缓存、资产 URL 指纹追踪与防降级覆盖保护（零 AstrBot 依赖）。"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .quality import evaluate_card_quality


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def compute_url_hash(url: str) -> str:
    """计算资源 URL 的短哈希指纹（用于判断远程资产是否更新或升级）。"""
    return hashlib.sha1(str(url or "").strip().encode("utf-8")).hexdigest()[:16]


def load_cached_dict(cache_path: Path) -> dict[str, Any] | None:
    """安全加载本地持久化的外部词典 JSON 缓存，返回 data 字段或顶层字典。"""
    p = Path(cache_path)
    if not p.is_file() or p.stat().st_size == 0:
        return None
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(loaded, dict):
        return None
    if "data" in loaded and isinstance(loaded["data"], dict):
        return loaded["data"]
    return loaded


def save_cached_dict(cache_path: Path, payload: dict[str, Any]) -> None:
    """原子持久化外部词典数据至磁盘缓存。"""
    p = Path(cache_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    envelope = {
        "saved_at": _now_iso(),
        "data": payload,
    }
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def load_url_manifest(manifest_path: Path) -> dict[str, str]:
    """加载资产相对路径到 URL 哈希指纹的映射表。"""
    p = Path(manifest_path)
    if not p.is_file() or p.stat().st_size == 0:
        return {}
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(k): str(v) for k, v in loaded.items() if k and v}


def save_url_manifest(manifest_path: Path, manifest: dict[str, str]) -> None:
    """原子写入资产 URL 指纹映射表。"""
    p = Path(manifest_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def should_redownload_asset(
    dest_path: Path,
    url: str,
    manifest: dict[str, str] | None,
    rel_key: str,
) -> bool:
    """判断本地资产是否缺失或来源 URL 已变更需要重新下载覆盖。"""
    if not url:
        return False
    p = Path(dest_path)
    if not p.is_file() or p.stat().st_size == 0:
        return True
    if manifest is None or not rel_key:
        return False
    return manifest.get(rel_key) != compute_url_hash(url)


def update_url_manifest_entry(
    manifest_path: Path | None,
    manifest: dict[str, str] | None,
    rel_key: str,
    url: str,
) -> None:
    """更新并落盘单个资产的 URL 指纹记录。"""
    if manifest is None or not rel_key or not url:
        return
    new_hash = compute_url_hash(url)
    if manifest.get(rel_key) == new_hash:
        return
    manifest[rel_key] = new_hash
    if manifest_path is not None:
        save_url_manifest(manifest_path, manifest)


def should_preserve_existing_card(
    old_json: dict[str, Any] | None,
    new_json: dict[str, Any],
    *,
    game_id: str = "",
) -> bool:
    """防回退覆盖保护：实时评估新旧卡片质量，仅当新版出现质量倒退时拒绝覆盖。"""
    if not isinstance(old_json, dict) or not old_json:
        return False
    old_meta = old_json.get("meta") or {}
    new_meta = new_json.get("meta") or {}
    gid = (
        game_id
        or str(new_meta.get("game_id") or "")
        or str(old_meta.get("game_id") or "")
    )
    old_issues = evaluate_card_quality(gid, old_json)
    new_issues = evaluate_card_quality(gid, new_json)
    return len(new_issues) > len(old_issues)
