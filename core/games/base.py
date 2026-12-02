"""多游戏一图流适配器抽象基类（零 AstrBot 依赖）。"""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, ClassVar

from ..aliases import AliasResolver
from ..models import CatalogEntry, ReadinessResult
from ..paths import ALIASES_PATH, DEFAULT_GAME_ID, TEMPLATES_DIR, GameRuntimePaths


class BaseGameAdapter(ABC):
    """声明式游戏适配器基类；新增游戏只需继承本类并置于 core/games/<game_id>/ 下。"""

    game_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    aliases: ClassVar[tuple[str, ...]] = ()
    template_name: ClassVar[str] = "card_ww.html"
    icon_filename: ClassVar[str] = ""
    default_theme_rgb: ClassVar[str] = "243, 210, 107"
    schema_version: ClassVar[int] = 2

    def get_aliases_paths(self) -> list[Path]:
        """返回该游戏内置别名 JSON 路径列表（子类目录优先，鸣潮兼容 root data/aliases.json）。"""
        mod_file = inspect.getfile(type(self))
        local_aliases = Path(mod_file).resolve().parent / "aliases.json"
        paths: list[Path] = []
        if self.game_id == DEFAULT_GAME_ID and ALIASES_PATH.is_file():
            paths.append(ALIASES_PATH)
        if local_aliases.is_file() and local_aliases not in paths:
            paths.append(local_aliases)
        return paths

    def get_resolver(self) -> AliasResolver:
        """构造绑定当前游戏作用域别名表的 AliasResolver。"""
        return AliasResolver(self.get_aliases_paths())

    def get_template_path(self) -> Path:
        """返回当前游戏对应的 Jinja2 HTML 卡片模板路径。"""
        return TEMPLATES_DIR / self.template_name

    def prepare_render_context(
        self,
        render_ctx: dict[str, Any],
        *,
        game_paths: GameRuntimePaths | None = None,
    ) -> dict[str, Any]:
        """渲染前的模板上下文注入钩子（默认透传，由各游戏按需注入内联图标等）。"""
        return render_ctx

    @abstractmethod
    def probe_catalog(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 15.0,
    ) -> list[CatalogEntry]:
        """阶段一：纯 HTTP 轻量探测角色目录清单（严禁启动 Playwright，零 Token）。"""

    @abstractmethod
    def sync_all(
        self,
        *,
        chars: list[str] | None = None,
        limit: int = 0,
        force: bool = False,
        fix_missing: bool = False,
        render_only: bool = False,
        min_delay: float = 1.5,
        max_delay: float = 3.0,
        data_dir: Path | str | None = None,
        proxy: str | None = None,
    ) -> dict[str, Any]:
        """阶段二：按需抓取并渲染指定或全部角色卡片与 KB 文档。"""

    @abstractmethod
    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        """攻略就绪门控：判断角色攻略核心字段是否齐备，可用于自动推送。"""
