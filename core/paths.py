"""插件/工具统一路径常量定义，全部基于仓库根目录动态解析。"""

from __future__ import annotations

from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
ALIASES_PATH = DATA_DIR / "aliases.json"
DATA_CHARS_DIR = DATA_DIR / "chars"
CARDS_DIR = ROOT_DIR / "cards"
KB_DOCS_DIR = ROOT_DIR / "kb_docs"
ASSETS_DIR = ROOT_DIR / "assets"
SHARED_ASSETS_DIR = ASSETS_DIR / "shared"
CHAR_ASSETS_DIR = ASSETS_DIR / "chars"
WEAPON_TYPES_DIR = ASSETS_DIR / "weapon_types"
TEMPLATES_DIR = ROOT_DIR / "templates"
TEMPLATE_PATH = TEMPLATES_DIR / "card.html"
OUTPUT_DIR = ROOT_DIR / "output"


def ensure_runtime_dirs() -> None:
    """确保运行时所需的输出与缓存目录存在。"""
    for d in (
        DATA_CHARS_DIR,
        CARDS_DIR,
        KB_DOCS_DIR,
        SHARED_ASSETS_DIR,
        CHAR_ASSETS_DIR,
        OUTPUT_DIR,
    ):
        d.mkdir(parents=True, exist_ok=True)
