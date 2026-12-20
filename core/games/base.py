"""多游戏一图流适配器抽象基类（零 AstrBot 依赖）。"""

from __future__ import annotations

import inspect
import json
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from ..aliases import AliasResolver, safe_filename
from ..models import CatalogEntry, ReadinessResult
from ..paths import ALIASES_PATH, DEFAULT_GAME_ID, TEMPLATES_DIR, GameRuntimePaths, RuntimePaths, get_runtime_paths
from ..quality import evaluate_card_quality, has_profile_mismatch
from ..renderer import get_template_hash, prepare_portrait_assets_for_render, render_single_json


@dataclass(frozen=True)
class CachedCardState:
    needs_render: bool = False
    needs_profile: bool = False
    mismatched: bool = False


_LOCAL_RENDER_LOCK = threading.Lock()


class BaseGameAdapter(ABC):
    """声明式游戏适配器基类；新增游戏只需继承本类并置于 core/games/<game_id>/ 下。"""

    game_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    aliases: ClassVar[tuple[str, ...]] = ()
    template_name: ClassVar[str] = "card_ww.html"
    icon_filename: ClassVar[str] = ""
    default_theme_rgb: ClassVar[str] = "243, 210, 107"
    schema_version: ClassVar[int] = 2

    def get_aliases_paths(
        self,
        *,
        runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
    ) -> list[Path]:
        """返回别名路径列表（低->高优先级：i18n_terms 英文表 -> 内置 aliases.json -> 运行时 overrides 别名）。"""
        mod_file = inspect.getfile(type(self))
        adapter_dir = Path(mod_file).resolve().parent
        i18n_terms = adapter_dir / "i18n_terms.json"
        local_aliases = adapter_dir / "aliases.json"
        paths: list[Path] = []
        if i18n_terms.is_file():
            paths.append(i18n_terms)
        if self.game_id == DEFAULT_GAME_ID and ALIASES_PATH.is_file():
            paths.append(ALIASES_PATH)
        if local_aliases.is_file() and local_aliases not in paths:
            paths.append(local_aliases)

        if runtime_paths is not None:
            if isinstance(runtime_paths, GameRuntimePaths):
                rt_aliases = runtime_paths.overrides_dir / "aliases.json"
            else:
                rt_aliases = runtime_paths.overrides_dir / self.game_id / "aliases.json"
            if rt_aliases.is_file() and rt_aliases not in paths:
                paths.append(rt_aliases)
        return paths

    def get_resolver(
        self,
        *,
        runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
    ) -> AliasResolver:
        """构造绑定当前游戏作用域别名表的 AliasResolver。"""
        return AliasResolver(self.get_aliases_paths(runtime_paths=runtime_paths))

    def get_template_path(self) -> Path:
        """返回当前游戏对应的 Jinja2 HTML 卡片模板路径。"""
        return TEMPLATES_DIR / self.template_name

    def needs_profile_update(self, char_json: dict[str, Any]) -> bool:
        """旧版资料确有缺口时由适配器标记，不能只因样式变化请求网络。"""
        return False

    def cached_card_state(self, game_paths: GameRuntimePaths, card_path: Path) -> CachedCardState:
        """只检查命中 PNG 的同名 JSON，绝不模糊匹配第二个角色或扫描全库。"""
        path = game_paths.chars_dir / f"{card_path.stem}.json"
        try:
            if not path.is_file() or path.is_symlink() or path.resolve().parent != game_paths.chars_dir.resolve():
                return CachedCardState()
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not (data.get("character") or {}).get("name"):
                return CachedCardState()
            if has_profile_mismatch(self.game_id, data, file_stem=path.stem):
                return CachedCardState(needs_profile=True, mismatched=True)
            if data.keys() <= {"character"}:
                # 部分旧目录只有供别名匹配的姓名索引，无法据此重建攻略。
                return CachedCardState()
            return CachedCardState(
                needs_render=(data.get("meta") or {}).get("template_hash") != get_template_hash(self.get_template_path()),
                needs_profile=self.needs_profile_update(data),
            )
        except (OSError, ValueError, TypeError, AttributeError):
            # 只有 PNG、JSON 已损坏或模板暂不可读时，保留旧卡的可用性。
            return CachedCardState()

    def render_cached_stem(
        self, gp: GameRuntimePaths, stem: str, *, force: bool = False,
    ) -> Path:
        """对已经消歧的同名文件操作。绝不再走别名解析、前缀匹配或网络。"""
        if not stem or stem.startswith(".") or stem != safe_filename(stem) or gp.game_id != self.game_id:
            raise ValueError("本地角色文件名或游戏不匹配")
        jp = gp.chars_dir / f"{stem}.json"
        target = gp.cards_dir / f"{stem}.png"
        with _LOCAL_RENDER_LOCK:
            if not jp.is_file() or jp.is_symlink() or target.is_symlink():
                raise FileNotFoundError("本地角色文件不可用")
            state = self.cached_card_state(gp, target)
            if state.mismatched:
                raise ValueError(f"「{stem}」的本地资料与角色不符，请单独同步该角色。")
            if force or state.needs_render or not target.is_file() or not target.stat().st_size:
                render_single_json(
                    jp, target, data_dir=gp.root_data_dir, game_id=self.game_id, template_name=self.template_name,
                )
            return target

    def ensure_character_card(
        self,
        raw_name: str,
        *,
        force_render: bool = False,
        force_sync: bool = False,
        allow_online_sync: bool = True,
        data_dir: Path | str | None = None,
        proxy: str | None = None,
    ) -> tuple[str, Path]:
        """CLI/API 通用查卡。命中旧模板时单卡离线重绘，不能因此触发同步。"""
        paths = get_runtime_paths(data_dir)
        gp = paths.for_game(self.game_id)
        resolver = self.get_resolver(runtime_paths=paths)
        name, hit, ambiguous = resolver.resolve_card_match(
            raw_name, cards_dir=gp.cards_dir, allow_prefix=True, allow_substring=True,
            fallback_chars_dir=gp.chars_dir,
        )
        if not name:
            raise ValueError("角色名不能为空")
        if ambiguous:
            raise ValueError(f"匹配到多个相似角色：{'、'.join(ambiguous)}，请补充更完整的角色名。")
        if force_sync and not allow_online_sync:
            raise PermissionError("当前未允许在线抓取同步")
        if not force_sync and hit is not None:
            has_png = hit.suffix.lower() == ".png"
            if has_png:
                state = self.cached_card_state(gp, hit)
                if state.mismatched:
                    raise ValueError(f"「{name}」的本地资料与角色不符，请单独同步该角色。")
                if not force_render and not state.needs_render:
                    return name, hit
            try:
                return name, self.render_cached_stem(gp, hit.stem, force=force_render)
            except Exception:
                if (force_render or not has_png or not hit.is_file() or not hit.stat().st_size
                        or self.cached_card_state(gp, hit).mismatched):
                    raise
                return name, hit
        if allow_online_sync:
            self.sync_all(chars=[name], force=force_sync, data_dir=paths.data_dir, proxy=proxy)
            resolved, result = resolver.resolve_card_path(name, cards_dir=gp.cards_dir)
            if result and not self.cached_card_state(gp, result).mismatched:
                return resolved, result
        raise FileNotFoundError(f"未找到角色「{raw_name}」（归一化：{name}）的可用资料或卡片，请先同步该角色。")

    def prepare_render_context(
        self,
        render_ctx: dict[str, Any],
        *,
        game_paths: GameRuntimePaths | None = None,
    ) -> dict[str, Any]:
        """渲染前的模板上下文注入钩子（默认净化立绘留白与抑制同图重影，由各游戏按需扩展）。"""
        allowed_roots = (game_paths.data_dir,) if game_paths is not None else ()
        prepare_portrait_assets_for_render(render_ctx, allowed_roots=allowed_roots)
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

    def evaluate_quality(self, char_json: dict[str, Any]) -> list[str]:
        """统一卡片质量校验钩子：检测英文泄漏、降级标记与关键信息缺失。"""
        return evaluate_card_quality(self.game_id, char_json)
