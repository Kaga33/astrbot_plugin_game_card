"""插件/工具统一路径常量定义，全部基于运行环境动态解析（零 AstrBot 依赖）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PLUGIN_NAME = "astrbot_plugin_game_card"
LEGACY_PLUGIN_NAME = "astrbot_plugin_ww_card"
ENV_DATA_DIR = "GAME_CARD_DATA_DIR"
LEGACY_ENV_DATA_DIR = "WW_CARD_DATA_DIR"
ENV_PYTHON = "GAME_CARD_PYTHON"
LEGACY_ENV_PYTHON = "WW_CARD_PYTHON"
DEFAULT_GAME_ID = "wuthering_waves"

# 插件源码根目录（仅存放只读代码、模板、内置别名表、图标与默认覆盖补丁）
ROOT_DIR = Path(__file__).resolve().parent.parent
BUNDLED_DATA_DIR = ROOT_DIR / "data"
ALIASES_PATH = BUNDLED_DATA_DIR / "aliases.json"
BUNDLED_OVERRIDES_DIR = BUNDLED_DATA_DIR / "overrides"
BUNDLED_ASSETS_DIR = ROOT_DIR / "assets"
WEAPON_TYPES_DIR = BUNDLED_ASSETS_DIR / "weapon_types"
GAME_ICONS_DIR = BUNDLED_ASSETS_DIR / "game_icons"
LOGO_PATH = BUNDLED_ASSETS_DIR / "logo.png"
ROOT_LOGO_PATH = ROOT_DIR / "logo.png"
TEMPLATES_DIR = ROOT_DIR / "templates"
TEMPLATE_PATH = TEMPLATES_DIR / "card.html"

_MIGRATION_MARKER = ".migrated_v2"
_PLUGIN_RENAME_MARKER = ".migrated_from_ww_card"
_LEGACY_SUBDIRS = ("chars", "cards", "kb_docs", "assets")
_MIGRATION_LOCK = threading.RLock()
_MIGRATED_RENAME_DONE: set[tuple[Path, Path | None]] = set()
_MIGRATED_WW_DONE: set[Path] = set()


def resolve_env_value(
    primary: str,
    legacy: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """按新环境变量优先、旧环境变量兜底的顺序读取非空配置值。"""
    env = os.environ if environ is None else environ
    for key in (primary, legacy):
        if key:
            val = str(env.get(key) or "").strip()
            if val:
                return val
    return ""


def resolve_python_env(environ: Mapping[str, str] | None = None) -> str:
    """读取 Playwright Python 路径环境变量（GAME_CARD_PYTHON 优先，WW_CARD_PYTHON 兜底）。"""
    return resolve_env_value(ENV_PYTHON, LEGACY_ENV_PYTHON, environ=environ)


def resolve_plugin_data_dir() -> Path:
    """解析运行时持久化数据目录（始终位于插件源码目录之外）。"""
    env_dir = resolve_env_value(ENV_DATA_DIR, LEGACY_ENV_DATA_DIR)
    if env_dir:
        return Path(env_dir).expanduser().resolve()

    # 若运行在 AstrBot 标准插件目录 <astrbot>/data/plugins/<plugin_name> 下，
    # 自动映射到 <astrbot>/data/plugin_data/<plugin_name>
    if ROOT_DIR.parent.name == "plugins" and ROOT_DIR.parent.parent.name == "data":
        return (ROOT_DIR.parent.parent / "plugin_data" / PLUGIN_NAME).resolve()

    # 独立工具模式：默认落在当前工作目录下的 data/plugin_data/<plugin_name>
    return (Path.cwd() / "data" / "plugin_data" / PLUGIN_NAME).resolve()


def _merge_move_tree_stats(src_dir: Path, dst_dir: Path) -> tuple[int, int]:
    """将 src_dir 内容安全迁移到 dst_dir，绝不覆盖目标已存在文件；返回 (迁移文件数, 跳过冲突数)。"""
    moved = 0
    skipped = 0
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in list(src_dir.iterdir()):
        target = dst_dir / item.name
        if item.is_dir():
            if not target.exists():
                shutil.move(str(item), str(target))
                moved += sum(1 for p in target.rglob("*") if p.is_file())
            else:
                sub_moved, sub_skipped = _merge_move_tree_stats(item, target)
                moved += sub_moved
                skipped += sub_skipped
                try:
                    item.rmdir()
                except OSError:
                    pass
        else:
            if not target.exists():
                shutil.move(str(item), str(target))
                moved += 1
            else:
                skipped += 1
    try:
        src_dir.rmdir()
    except OSError:
        pass
    return moved, skipped


def _merge_move_tree(src_dir: Path, dst_dir: Path) -> int:
    """将 src_dir 内容安全迁移到 dst_dir，不覆盖目标中已存在的文件，返回迁移文件数。"""
    moved, _ = _merge_move_tree_stats(src_dir, dst_dir)
    return moved


def migrate_legacy_plugin_data_dir(
    data_dir: Path | str,
    *,
    legacy_data_dir: Path | str | None = None,
    logger: Any | None = None,
) -> bool:
    """将旧插件数据目录 data/plugin_data/astrbot_plugin_ww_card 无损迁移至新目录（幂等且不覆盖新文件）。"""
    base = Path(data_dir).expanduser().resolve()
    if legacy_data_dir is not None:
        legacy: Path | None = Path(legacy_data_dir).expanduser().resolve()
    elif base.name == PLUGIN_NAME:
        legacy = base.parent / LEGACY_PLUGIN_NAME
    else:
        legacy = None

    if legacy is None or legacy == base:
        return False

    cache_key = (base, legacy)
    if cache_key in _MIGRATED_RENAME_DONE:
        return False

    with _MIGRATION_LOCK:
        if cache_key in _MIGRATED_RENAME_DONE:
            return False

        marker = base / _PLUGIN_RENAME_MARKER
        if marker.exists():
            _MIGRATED_RENAME_DONE.add(cache_key)
            return False

        if not legacy.is_dir() or not any(legacy.iterdir()):
            return False

        # 先确保旧目录内可能存在的 v1 鸣潮扁平结构归一化至 games/wuthering_waves/
        migrate_legacy_ww_layout(base)  # 先迁移目标自身，不能让来源的完成标记掩盖现存资料。
        migrate_legacy_ww_layout(legacy)

        base.mkdir(parents=True, exist_ok=True)
        moved, skipped = _merge_move_tree_stats(legacy, base)

        marker.write_text(
            json.dumps(
                {
                    "migrated_at": datetime.now(timezone.utc).isoformat(),
                    "legacy_plugin": LEGACY_PLUGIN_NAME,
                    "target_plugin": PLUGIN_NAME,
                    "legacy_dir": str(legacy),
                    "moved_files": moved,
                    "skipped_files": skipped,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        _MIGRATED_RENAME_DONE.add(cache_key)
    if logger is not None:
        msg = (
            f"[{PLUGIN_NAME}] 已将旧插件数据目录 {legacy} 无损迁移至 {base}"
            f"（迁移 {moved} 个文件，跳过新目录已有冲突文件 {skipped} 个）"
        )
        info_fn = getattr(logger, "info", None)
        if callable(info_fn):
            info_fn(msg)
        elif callable(logger):
            logger(msg)
    return True


def migrate_legacy_ww_layout(data_dir: Path | str) -> bool:
    """将旧版根目录下的鸣潮持久化数据无损迁移至 games/wuthering_waves/（幂等）。"""
    base = Path(data_dir).expanduser().resolve()
    if base in _MIGRATED_WW_DONE:
        return False
    if not base.is_dir():
        return False

    with _MIGRATION_LOCK:
        if base in _MIGRATED_WW_DONE:
            return False
        marker = base / _MIGRATION_MARKER
        if marker.exists():
            _MIGRATED_WW_DONE.add(base)
            return False

        has_legacy = any((base / name).is_dir() for name in _LEGACY_SUBDIRS)
        if not has_legacy:
            return False

        ww_root = base / "games" / DEFAULT_GAME_ID
        ww_root.mkdir(parents=True, exist_ok=True)

        summary: dict[str, int] = {}
        for name in _LEGACY_SUBDIRS:
            legacy_dir = base / name
            if legacy_dir.is_dir():
                summary[name] = _merge_move_tree(legacy_dir, ww_root / name)

        marker.write_text(
            json.dumps(
                {
                    "migrated_at": datetime.now(timezone.utc).isoformat(),
                    "target_game": DEFAULT_GAME_ID,
                    "moved_files": summary,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        _MIGRATED_WW_DONE.add(base)
        return True


def resolved_runtime_path(path: Path) -> Path:
    """Windows 并发建目录时，第一次解析可能临时带有长路径前缀，重读后再判断重定向。"""
    resolved = path.resolve()
    if os.name == "nt" and resolved != path and str(resolved).startswith("\\\\?\\"):
        resolved = path.resolve()
    return resolved


def checked_game_id(game_id: str) -> str:
    if not isinstance(game_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", game_id):
        raise ValueError("无效游戏标识")
    return game_id


@dataclass(frozen=True)
class GameRuntimePaths:
    """单个游戏的运行时持久化路径集合（位于 data_dir/games/<game_id>/）。"""

    game_id: str
    root_data_dir: Path
    data_dir: Path
    chars_dir: Path
    cards_dir: Path
    kb_docs_dir: Path
    assets_dir: Path
    shared_assets_dir: Path
    char_assets_dir: Path
    output_dir: Path
    overrides_dir: Path

    @classmethod
    def from_root(cls, root_data_dir: Path | str, game_id: str) -> GameRuntimePaths:
        root = Path(root_data_dir).expanduser().resolve()
        gid = checked_game_id((game_id or DEFAULT_GAME_ID).strip() or DEFAULT_GAME_ID)
        game_base = root / "games" / gid
        if resolved_runtime_path(game_base) != game_base:
            raise ValueError("不允许通过链接重定向游戏目录")
        assets_dir = game_base / "assets"
        return cls(
            game_id=gid,
            root_data_dir=root,
            data_dir=game_base,
            chars_dir=game_base / "chars",
            cards_dir=game_base / "cards",
            kb_docs_dir=game_base / "kb_docs",
            assets_dir=assets_dir,
            shared_assets_dir=assets_dir / "shared",
            char_assets_dir=assets_dir / "chars",
            output_dir=root / "output",
            overrides_dir=root / "overrides" / gid,
        )

    def ensure_dirs(self) -> None:
        """确保单游戏持久化目录与共用输出目录存在。"""
        migrate_legacy_plugin_data_dir(self.root_data_dir)
        if self.game_id == DEFAULT_GAME_ID:
            migrate_legacy_ww_layout(self.root_data_dir)
        for d in (
            self.root_data_dir,
            self.data_dir,
            self.chars_dir,
            self.cards_dir,
            self.kb_docs_dir,
            self.shared_assets_dir,
            self.char_assets_dir,
            self.output_dir,
            self.overrides_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class RuntimePaths:
    """插件全局运行时持久化数据路径集合（chars/cards 等默认属性兼容映射到鸣潮目录）。"""

    data_dir: Path
    games_dir: Path
    chars_dir: Path
    cards_dir: Path
    kb_docs_dir: Path
    assets_dir: Path
    shared_assets_dir: Path
    char_assets_dir: Path
    output_dir: Path
    overrides_dir: Path
    help_cache_dir: Path
    subscriptions_path: Path
    push_state_path: Path
    catalog_cache_path: Path
    config_state_path: Path

    @classmethod
    def from_data_dir(cls, data_dir: Path | str) -> RuntimePaths:
        base = Path(data_dir).expanduser().resolve()
        ww = GameRuntimePaths.from_root(base, DEFAULT_GAME_ID)
        return cls(
            data_dir=base,
            games_dir=base / "games",
            chars_dir=ww.chars_dir,
            cards_dir=ww.cards_dir,
            kb_docs_dir=ww.kb_docs_dir,
            assets_dir=ww.assets_dir,
            shared_assets_dir=ww.shared_assets_dir,
            char_assets_dir=ww.char_assets_dir,
            output_dir=base / "output",
            overrides_dir=base / "overrides",
            help_cache_dir=base / "help_cache",
            subscriptions_path=base / "subscriptions.json",
            push_state_path=base / "push_state.json",
            catalog_cache_path=base / "catalog_cache.json",
            config_state_path=base / "config_state.json",
        )

    def for_game(self, game_id: str) -> GameRuntimePaths:
        """返回指定游戏 ID 的独立持久化路径集合。"""
        return GameRuntimePaths.from_root(self.data_dir, game_id)

    def ensure_dirs(self) -> None:
        """确保全局与默认游戏所需的输出与缓存目录存在。"""
        migrate_legacy_plugin_data_dir(self.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        migrate_legacy_ww_layout(self.data_dir)
        for d in (
            self.games_dir,
            self.chars_dir,
            self.cards_dir,
            self.kb_docs_dir,
            self.shared_assets_dir,
            self.char_assets_dir,
            self.output_dir,
            self.overrides_dir,
            self.help_cache_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def get_runtime_paths(
    data_dir: Path | str | None = None,
    *,
    auto_migrate: bool = True,
) -> RuntimePaths:
    """获取当前运行时持久化路径集合，优先使用显式参数，否则按环境解析。"""
    target = resolve_plugin_data_dir() if data_dir is None else data_dir
    paths = RuntimePaths.from_data_dir(target)
    if auto_migrate:
        migrate_legacy_plugin_data_dir(paths.data_dir)
        migrate_legacy_ww_layout(paths.data_dir)
    return paths


PLUGIN_DATA_DIR = resolve_plugin_data_dir()
DATA_DIR = PLUGIN_DATA_DIR
_DEFAULT_PATHS = RuntimePaths.from_data_dir(PLUGIN_DATA_DIR)
DATA_CHARS_DIR = _DEFAULT_PATHS.chars_dir
CARDS_DIR = _DEFAULT_PATHS.cards_dir
KB_DOCS_DIR = _DEFAULT_PATHS.kb_docs_dir
ASSETS_DIR = _DEFAULT_PATHS.assets_dir
SHARED_ASSETS_DIR = _DEFAULT_PATHS.shared_assets_dir
CHAR_ASSETS_DIR = _DEFAULT_PATHS.char_assets_dir
OUTPUT_DIR = _DEFAULT_PATHS.output_dir


def ensure_runtime_dirs(data_dir: Path | str | None = None) -> RuntimePaths:
    """确保运行时所需的输出与缓存目录存在，并返回对应的路径集合。"""
    paths = get_runtime_paths(data_dir)
    paths.ensure_dirs()
    return paths
