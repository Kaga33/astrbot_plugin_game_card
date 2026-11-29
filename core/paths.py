"""插件/工具统一路径常量定义，全部基于运行环境动态解析。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PLUGIN_NAME = "astrbot_plugin_ww_card"
ENV_DATA_DIR = "WW_CARD_DATA_DIR"

# 插件源码根目录（仅存放只读代码、模板、内置别名表与武器类型图标）
ROOT_DIR = Path(__file__).resolve().parent.parent
BUNDLED_DATA_DIR = ROOT_DIR / "data"
ALIASES_PATH = BUNDLED_DATA_DIR / "aliases.json"
BUNDLED_ASSETS_DIR = ROOT_DIR / "assets"
WEAPON_TYPES_DIR = BUNDLED_ASSETS_DIR / "weapon_types"
TEMPLATES_DIR = ROOT_DIR / "templates"
TEMPLATE_PATH = TEMPLATES_DIR / "card.html"


def resolve_plugin_data_dir() -> Path:
    """解析运行时持久化数据目录（始终位于插件源码目录之外）。"""
    env_dir = os.environ.get(ENV_DATA_DIR, "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()

    # 若运行在 AstrBot 标准插件目录 <astrbot>/data/plugins/<plugin_name> 下，
    # 自动映射到 <astrbot>/data/plugin_data/<plugin_name>
    if ROOT_DIR.parent.name == "plugins" and ROOT_DIR.parent.parent.name == "data":
        return (ROOT_DIR.parent.parent / "plugin_data" / PLUGIN_NAME).resolve()

    # 独立工具模式：默认落在当前工作目录下的 data/plugin_data/<plugin_name>
    return (Path.cwd() / "data" / "plugin_data" / PLUGIN_NAME).resolve()


@dataclass(frozen=True)
class RuntimePaths:
    """运行时持久化数据路径集合。"""

    data_dir: Path
    chars_dir: Path
    cards_dir: Path
    kb_docs_dir: Path
    assets_dir: Path
    shared_assets_dir: Path
    char_assets_dir: Path
    output_dir: Path

    @classmethod
    def from_data_dir(cls, data_dir: Path | str) -> RuntimePaths:
        base = Path(data_dir).expanduser().resolve()
        assets_dir = base / "assets"
        return cls(
            data_dir=base,
            chars_dir=base / "chars",
            cards_dir=base / "cards",
            kb_docs_dir=base / "kb_docs",
            assets_dir=assets_dir,
            shared_assets_dir=assets_dir / "shared",
            char_assets_dir=assets_dir / "chars",
            output_dir=base / "output",
        )

    def ensure_dirs(self) -> None:
        """确保运行时所需的输出与缓存目录存在。"""
        for d in (
            self.data_dir,
            self.chars_dir,
            self.cards_dir,
            self.kb_docs_dir,
            self.shared_assets_dir,
            self.char_assets_dir,
            self.output_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def get_runtime_paths(data_dir: Path | str | None = None) -> RuntimePaths:
    """获取当前运行时持久化路径集合，优先使用显式参数，否则按环境解析。"""
    target = resolve_plugin_data_dir() if data_dir is None else data_dir
    return RuntimePaths.from_data_dir(target)


PLUGIN_DATA_DIR = resolve_plugin_data_dir()
DATA_DIR = PLUGIN_DATA_DIR
DATA_CHARS_DIR = PLUGIN_DATA_DIR / "chars"
CARDS_DIR = PLUGIN_DATA_DIR / "cards"
KB_DOCS_DIR = PLUGIN_DATA_DIR / "kb_docs"
ASSETS_DIR = PLUGIN_DATA_DIR / "assets"
SHARED_ASSETS_DIR = ASSETS_DIR / "shared"
CHAR_ASSETS_DIR = ASSETS_DIR / "chars"
OUTPUT_DIR = PLUGIN_DATA_DIR / "output"


def ensure_runtime_dirs(data_dir: Path | str | None = None) -> RuntimePaths:
    """确保运行时所需的输出与缓存目录存在，并返回对应的路径集合。"""
    paths = get_runtime_paths(data_dir)
    paths.ensure_dirs()
    return paths
