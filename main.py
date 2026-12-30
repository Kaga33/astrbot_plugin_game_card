"""多游戏角色高清一图流 - AstrBot 插件入口"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any
from uuid import uuid4

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

try:
    import astrbot.api.message_components as Comp
except ImportError:  # pragma: no cover - test stub fallback
    Comp = None  # type: ignore[assignment]

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    from .core.card_transaction import CardRecoveryError, recover_game
    from .core.games.base import CardDeliveryHeld
    from .core.subscriptions import MAX_PUSH_FAILURES
    from .core.sync_result import SyncSnapshot
    from .core.aliases import MatchResult
    from .core.atlas import AtlasIndex, AtlasQuery, Entry, catalog_rows, selected_path
    from .core.atlas_view import atlas_html
    from .core.choices import CHOICE_TTL, Choice, Menu, Menus, Scope
    from .core.help_card import render_panel
    from .core.lineups import parse_view, plan
    from .core.lineup_view import render_lineups
    from .core.materials import MaterialError, MaterialQuery
    from .core.material_service import MaterialService
    from .core.material_steps import GROUPS, verified_groups
    from .core.material_view import render_materials
    from .core.team_materials import TeamMaterials
    from .core.roster import RosterError, RosterStore, from_menu, resolve_changes, roster_text, save_changes
    from .core.quick_card import parse_mode, quick_html, render_quick, summarize
    from .core.catalog import HIT_TTL, MISS_TTL, CatalogNames, catalog_names
    from .core import (
        DEFAULT_GAME_ID,
        ENV_DATA_DIR,
        ENV_PYTHON,
        LEGACY_ENV_PYTHON,
        PLUGIN_NAME,
        AliasResolver,
        CachedCardState,
        CycleReport,
        GameCheckReport,
        GameProbePlan,
        MultiGameAliasResolver,
        PushStateStore,
        ReadyPushItem,
        RuntimePaths,
        SubscriptionStore,
        UpdateScheduler,
        build_help_html,
        build_help_text,
        can_manage_subscription,
        discover_adapters,
        is_profile_query,
        migrate_legacy_plugin_data_dir,
        normalize_key,
        parse_subscription_targets,
        reconcile_game_list_config,
        render_help_card_png,
        render_single_json,
        resolve_game_id,
        safe_filename,
    )
except ImportError:
    if PLUGIN_DIR not in sys.path:
        sys.path.insert(0, PLUGIN_DIR)
    from core.card_transaction import CardRecoveryError, recover_game
    from core.games.base import CardDeliveryHeld
    from core.subscriptions import MAX_PUSH_FAILURES
    from core.sync_result import SyncSnapshot
    from core.aliases import MatchResult
    from core.atlas import AtlasIndex, AtlasQuery, Entry, catalog_rows, selected_path
    from core.atlas_view import atlas_html
    from core.choices import CHOICE_TTL, Choice, Menu, Menus, Scope
    from core.help_card import render_panel
    from core.lineups import parse_view, plan
    from core.lineup_view import render_lineups
    from core.materials import MaterialError, MaterialQuery
    from core.material_service import MaterialService
    from core.material_steps import GROUPS, verified_groups
    from core.material_view import render_materials
    from core.team_materials import TeamMaterials
    from core.roster import RosterError, RosterStore, from_menu, resolve_changes, roster_text, save_changes
    from core.quick_card import parse_mode, quick_html, render_quick, summarize
    from core.catalog import HIT_TTL, MISS_TTL, CatalogNames, catalog_names
    from core import (
        DEFAULT_GAME_ID,
        ENV_DATA_DIR,
        ENV_PYTHON,
        LEGACY_ENV_PYTHON,
        PLUGIN_NAME,
        AliasResolver,
        CachedCardState,
        CycleReport,
        GameCheckReport,
        GameProbePlan,
        MultiGameAliasResolver,
        PushStateStore,
        ReadyPushItem,
        RuntimePaths,
        SubscriptionStore,
        UpdateScheduler,
        build_help_html,
        build_help_text,
        can_manage_subscription,
        discover_adapters,
        is_profile_query,
        migrate_legacy_plugin_data_dir,
        normalize_key,
        parse_subscription_targets,
        reconcile_game_list_config,
        render_help_card_png,
        render_single_json,
        resolve_game_id,
        safe_filename,
    )

_LEADING_TAG_PREFIX_PATTERN = r"(?:\s*[\[【][^\]】]{1,64}[\]】])*"
_LEADING_TAG_PREFIX_RE = re.compile(rf"^{_LEADING_TAG_PREFIX_PATTERN}\s*")
_CMD_BOUNDARY = r"(?:^|(?<=[\s\]】)）>:：/!！.]))(?:[/!！.]?\s*)?"
_YITULIU_CMD_PATTERN = re.compile(rf"{_CMD_BOUNDARY}一图流(?:\s+|$)")


def _build_multi_query_pattern(adapters: Sequence[Any] | None = None) -> re.Pattern[str]:
    """基于已注册适配器动态构造自然语言查图正则（支持未来新增游戏零改动生效）。"""
    tokens: list[str] = []
    seen: set[str] = set()
    try:
        adapter_list = list(adapters) if adapters is not None else discover_adapters()
    except Exception:
        adapter_list = []

    for adapter in adapter_list:
        raw_tokens = [
            getattr(adapter, "game_id", ""),
            getattr(adapter, "display_name", ""),
            *(getattr(adapter, "aliases", ()) or ()),
        ]
        for tok in raw_tokens:
            t = str(tok or "").strip()
            # 过滤单字别名（如 "绝"），避免自然语言聊天误触发
            if len(t) < 2:
                continue
            low = t.lower()
            if low not in seen:
                seen.add(low)
                tokens.append(t)

    if not tokens:
        # 注册表不可用时不能把普通聊天当作查图指令。
        return re.compile(r"(?!)")
    tokens.sort(key=len, reverse=True)
    alts = "|".join(re.escape(t) for t in tokens)
    return re.compile(
        rf"({alts})\s*的?\s*([a-z0-9-]{{21,64}}|[^，。！？,!?\n]{{1,20}}?)\s*的?\s*一图流",
        re.IGNORECASE,
    )


MULTI_QUERY_PATTERN = _build_multi_query_pattern()
QUERY_PATTERN = MULTI_QUERY_PATTERN
CARD_DIRECT_QUERY_PATTERN = re.compile(
    rf"^{_LEADING_TAG_PREFIX_PATTERN}\s*[/!！.]?(?:card)\s+(?!(?:help|games|subs|sub|unsub|sync)\b)(\S.*)$",
    re.IGNORECASE,
)
_CACHED_SYNC_PYTHON: str | None = None
_HELP_RENDER_OPTIONS: dict[str, Any] = {
    "type": "png",
    "full_page": True,
    "viewport_width": 900,
    "viewport_height": 1400,
    "device_scale_factor_level": "ultra",
}
_HELP_RENDER_MID_OPTIONS: dict[str, Any] = {
    "type": "png",
    "full_page": True,
    "viewport_width": 900,
    "viewport_height": 1400,
}
_HELP_RENDER_COMPAT_OPTIONS: dict[str, Any] = {
    "type": "png",
    "full_page": True,
}


def _strip_leading_identity_tags(text: str) -> str:
    """剥离消息开头的插件身份前缀（如 [主人(123456)] ）。"""
    return _LEADING_TAG_PREFIX_RE.sub("", text, count=1).strip()


def _get_event_message_text(event: AstrMessageEvent) -> str:
    """统一读取事件文本，优先调用 get_message_str() 并回退 message_str。"""
    if hasattr(event, "get_message_str"):
        raw = str(event.get_message_str() or "").strip()
        if raw:
            return raw
    return str(getattr(event, "message_str", "") or "").strip()


def _build_subcmd_patterns(subcommand: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    escaped = re.escape(subcommand)
    primary = re.compile(rf"{_CMD_BOUNDARY}(?:card|一图流)\s+{escaped}\b\s*", re.IGNORECASE)
    fallback = re.compile(rf"{_CMD_BOUNDARY}{escaped}\b\s*", re.IGNORECASE)
    return primary, fallback


_SUB_PATTERNS = _build_subcmd_patterns("sub")
_UNSUB_PATTERNS = _build_subcmd_patterns("unsub")
_SYNC_PATTERNS = _build_subcmd_patterns("sync")
_HELP_PATTERNS = _build_subcmd_patterns("help")


def _extract_command_tail(
    event: AstrMessageEvent,
    patterns: Sequence[re.Pattern[str]],
) -> str:
    raw = _strip_leading_identity_tags(_get_event_message_text(event))
    if not raw:
        return ""
    for pattern in patterns:
        match = pattern.search(raw)
        if match is not None:
            return raw[match.end() :].strip()
    return ""


def _extract_yituliu_tail(event: AstrMessageEvent) -> str:
    """提取 /一图流 指令后的参数，兼容前置插件注入的身份标签。"""
    raw = _strip_leading_identity_tags(_get_event_message_text(event))
    if not raw:
        return ""
    match = _YITULIU_CMD_PATTERN.search(raw)
    if match is not None:
        return raw[match.end() :].strip()
    return re.sub(r"^[/!！.]?一图流\s*", "", raw, count=1).strip()


def _parse_int_config(raw: Any, default: int, *, min_value: int = 0) -> int:
    if raw is None or isinstance(raw, bool):
        return max(min_value, default)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return max(min_value, default)
    return max(min_value, value)


def _parse_optional_game_list_config(raw: Any) -> list[str] | None:
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
        return items if items else None
    if isinstance(raw, str) and raw.strip():
        items = [x.strip() for x in re.split(r"[\s,，、]+", raw) if x.strip()]
        return items if items else None
    return None


def _has_existing_runtime_data(paths: RuntimePaths) -> bool:
    for p in (paths.push_state_path, paths.subscriptions_path, paths.catalog_cache_path):
        if p.is_file() and p.stat().st_size > 0:
            return True
    if paths.games_dir.is_dir():
        for game_dir in paths.games_dir.iterdir():
            if not game_dir.is_dir():
                continue
            cards_dir = game_dir / "cards"
            chars_dir = game_dir / "chars"
            if cards_dir.is_dir() and next(cards_dir.glob("*.png"), None) is not None:
                return True
            if chars_dir.is_dir() and next(chars_dir.glob("*.json"), None) is not None:
                return True
    return False


def _python_has_runtime(exe: str) -> bool:
    if not exe or not os.path.isfile(exe):
        return False
    probe = (
        "import os, jinja2, PIL; "
        "from playwright.sync_api import sync_playwright; "
        "p = sync_playwright().start(); "
        "ok = os.path.isfile(p.chromium.executable_path); "
        "p.stop(); "
        "raise SystemExit(0 if ok else 1)"
    )
    try:
        res = subprocess.run(
            [exe, "-c", probe],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        return res.returncode == 0
    except Exception:
        return False


def _discover_python_candidates(configured_python: str = "") -> list[str]:
    """按优先级收集可能已安装 Playwright Chromium 运行时的 Python 路径。"""
    candidates: list[str] = []

    def _add(path: str | None) -> None:
        cleaned = str(path or "").strip()
        if cleaned and os.path.isfile(cleaned) and cleaned not in candidates:
            candidates.append(cleaned)

    _add(configured_python)
    _add(os.environ.get(ENV_PYTHON))
    _add(os.environ.get(LEGACY_ENV_PYTHON))
    _add(sys.executable)
    _add(shutil.which("python3"))
    _add(shutil.which("python"))

    if os.name == "nt":
        py_launcher = shutil.which("py")
        if py_launcher:
            try:
                out = subprocess.check_output(
                    [py_launcher, "-3", "-c", "import sys; print(sys.executable)"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5,
                ).strip()
                _add(out)
            except Exception:
                pass

    return candidates


_SYNC_BUSY = "后台正在执行同步任务，请稍后再试"


def _select_sync_python(configured_python: str = "") -> str:
    """选择已就绪 jinja2、Pillow 与 Playwright Chromium 的 Python 解释器。"""
    global _CACHED_SYNC_PYTHON
    if configured_python and configured_python == _CACHED_SYNC_PYTHON and os.path.isfile(configured_python):
        return configured_python
    if configured_python and os.path.isfile(configured_python) and _python_has_runtime(configured_python):
        _CACHED_SYNC_PYTHON = configured_python
        return configured_python
    if _CACHED_SYNC_PYTHON and os.path.isfile(_CACHED_SYNC_PYTHON):
        return _CACHED_SYNC_PYTHON
    for candidate in _discover_python_candidates(configured_python):
        if _python_has_runtime(candidate):
            _CACHED_SYNC_PYTHON = candidate
            return candidate
    return sys.executable


def _extract_sender_role(event: Any) -> str:
    msg_obj = getattr(event, "message_obj", None)
    sender = getattr(msg_obj, "sender", None) if msg_obj is not None else None
    role = getattr(sender, "role", None) if sender is not None else None
    if role:
        return str(role)
    raw_msg = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
    if isinstance(raw_msg, dict):
        raw_sender = raw_msg.get("sender")
        if isinstance(raw_sender, dict) and raw_sender.get("role"):
            return str(raw_sender["role"])
    return ""


def _handle_card_errors(handler):
    @wraps(handler)
    async def wrapped(self, event, *args, **kwargs):
        try:
            async for result in handler(self, event, *args, **kwargs):
                yield result
        except (CardDeliveryHeld, RosterError, MaterialError) as exc:
            event.stop_event()
            yield event.plain_result(str(exc))
        except CardRecoveryError as exc:
            logger.error(f"[game_card] 卡片恢复未完成，暂停读取: {exc}")
            event.stop_event()
            yield event.plain_result("卡片恢复未完成，已暂停读取。请联系管理员检查卡片目录。")
    return wrapped


def _build_push_message_chain(text: str, image_path: Path, image: bytes) -> MessageChain:
    chain = MessageChain().message(text)
    path_str = str(image_path)
    if hasattr(getattr(Comp, "Image", None), "fromBytes") and hasattr(chain, "chain"):
        chain.chain.append(Comp.Image.fromBytes(image))
    elif hasattr(chain, "file_image"):
        chain.file_image(path_str)
    elif Comp is not None and hasattr(Comp, "Image") and hasattr(chain, "chain"):
        chain.chain.append(Comp.Image.fromFileSystem(path_str))
    return chain


class GameCardPlugin(Star):
    """多游戏角色一图流查图、自动巡检与就绪推送插件。"""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self._raw_config = config
        self.config: dict[str, Any] = dict(config) if config else {}
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        migrate_legacy_plugin_data_dir(self.data_dir, logger=logger)
        self.paths = RuntimePaths.from_data_dir(self.data_dir)
        self.paths.ensure_dirs()

        def _log_corrupt_state(src: Path, backup: Path | None, reason: str) -> None:
            logger.error(
                f"[game_card] 状态文件损坏已备份并重置: {src} -> {backup or '备份失败'} ({reason})"
            )

        self.sub_store = SubscriptionStore(self.paths.subscriptions_path, on_corrupt=_log_corrupt_state)
        self.push_state = PushStateStore(self.paths.push_state_path, on_corrupt=_log_corrupt_state)

        self.adapters = discover_adapters()
        registered_ids = [a.game_id for a in self.adapters]
        for game_id in registered_ids:
            try:
                recover_game(self.paths.for_game(game_id))
            except (CardRecoveryError, OSError, ValueError) as exc:
                logger.error(f"[game_card] {game_id} 卡片恢复未完成，保留现场: {exc}")
        reconciled = reconcile_game_list_config(
            registered_ids=registered_ids,
            configured_enabled=_parse_optional_game_list_config(self.config.get("enabled_games")),
            configured_default=_parse_optional_game_list_config(self.config.get("default_games")),
            state_path=self.paths.config_state_path,
            push_state_games=self.push_state.list_tracked_games(),
            has_existing_runtime_data=_has_existing_runtime_data(self.paths),
            on_corrupt=_log_corrupt_state,
        )
        self.enabled_games = reconciled.enabled_games or list(registered_ids)
        self.default_games = reconciled.default_games or list(self.enabled_games)

        if reconciled.enabled_mutated or reconciled.default_mutated:
            if reconciled.enabled_mutated:
                self.config["enabled_games"] = list(self.enabled_games)
            if reconciled.default_mutated:
                self.config["default_games"] = list(self.default_games)
            if self._raw_config is not None:
                try:
                    if reconciled.enabled_mutated:
                        self._raw_config["enabled_games"] = list(self.enabled_games)
                    if reconciled.default_mutated:
                        self._raw_config["default_games"] = list(self.default_games)
                    save_fn = getattr(self._raw_config, "save_config", None)
                    if callable(save_fn):
                        save_fn()
                except Exception as exc:
                    logger.warning(f"[game_card] 回写升级后的游戏列表配置失败: {exc}")
            logger.info(
                f"[game_card] 检测到版本新增游戏 {reconciled.newly_added_games}，已自动合入配置: "
                f"enabled_games={self.enabled_games}, default_games={self.default_games}"
            )

        self.enable_auto_sync = bool(self.config.get("enable_auto_sync", True))
        self.sync_interval_minutes = _parse_int_config(
            self.config.get("sync_interval_minutes", 240), 240, min_value=30
        )
        self.enable_push = bool(self.config.get("enable_push", True))
        self.push_readiness_required = bool(self.config.get("push_readiness_required", True))
        self.enable_on_demand_sync = bool(self.config.get("enable_on_demand_sync", True))
        self.http_proxy = str(self.config.get("http_proxy") or "").strip()
        self.sync_python_path = str(self.config.get("sync_python_path") or "").strip()

        self.multi_resolver = MultiGameAliasResolver.from_adapters(self.adapters, runtime_paths=self.paths)
        self.resolver = self.multi_resolver.get_resolver(DEFAULT_GAME_ID)
        self._multi_query_pattern = _build_multi_query_pattern(self.adapters)

        self._sync_lock = asyncio.Lock()
        self._push_lock = asyncio.Lock()
        self._render_lock = asyncio.Lock()
        self._render_backoff: dict[tuple[str, str], float] = {}
        self._profile_repairs: dict[str, dict[str, None]] = {}
        self._profile_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._profile_backoff: dict[tuple[str, str], float] = {}
        self._sync_task: asyncio.Task[Any] | None = None
        self._patrol_task: asyncio.Task[Any] | None = None
        self._sync_proc: asyncio.subprocess.Process | None = None
        self._active_async_procs: set[asyncio.subprocess.Process] = set()
        self._active_sync_procs: set[subprocess.Popen[Any]] = set()
        self._active_sync_procs_lock = threading.Lock()
        self._manual_sync_game_timeout: float = 1800.0
        self._on_demand_sync_timeout: float = 180.0
        self._patrol_sync_timeout: float = 600.0
        self._help_subproc_timeout: float = 60.0
        self._on_demand_lock_wait: float = 3.0
        self._catalog_name_cache: dict[str, tuple[float, list[str], dict[str, str]]] = {}
        self._atlas_catalog: dict[str, tuple[Entry, ...]] = {}
        self._atlas_indices: dict[str, AtlasIndex] = {}
        self._atlas_workers: dict[str, asyncio.Task[None]] = {}
        self._avatar_slots = asyncio.Semaphore(4)
        self._menus = Menus()
        self._rosters = RosterStore(self.paths)
        self._team_materials = TeamMaterials(self._rosters, self._atlas_indices, self._catalog_previews)
        self._materials = MaterialService(
            self.paths, self.multi_resolver, self.adapters, self._menus, self._catalog_previews, self._team_materials,
        )
        self._catalog_slots = asyncio.Semaphore(3)
        self._catalog_query_timeout = 12.0
        self._catalog_probe_inflight: dict[str, asyncio.Task[CatalogNames]] = {}
        self._in_flight_chars: set[tuple[str, str]] = set()

        logger.info(
            f"[game_card] 已加载 {len(self.adapters)} 款游戏适配器 ({', '.join(self.enabled_games)})，"
            f"持久化数据目录: {self.paths.data_dir}"
        )

        if self.enable_auto_sync:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                self._ensure_patrol_task()

    def _ensure_patrol_task(self) -> None:
        if self.enable_auto_sync and (self._patrol_task is None or self._patrol_task.done()):
            self._patrol_task = asyncio.create_task(self._patrol_loop())

    async def initialize(self) -> None:
        self._ensure_patrol_task()

    def _adapter_display_map(self) -> dict[str, str]:
        return {a.game_id: a.display_name for a in self.adapters}

    def _format_games_label(self, game_ids: Sequence[str]) -> str:
        names = self._adapter_display_map()
        return "、".join(f"{names.get(g, g)}({g})" for g in game_ids)

    def _load_aliases(self) -> None:
        try:
            counts = self.multi_resolver.reload_all()
            logger.info(f"[game_card] 已重载多游戏别名映射: {counts}")
        except Exception as e:
            logger.error(f"[game_card] 重载别名文件失败: {e}")

    def _resolve_card_match(
        self,
        raw_name: str,
        game_id: str = DEFAULT_GAME_ID,
        *,
        allow_prefix: bool = True,
        allow_substring: bool = False,
    ) -> tuple[str, str | None, list[str]]:
        """合并本地 PNG 与 JSON 名单，先消歧再决定是否补绘。"""
        canonical, path, ambiguous = self.multi_resolver.resolve_card_match(
            game_id,
            raw_name,
            self.paths,
            include_json=True,
            allow_prefix=allow_prefix,
            allow_substring=allow_substring,
        )
        return canonical, str(path) if path else None, ambiguous

    def _resolve_card_path(
        self,
        raw_name: str,
        game_id: str = DEFAULT_GAME_ID,
    ) -> tuple[str, str | None]:
        """将输入角色名/外号归一化并定位本地卡片 PNG 绝对路径。"""
        canonical, path = self.multi_resolver.resolve_card_path(game_id, raw_name, self.paths)
        return canonical, str(path) if path else None

    def _get_adapter(self, game_id: str) -> Any | None:
        for adapter in self.adapters:
            if adapter.game_id == game_id:
                return adapter
        return None

    async def _lookup_catalog_entry_match(
        self,
        game_id: str,
        raw_or_canonical: str,
        *,
        allow_prefix: bool = True,
        allow_substring: bool = False,
    ) -> tuple[str | None, list[str]]:
        match = await self._catalog_match(
            game_id, raw_or_canonical, allow_prefix=allow_prefix, allow_substring=allow_substring,
        )
        return (match.canonical, match.ambiguous) if match else (None, [])

    async def _catalog_match(
        self,
        game_id: str,
        raw_or_canonical: str,
        *,
        allow_prefix: bool = True,
        allow_substring: bool = False,
    ) -> MatchResult | None:
        """阶段一纯 HTTP 目录探测多级匹配官方标准角色名（带 600s 内存缓存与 60s 未命中冷却）。"""
        adapter = self._get_adapter(game_id)
        if adapter is None:
            return None
        query = (raw_or_canonical or "").strip()
        if not query:
            return None

        resolver = self.multi_resolver.get_resolver(game_id)
        now = time.monotonic()
        cached = self._catalog_name_cache.get(game_id)
        if cached is not None:
            fetched_at, cached_names, cached_en = cached
            if (now - fetched_at) < HIT_TTL:
                res = resolver.match_candidates(
                    query,
                    cached_names,
                    en_names=cached_en,
                    allow_prefix=allow_prefix,
                    allow_substring=allow_substring,
                )
                if res.canonical or res.ambiguous or now - fetched_at < MISS_TTL:
                    return res

        fresh_names, fresh_en = await self._refresh_catalog(game_id)
        res = resolver.match_candidates(
            query,
            fresh_names,
            en_names=fresh_en,
            allow_prefix=allow_prefix,
            allow_substring=allow_substring,
        )
        return res if fresh_names else None

    async def _refresh_catalog(self, game_id: str) -> CatalogNames:
        """查名、选角与在线图鉴复用同一次纯 HTTP 目录请求。"""
        adapter = self._get_adapter(game_id)
        if adapter is None:
            return [], {}

        async def fetch_names() -> CatalogNames:
            try:
                async with self._catalog_slots:
                    entries = await asyncio.to_thread(
                        adapter.query_catalog, runtime_paths=self.paths, proxy=self.http_proxy or None,
                    )
                names, english = catalog_names(entries)
                self._atlas_catalog[game_id] = catalog_rows(entries)
                if names:
                    self._catalog_name_cache[game_id] = (time.monotonic(), names, english)
                else:
                    self._catalog_name_cache.pop(game_id, None)
                return names, english
            except (ValueError, RuntimeError) as exc:
                self._catalog_name_cache.pop(game_id, None)
                self._atlas_catalog.pop(game_id, None)
                logger.warning(f"[game_card] {game_id} 本轮目录校验失败：{exc}")
                return [], {}
            except Exception as exc:
                logger.warning(f"[game_card] 阶段一目录探测 {game_id} 失败: {exc}")
                return [], {}
            finally:
                if self._catalog_probe_inflight.get(game_id) is asyncio.current_task():
                    self._catalog_probe_inflight.pop(game_id, None)

        probe = self._catalog_probe_inflight.get(game_id)
        if probe is None or probe.done():
            probe = asyncio.create_task(fetch_names())
            self._catalog_probe_inflight[game_id] = probe
        # 任一提问者离开都不应取消同游戏其他会话共用的目录探测。
        return await asyncio.shield(probe)

    async def _lookup_catalog_entry_name(self, game_id: str, canonical: str) -> str | None:
        """阶段一纯 HTTP 目录探测查找官方标准角色名（兼容旧签名）。"""
        matched, _ = await self._lookup_catalog_entry_match(game_id, canonical)
        return matched

    async def _repair_profile(self, game_id: str, card: Path) -> None:
        """只补当前命中的旧角色。目录探测不持同步锁，失败不推进样式指纹。"""
        key = (game_id, card.stem)
        adapter = self._get_adapter(game_id)
        gp = self.paths.for_game(game_id)
        try:
            name, ambiguous = await self._lookup_catalog_entry_match(
                game_id, card.stem, allow_prefix=False, allow_substring=False,
            )
            if not name or ambiguous or safe_filename(name).casefold() != card.stem.casefold():
                logger.warning(f"[game_card] 旧卡补档未命中同名目录项 ({game_id}/{card.stem})")
            elif (game_id, name) in self._in_flight_chars or self._is_sync_lock_busy():
                return
            elif adapter.allows_card_delivery(name, self.paths) and adapter.cached_card_state(gp, card).repair_on_query:
                self._in_flight_chars.add((game_id, name))
                try:
                    ok, detail = await self._sync_single_char_subprocess(game_id, name)
                    if not ok and detail == _SYNC_BUSY:
                        return
                    if not ok:
                        logger.warning(f"[game_card] 旧卡补档失败 ({game_id}/{name}) {detail}")
                finally:
                    self._in_flight_chars.discard((game_id, name))
        except Exception as exc:
            logger.warning(f"[game_card] 无法补齐旧卡 ({game_id}/{card.stem}) {exc}")
        finally:
            self._profile_tasks.pop(key, None)

        # 退出码为 0 也可能没有更新目标。重新读取同名资料，绝不靠模板版本推断补齐成功。
        if adapter.cached_card_state(gp, card).repair_on_query:
            now = time.monotonic()
            self._profile_backoff = {k: t for k, t in self._profile_backoff.items() if t > now}
            self._profile_backoff[key] = now + 300

    def _profile_task(self, game_id: str, card: Path) -> tuple[asyncio.Task[None] | None, bool]:
        key = (game_id, card.stem)
        if key in self._profile_tasks:
            return self._profile_tasks[key], False
        if self._is_sync_lock_busy() or self._profile_backoff.get(key, 0) > time.monotonic():
            return None, False
        task = asyncio.create_task(self._repair_profile(game_id, card))
        self._profile_tasks[key] = task
        return task, True

    async def _refresh_cached_card(
        self, game_id: str, card: Path, *, preserve_incomplete: bool = False,
        state: CachedCardState | None = None,
    ) -> bool:
        """按需升级已命中的单张旧图。返回 False 表示有明确错配，禁止发送。"""
        adapter = self._get_adapter(game_id)
        if adapter is None:
            return True
        gp = self.paths.for_game(game_id)
        key = (game_id, card.stem)
        state = state or adapter.cached_card_state(gp, card)
        if not state.needs_profile or state.profile_checked_recently:
            self._profile_repairs.get(game_id, {}).pop(card.stem, None)
            self._profile_backoff.pop(key, None)
        elif self.enable_auto_sync and game_id in self.enabled_games:
            pending = self._profile_repairs.setdefault(game_id, {})
            if len(pending) < 32:
                pending[card.stem] = None
        if state.mismatched:
            return False
        if state.index_only:
            return True  # 只允许复用仍存在的原图，缺图由查询入口给出补档提示。
        if (preserve_incomplete and state.needs_profile and not state.review_recommendations
                and card.is_file() and card.stat().st_size):
            return True
        if ((not state.needs_render and card.is_file() and card.stat().st_size)
                or self._render_backoff.get(key, 0) > time.monotonic()):
            return True

        # 一次只启动一个离线浏览器。排队过久时先发旧图，下一次命中仍可升级。
        try:
            if self._render_lock.locked():
                await asyncio.wait_for(self._render_lock.acquire(), timeout=8)
            else:
                await self._render_lock.acquire()
        except asyncio.TimeoutError:
            return True
        try:
            state = await asyncio.to_thread(adapter.cached_card_state, gp, card)
            if state.mismatched:
                return False
            if state.index_only:
                return True
            missing = not card.is_file() or not card.stat().st_size
            if (not missing and not state.needs_render) or self._render_backoff.get(key, 0) > time.monotonic():
                return True
            try:
                # 单独安装的渲染解释器也负责缺图补绘。兼容原来宿主可直接渲染的安装。
                if missing and not (self.sync_python_path or os.environ.get(ENV_PYTHON) or os.environ.get(LEGACY_ENV_PYTHON)):
                    try:
                        await asyncio.to_thread(
                            render_single_json, gp.chars_dir / f"{card.stem}.json", card,
                            data_dir=self.paths.data_dir, game_id=game_id, template_name=adapter.template_name,
                        )
                        ok, detail = True, ""
                    except (ImportError, OSError):
                        ok, detail = await self._run_card_subprocess(game_id, card.stem, offline=True)
                else:
                    ok, detail = await self._run_card_subprocess(game_id, card.stem, offline=True)
            except Exception as exc:
                ok, detail = False, str(exc)
            current = await asyncio.to_thread(adapter.cached_card_state, gp, card)
            if not ok or current.needs_render or not card.is_file() or not card.stat().st_size:
                now = time.monotonic()
                self._render_backoff = {k: t for k, t in self._render_backoff.items() if t > now}
                self._render_backoff[key] = now + 300
                logger.warning(f"[game_card] 离线渲染未完成，保留现有文件 ({game_id}/{card.stem}) {detail}")
            else:
                self._render_backoff.pop(key, None)
            return not current.mismatched
        finally:
            self._render_lock.release()

    def _is_sync_lock_busy(self) -> bool:
        return bool(self._sync_lock.locked()) if hasattr(self._sync_lock, "locked") else False

    async def _acquire_sync_lock_with_timeout(self, timeout: float) -> bool:
        if hasattr(self._sync_lock, "acquire"):
            try:
                await asyncio.wait_for(self._sync_lock.acquire(), timeout=timeout)
                return True
            except asyncio.TimeoutError:
                return False
        await self._sync_lock.__aenter__()
        return True

    async def _release_sync_lock(self) -> None:
        if hasattr(self._sync_lock, "release"):
            self._sync_lock.release()
        else:
            await self._sync_lock.__aexit__(None, None, None)

    async def _terminate_async_proc(
        self,
        proc: asyncio.subprocess.Process | None,
        *,
        grace: float = 3.0,
    ) -> None:
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
        except (ProcessLookupError, OSError):
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
            return
        except asyncio.TimeoutError:
            pass
        except Exception:
            return
        if proc.returncode is None:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                pass

    @staticmethod
    def _terminate_sync_proc(proc: subprocess.Popen[Any] | None, *, grace: float = 3.0) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            return
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            return
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                return
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass

    async def _sync_single_char_subprocess(
        self, game_id: str, char_name: str, *, exact_refresh: bool = False,
    ) -> tuple[bool, str]:
        """在外部 Playwright Python 子进程中同步并渲染指定单个角色。"""
        acquired = await self._acquire_sync_lock_with_timeout(self._on_demand_lock_wait)
        if not acquired:
            return False, _SYNC_BUSY
        try:
            if exact_refresh:
                return await self._run_card_subprocess(game_id, char_name, offline=False, exact_refresh=True)
            return await self._run_card_subprocess(game_id, char_name, offline=False)
        finally:
            await self._release_sync_lock()

    async def _run_card_subprocess(
        self, game_id: str, char_name: str, *, offline: bool, exact_refresh: bool = False,
    ) -> tuple[bool, str]:
        self.paths.ensure_dirs()
        py_exe = await asyncio.to_thread(_select_sync_python, self.sync_python_path)
        cmd = [py_exe, "cli.py", "--game", game_id]
        if offline:
            cmd.extend(["--offline", f"--render-cached={char_name}"])
        elif exact_refresh:
            cmd.extend(["--sync", "--force", f"--exact-char={char_name}"])
        else:
            cmd.extend(["--sync", "--char", char_name])
        if not offline and self.http_proxy:
            cmd.extend(["--proxy", self.http_proxy])

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env[ENV_DATA_DIR] = str(self.paths.data_dir)

        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=PLUGIN_DIR,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            self._active_async_procs.add(proc)
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=45.0 if offline else self._on_demand_sync_timeout
            )
        except asyncio.TimeoutError:
            await self._terminate_async_proc(proc)
            return False, "离线渲染超时" if offline else "同步超时"
        except asyncio.CancelledError:
            await self._terminate_async_proc(proc)
            raise
        except Exception as exc:
            await self._terminate_async_proc(proc)
            logger.warning(f"[game_card] 单卡子进程异常 ({game_id}/{char_name}): {exc}")
            return False, str(exc)
        finally:
            if proc is not None:
                self._active_async_procs.discard(proc)

        stdout_text = stdout_b.decode("utf-8", errors="replace")
        stderr_text = stderr_b.decode("utf-8", errors="replace")
        if proc.returncode == 0:
            if not offline:
                self._load_aliases()
            return True, ""
        err_tail = self._extract_sync_error_summary(stdout_text, stderr_text)
        logger.warning(f"[game_card] 单卡任务 {game_id}/{char_name} 返回 {proc.returncode}: {err_tail}")
        return False, err_tail

    async def _card_image_result(self, event: AstrMessageEvent, game_id: str, png: Path):
        adapter = self._get_adapter(game_id)
        if adapter is None:
            raise CardRecoveryError("未找到角色所属游戏")
        data = await asyncio.to_thread(adapter.load_card_image, self.paths.for_game(game_id), png)
        if hasattr(getattr(Comp, "Image", None), "fromBytes") and hasattr(event, "chain_result"):
            return event.chain_result([Comp.Image.fromBytes(data)])
        return event.image_result(str(png))

    async def _reply_card_with_on_demand(
        self,
        event: AstrMessageEvent,
        game_id: str,
        raw_name: str,
        *,
        not_found_text: str,
        allow_substring: bool = False,
        hit: tuple[str, str] | None = None,
        catalog_name: str | None = None,
    ) -> Any:
        """统一查图管线。命中旧资料先按需补齐，资料完好时只在样式过期或缺图时重绘。"""
        gname = self._adapter_display_map().get(game_id, game_id)
        if hit is not None:
            canonical, card_path = hit
            ambiguous = []
        elif catalog_name:
            canonical, card_path, ambiguous = catalog_name, None, []
        else:
            canonical, card_path, ambiguous = self._resolve_card_match(
                raw_name, game_id=game_id, allow_prefix=True, allow_substring=allow_substring,
            )
        if ambiguous:
            event.stop_event()
            yield event.plain_result(self._choice_text(
                event, raw_name, [], {game_id: ambiguous}, online=False,
                heading=f"在《{gname}》中找到多个相似角色，请补充更完整的角色名或选择：",
            ))
            return

        matched_name, cat_amb = catalog_name, []
        resolver = self.multi_resolver.get_resolver(game_id)
        can_sync = (self.enable_on_demand_sync and game_id in self.enabled_games
                    and is_profile_query(raw_name, resolver))
        if not card_path and can_sync:
            if not matched_name:
                matched_name, cat_amb = await self._lookup_catalog_entry_match(
                    game_id, raw_name, allow_prefix=True, allow_substring=allow_substring,
                )
            if matched_name:
                # 目录可能补充了英文别名，探测期间也可能有其他请求写入。仅复核确切同名资料，
                # 复用下方补档与重绘流程，不再用目录名做第二次前缀匹配。
                gp = self.paths.for_game(game_id)
                _, cached = SyncSnapshot.read(gp, matched_name)
                if cached:
                    canonical = matched_name
                    card_path = str(gp.cards_dir / f"{safe_filename(matched_name)}.png")
        if card_path:
            local = Path(card_path)
            png = self.paths.for_game(game_id).cards_dir / f"{local.stem}.png" if local.suffix.lower() == ".json" else local
            adapter = self._get_adapter(game_id)
            if adapter:
                if can_sync and adapter.is_catalog_preview(png.stem, self.paths):
                    await self._lookup_catalog_entry_match(game_id, png.stem, allow_prefix=False)
                adapter.check_card_delivery(png.stem, self.paths)
            state = adapter.cached_card_state(self.paths.for_game(game_id), png) if adapter else None
            repair = bool(can_sync and not png.is_symlink() and state and state.repair_on_query)
            announced = False
            if repair:
                task, owner = self._profile_task(game_id, png)
                if task:
                    if owner:
                        _, pending = await asyncio.wait({task}, timeout=2.0)
                        if pending:
                            event.stop_event()
                            announced = True
                            yield event.plain_result(f"正在补齐《{gname}》「{canonical}」的旧卡资料，请稍候…")
                    await asyncio.shield(task)
                    adapter.check_card_delivery(png.stem, self.paths)
                    state = adapter.cached_card_state(self.paths.for_game(game_id), png)
            if await self._refresh_cached_card(game_id, png, preserve_incomplete=repair, state=state):
                if not announced:
                    event.stop_event()
                if png.is_file() and png.stat().st_size and not png.is_symlink():
                    logger.info(f"[game_card] 命中查询({game_id}): {raw_name} -> {canonical} ({png})")
                    yield await self._card_image_result(event, game_id, png)
                elif state and state.index_only:
                    if game_id not in self.enabled_games:
                        yield event.plain_result(f"《{gname}》当前未启用，「{canonical}」仅有姓名索引，无法生成卡片。")
                    else:
                        yield event.plain_result(
                            f"「{canonical}」仅有姓名索引，缺少可用卡片和档案。请稍后重试或请管理员同步该角色。"
                        )
                else:
                    yield event.plain_result(f"「{canonical}」已有本地资料，暂时无法生成卡片，请稍后再试或检查渲染环境。")
                return
            # 确认串角后不再用这份 JSON 补绘，仍走下方启用、噪音和阶段一目录门控。
            raw_name = canonical
            not_found_text = f"「{canonical}」的本地资料与角色不符，已暂停发送。管理员可执行 /card sync {game_id} fix 补齐。"

        if game_id not in self.enabled_games:
            event.stop_event()
            if card_path:
                yield event.plain_result(f"《{gname}》当前未启用，「{canonical}」原卡存在资料错配，已暂停发送。")
                return
            yield event.plain_result(
                f"《{gname}》({game_id}) 当前未启用，且本地尚无角色「{raw_name}」的缓存卡片。\n"
                f"请在 AstrBot 插件配置 enabled_games 中加入 {game_id} 并重载插件后再试。"
            )
            return

        if can_sync and (not card_path or is_profile_query(raw_name, resolver)):
            if card_path and not matched_name:
                matched_name, cat_amb = await self._lookup_catalog_entry_match(
                    game_id, raw_name, allow_prefix=False, allow_substring=False,
                )
            if card_path and matched_name and normalize_key(matched_name) != normalize_key(canonical):
                matched_name = None
            if cat_amb:
                event.stop_event()
                yield event.plain_result(self._choice_text(
                    event, raw_name, [], {game_id: cat_amb}, online=True,
                    heading=f"在《{gname}》目录中找到多个相似角色，请补充更完整的角色名或选择：",
                ))
                return
            if matched_name:
                # 旧的内存目录命中也要服从其他进程刚记录的国服改期。
                adapter = self._get_adapter(game_id)
                if adapter:
                    adapter.check_card_delivery(matched_name, self.paths)
                key = (game_id, matched_name)
                if key in self._in_flight_chars:
                    event.stop_event()
                    yield event.plain_result(
                        f"《{gname}》角色「{matched_name}」正在同步生成中，请稍后再试。"
                    )
                    return

                if self._is_sync_lock_busy():
                    event.stop_event()
                    yield event.plain_result(
                        f"后台正在执行同步/巡检任务，请稍后再查询《{gname}》角色「{matched_name}」。"
                    )
                    return

                self._in_flight_chars.add(key)
                try:
                    event.stop_event()
                    reason = "本地资料需要校正" if card_path else "本地尚未缓存"
                    yield event.plain_result(f"{reason}，正在按需联网同步《{gname}》角色「{matched_name}」并生成一图流，请稍候…")
                    gp = self.paths.for_game(game_id)
                    previous, _ = SyncSnapshot.read(gp, matched_name)
                    ok, err_tail = await self._sync_single_char_subprocess(game_id, matched_name)
                finally:
                    self._in_flight_chars.discard(key)

                if adapter:
                    adapter.check_card_delivery(matched_name, self.paths)
                current, data = SyncSnapshot.read(gp, matched_name)
                new_card_path = gp.cards_dir / f"{safe_filename(matched_name)}.png"
                if (ok and data and current.refreshed(previous)
                        and await self._refresh_cached_card(game_id, new_card_path)):
                    logger.info(
                        f"[game_card] 按需同步成功({game_id}): {raw_name} -> {matched_name} ({new_card_path})"
                    )
                    yield await self._card_image_result(event, game_id, new_card_path)
                    return

                detail = f"（{err_tail}）" if err_tail else ""
                yield event.plain_result(
                    f"按需同步《{gname}》角色「{matched_name}」失败{detail}，请稍后再试或联系管理员执行 /card sync {game_id}。"
                )
                return

        event.stop_event()
        self._check_missing_card(game_id, raw_name)
        yield event.plain_result(not_found_text)

    def _check_subscription_permission(self, event: AstrMessageEvent) -> bool:
        is_private = bool(event.is_private_chat()) if hasattr(event, "is_private_chat") else False
        is_bot_admin = bool(event.is_admin()) if hasattr(event, "is_admin") else False
        sender_role = _extract_sender_role(event)
        return can_manage_subscription(
            is_private=is_private,
            is_bot_admin=is_bot_admin,
            sender_role=sender_role,
        )

    def _subprocess_sync_executor(
        self,
        adapter: Any,
        char_names: list[str],
        *,
        data_dir: Path,
        proxy: str | None = None,
        force: bool = True,
    ) -> dict[str, Any]:
        """阶段二按需调用外部 Playwright Python 进程同步指定增量角色（避免在宿主进程常驻浏览器）。"""
        py_exe = _select_sync_python(self.sync_python_path)
        cmd = [py_exe, "cli.py", "--game", adapter.game_id, "--sync"]
        if force:
            cmd.append("--force")
        if char_names:
            cmd.append("--char")
            cmd.extend(char_names)
        if proxy:
            cmd.extend(["--proxy", proxy])

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env[ENV_DATA_DIR] = str(data_dir)

        proc = subprocess.Popen(
            cmd,
            cwd=PLUGIN_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        with self._active_sync_procs_lock:
            self._active_sync_procs.add(proc)
        try:
            stdout_text, stderr_text = proc.communicate(timeout=self._patrol_sync_timeout)
        except subprocess.TimeoutExpired:
            self._terminate_sync_proc(proc)
            logger.warning(
                f"[game_card] 阶段二同步 {adapter.game_id} 超时（超过 {int(self._patrol_sync_timeout)} 秒），已终止子进程"
            )
            return {
                "returncode": -1,
                "timed_out": True,
                "error": f"同步超时({int(self._patrol_sync_timeout)}s)",
            }
        finally:
            with self._active_sync_procs_lock:
                self._active_sync_procs.discard(proc)

        if proc.returncode != 0:
            err_msg = (stderr_text or stdout_text or "").strip()[-300:]
            logger.warning(f"[game_card] 阶段二同步 {adapter.game_id} 返回 {proc.returncode}: {err_msg}")
        return {"returncode": proc.returncode, "timed_out": False}

    async def _push_ready_items(self, ready_items: Sequence[ReadyPushItem]) -> int:
        """只重试本轮仍在订阅的失败会话。发消息不用同步锁。"""
        async with self._push_lock:
            plans = []
            seen = set()
            for item in ready_items:
                key = (item.game_id, item.entry_id)
                if key in seen:
                    continue
                seen.add(key)
                targets = self.sub_store.subscribers_by_id(item.game_id)
                pending = self.push_state.pending_deliveries(
                    item.game_id, item.entry_id, list(targets), enabled=self.enable_push,
                )
                if pending:
                    plans.append((item, [(sid, targets[sid]) for sid in pending]))

            sent_count = 0
            for item, recipients in plans:
                adapter = self._get_adapter(item.game_id)
                if adapter is None:
                    continue
                try:
                    adapter.check_card_delivery(item.char_name, self.paths)
                    if not await self._refresh_cached_card(item.game_id, Path(item.card_path)):
                        logger.warning(f"[game_card] 角色资料不符，跳过推送 {item.game_id}/{item.char_name}")
                        continue
                    image = await asyncio.to_thread(
                        adapter.load_card_image, self.paths.for_game(item.game_id), item.card_path,
                        source_version=item.source_version,
                    )
                except (OSError, ValueError, CardRecoveryError, CardDeliveryHeld) as exc:
                    logger.warning(f"[game_card] 暂缓推送 {item.game_id}/{item.char_name}: {exc}")
                    continue
                for sid, umo in recipients:
                    # 等待渲染或消息节流期间可能发生退订，退订再订阅也不继承旧任务。
                    if not self.enable_push or self.sub_store.subscription_id(umo, item.game_id) != sid:
                        self.push_state.record_delivery(item.game_id, item.entry_id, sid, result="skipped")
                        continue
                    if not adapter.allows_card_delivery(item.char_name, self.paths):
                        break
                    try:
                        chain = _build_push_message_chain(item.summary_text, item.card_path, image)
                        result = await self.context.send_message(umo, chain)
                        sent = result is not False  # 兼容未提供返回值的宿主，False 表示平台未匹配。
                    except Exception as exc:
                        sent = False
                        logger.warning(f"[game_card] 推送 {item.char_name} 失败 ({type(exc).__name__})")
                    attempts = self.push_state.record_delivery(
                        item.game_id, item.entry_id, sid, result="sent" if sent else "failed",
                    )
                    if sent:
                        sent_count += 1
                    else:
                        action = "停止重试" if attempts >= MAX_PUSH_FAILURES else "下轮重试"
                        logger.warning(
                            f"[game_card] {item.char_name} 有会话发送失败 ({attempts}/{MAX_PUSH_FAILURES})，{action}"
                        )
                    await asyncio.sleep(1.5)
            return sent_count

    async def run_patrol_once(
        self,
        *,
        scheduler: UpdateScheduler | None = None,
    ) -> dict[str, Any]:
        """执行一轮全游戏两阶段巡检（仅阶段二同步持锁），并在就绪时自动触发推送。"""
        repairs = {gid: next(iter(names)) for gid, names in self._profile_repairs.items()
                   if names and self.enable_auto_sync and scheduler is None}
        sched = scheduler or UpdateScheduler(
            runtime_paths=self.paths,
            push_state=self.push_state,
            adapters=self.adapters,
            sync_executor=self._subprocess_sync_executor,
            profile_repairs=repairs,
        )
        if hasattr(sched, "probe_game") and hasattr(sched, "execute_game_sync"):
            started_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            game_reports: list[GameCheckReport] = []
            all_ready: list[ReadyPushItem] = []
            targets = (
                sched.get_target_adapters(self.enabled_games)
                if hasattr(sched, "get_target_adapters")
                else [a for a in sched.adapters if a.game_id in set(self.enabled_games)]
            )
            for adapter in targets:
                try:
                    plan_or_rep = await asyncio.to_thread(
                        sched.probe_game,
                        adapter,
                        proxy=self.http_proxy or None,
                        push_readiness_required=self.push_readiness_required,
                    )
                except Exception as exc:
                    plan_or_rep = GameCheckReport(
                        game_id=adapter.game_id,
                        display_name=adapter.display_name,
                        error=str(exc),
                    )
                if isinstance(plan_or_rep, GameProbePlan):
                    async with self._sync_lock:
                        try:
                            rep = await asyncio.to_thread(sched.execute_game_sync, plan_or_rep)
                        except Exception as exc:
                            rep = GameCheckReport(
                                game_id=adapter.game_id,
                                display_name=adapter.display_name,
                                error=str(exc),
                            )
                else:
                    rep = plan_or_rep
                stem = repairs.get(adapter.game_id)
                if (stem and not rep.error and not rep.baseline_seeded_count
                        and adapter.game_id not in sched.deferred_profile_repairs):
                    # 一次命中至多补一次。目录缺席或补齐失败时等下次查询，避免常驻重试。
                    self._profile_repairs[adapter.game_id].pop(stem, None)
                game_reports.append(rep)
                all_ready.extend(rep.ready_items)
            finished_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            report = CycleReport(
                started_at=started_at,
                finished_at=finished_at,
                game_reports=game_reports,
                ready_items=all_ready,
            )
        else:
            async with self._sync_lock:
                report = await asyncio.to_thread(
                    sched.run_cycle,
                    enabled_games=self.enabled_games,
                    proxy=self.http_proxy or None,
                    push_readiness_required=self.push_readiness_required,
                )

        for rep in report.game_reports:
            if getattr(rep, "anomaly_reseeded_count", 0) > 0:
                logger.warning(
                    f"[game_card] 触发防刷屏熔断({rep.game_id}): "
                    f"{rep.anomaly_reseeded_count} 名异常增量/积压角色已静默合入基线，跳过推送"
                )
            if getattr(rep, "error", ""):
                logger.warning(f"[game_card] 自动巡检 {rep.game_id} 异常跳过: {rep.error}")
        self._load_aliases()
        pushed = 0
        if report.ready_items:
            pushed = await self._push_ready_items(report.ready_items)
        return {
            "games": len(report.game_reports),
            "ready": len(report.ready_items),
            "pushed": pushed,
            "report": report,
        }

    async def _patrol_loop(self) -> None:
        try:
            await asyncio.sleep(30)
            while True:
                try:
                    res = await self.run_patrol_once()
                    logger.info(
                        f"[game_card] 自动巡检完成: 检查 {res['games']} 款游戏, "
                        f"就绪 {res['ready']} 名, 推送 {res['pushed']} 条"
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(f"[game_card] 自动巡检本轮异常: {exc}")
                await asyncio.sleep(self.sync_interval_minutes * 60)
        except asyncio.CancelledError:
            logger.info("[game_card] 后台自动巡检协程已停止")

    @filter.regex(MULTI_QUERY_PATTERN)
    @_handle_card_errors
    async def on_game_card_query(self, event: AstrMessageEvent):
        """监听「<游戏> xx 一图流」自然语言消息并回复本地高清一图流图片（缺失时支持按需同步）。"""
        msg = _strip_leading_identity_tags(_get_event_message_text(event))
        # 部分宿主对正则执行全文搜索。同一条明确指令只交给指令入口处理。
        if re.match(r"^[/!！.]?(?:card|一图流)\s+", msg, re.IGNORECASE):
            return
        pattern = getattr(self, "_multi_query_pattern", MULTI_QUERY_PATTERN)
        match = pattern.search(msg) or MULTI_QUERY_PATTERN.search(msg)
        if not match:
            return

        game_token = match.group(1).strip()
        raw_name = match.group(2).strip()
        game_id = resolve_game_id(game_token, adapters=self.adapters) or DEFAULT_GAME_ID
        eligible = is_profile_query(raw_name, self.multi_resolver.get_resolver(game_id))
        if len(raw_name) > 20 and not eligible:
            return
        canonical, card_path, ambiguous = self._resolve_card_match(
            raw_name,
            game_id=game_id,
            allow_prefix=True,
            allow_substring=False,
        )

        if card_path:
            async for res in self._reply_card_with_on_demand(
                event, game_id, raw_name, not_found_text="", hit=(canonical, str(card_path)),
            ):
                yield res
            return

        if not eligible:
            return

        gname = self._adapter_display_map().get(game_id, game_id)
        if ambiguous:
            event.stop_event()
            yield event.plain_result(self._choice_text(
                event, raw_name, [], {game_id: ambiguous}, online=False,
                heading=f"在《{gname}》中找到多个相似角色，请补充更完整的角色名或选择：",
            ))
            return

        hint = (
            "请检查角色名或尝试常见简称；漂泊者请区分形态，例如：光主、暗主、风主、雷主。"
            if game_id == DEFAULT_GAME_ID
            else "请检查角色名或常见外号，或等待后台自动同步完成后再试。"
        )
        not_found_text = f"未找到《{gname}》角色「{raw_name}」的一图流卡片（归一化名称：{canonical}）。\n{hint}"
        async for res in self._reply_card_with_on_demand(
            event,
            game_id,
            raw_name,
            not_found_text=not_found_text,
            allow_substring=False,
        ):
            yield res

    @staticmethod
    def _menu_scope(event: AstrMessageEvent) -> Scope:
        session = str(getattr(event, "unified_msg_origin", "") or "").strip()
        sender = str(event.get_sender_id() or "").strip() if hasattr(event, "get_sender_id") else ""
        return session, sender

    def _catalog_previews(self, gid):
        adapter = self._get_adapter(gid)
        if adapter and (holds := adapter.catalog_holds(self.paths)) is not None:
            return set(holds)
        return {normalize_key(row.name) for row in self._atlas_catalog.get(gid, ()) if row.preview}

    def _check_missing_card(self, gid: str, raw: str) -> None:
        """本地没有档案时，避免把已知预告引向同样不可用的完整卡。"""
        if gid in self.enabled_games and (adapter := self._get_adapter(gid)):
            adapter.check_card_delivery(self.multi_resolver.resolve_name(gid, raw), self.paths)

    async def _render_personal(self, event, render, *args):
        """个人信息只经内存传给当前会话，不走公共图片缓存或云端渲染。"""
        if not hasattr(getattr(Comp, "Image", None), "fromBytes") or not hasattr(event, "chain_result"):
            return None
        try:
            async with self._render_lock:
                png = await asyncio.to_thread(render, *args)
            return event.chain_result([Comp.Image.fromBytes(png)])
        except Exception as exc:
            logger.warning(f"[game_card] 个人图片渲染失败，返回文字：{type(exc).__name__}")
            return None

    @contextmanager
    def _registration_guard(self, changes):
        """取得角色库写锁后再核实整批登记。跨游戏按固定顺序加锁，不在锁内等待消息。"""
        with ExitStack() as stack:
            for game in sorted(changes):
                adapter = self._get_adapter(game)
                if adapter.tracks_previews:
                    stack.enter_context(adapter.delivery_guard(self.paths))
                previews = self._catalog_previews(game)
                for name in changes[game]:
                    if normalize_key(name) in previews:
                        raise RosterError("不能登记预告角色，本次未修改。")
                    adapter.check_card_delivery(name, self.paths)
            yield

    async def _change_roster(self, scope, action, args, gid, rest, labels):
        if action == "登记":
            changes = from_menu(self._menus.get(scope), args)
            action = "添加"
        else:
            if action == "清空角色":
                if args not in ("全部", "all") and (not gid or rest):
                    return "请指定要清空的游戏，例如 /card 清空角色 异环。清除当前会话全部登记请用 /card 清空角色 全部。"
                games = [gid] if gid else []
            else:
                if not rest:
                    return f"请提供角色名，例如 /card {action} 异环 妮夏 早雾"
                games = [gid] if gid else (list(labels) if action == "删除" else list(self.enabled_games))
            catalog = {g: list(names) for g, (stamp, names, _) in self._catalog_name_cache.items()
                       if time.monotonic() - stamp < HIT_TTL}
            changes = await asyncio.to_thread(
                resolve_changes, self._rosters, scope, action, rest, games, self.multi_resolver,
                self.paths, labels, catalog, online_games=self.enabled_games if self.enable_on_demand_sync else (),
            )
        guard = self._registration_guard(changes) if action == "添加" else None
        result = await asyncio.to_thread(save_changes, self._rosters, scope, action, changes, labels, guard=guard)
        self._team_materials.pages.forget(scope)
        if action == "清空角色":
            self._menus.forget(scope)
        return result

    async def _personal_reply(self, event, action: str, args: str):
        scope = self._menu_scope(event)
        if not all(scope):
            return event.plain_result("无法确认当前会话和发送者，未读取或修改角色库。")
        picture, page = False, 1
        marker = self._team_materials.begin(scope) if action in {"我的配队", "双队"} else None
        if marker is not None:
            try:
                args, picture, page = parse_view(args)
            except ValueError as exc:
                return event.plain_result(str(exc))
            if action == "双队" and page > 1:
                return event.plain_result("双队只展示一组可同时使用的阵容，请用 /card 双队 <游戏>。")
        parts = args.split(None, 1)
        gid = resolve_game_id(parts[0], adapters=self.adapters) if parts else None
        rest = (parts[1] if len(parts) == 2 else "") if gid else args
        labels = self._adapter_display_map()
        if action in {"登记", "添加", "删除", "清空角色"}:
            return event.plain_result(await self._change_roster(scope, action, args, gid, rest, labels))
        data = await asyncio.to_thread(self._rosters.read, scope)
        if action == "我的角色":
            if rest:
                return event.plain_result("发送 /card 我的角色 查看全部，或在后面加游戏名。")
            return event.plain_result(roster_text(data, labels, gid))
        if action == "双队" and rest:
            return event.plain_result("请指定游戏，例如 /card 双队 异环。")
        owner = ""
        if not gid and len(data) == 1:
            gid = next(iter(data))
        if not data:
            return event.plain_result("请先登记角色，例如 /card 添加 异环 妮夏 达芙蒂尔 黑羽 伊洛伊")
        if rest:
            hits, amb = self.multi_resolver.resolve_any_game_detailed(
                rest, self.paths, enabled_games=[gid] if gid else list(data),
                include_json=True, allow_substring=True,
            )
            if amb or len(hits) > 1:
                return event.plain_result(self._choice_text(
                    event, rest, hits, amb, mode="我的配队", picture=picture, page=page,
                ))
            if not hits:
                self._check_missing_card(gid, rest)
                return event.plain_result(f"本地没有对应攻略，请先查完整卡：/card {args}")
            gid, owner, _ = hits[0]
        if not gid or gid not in labels or marker is None:
            return event.plain_result(f"请指定游戏，例如 /card {action} 异环。")
        return await self._team_result(event, data, gid, owner, marker, double=action == "双队",
                                       picture=picture, page=page)

    async def _team_result(self, event, data, gid, owner, marker, *, double=False, picture=False, page=1):
        adapter = self._get_adapter(gid)
        if not data.get(gid):
            return event.plain_result(f"当前会话还没有登记《{adapter.display_name}》角色。请用 /card 添加 {adapter.display_name} <角色名>")
        if owner:
            adapter.check_card_delivery(owner, self.paths)
        if gid not in self._atlas_indices:
            self._atlas_indices[gid] = AtlasIndex(adapter, self.paths)
        index = self._atlas_indices[gid]
        teams, pending = await asyncio.to_thread(index.lineups, owner)
        if pending:
            if gid not in self._atlas_workers:
                self._atlas_workers[gid] = asyncio.create_task(self._index_old_profiles(gid, index))
            await asyncio.wait({self._atlas_workers[gid]}, timeout=2.0)
            teams, pending = await asyncio.to_thread(index.lineups, owner)
        previews = self._catalog_previews(gid)
        teams = [row for row in teams if row.for_roster(data[gid]).keys.isdisjoint(previews)]
        result = plan(adapter.display_name, teams, data[gid], double=double, owner=owner, pending=pending, page=page)
        image = None
        if picture and result.choices:
            image = await self._render_personal(event, render_lineups, index.gp, result)
            current, _ = await asyncio.to_thread(index.lineups, owner)
            previews = self._catalog_previews(gid)
            if any(row.original not in current or not row.keys.isdisjoint(previews) for row, _ in result.choices):
                return event.plain_result("攻略已更新，请重新查询。")
        # 等待索引或图片时用户可能已删除角色，旧结果不能再发到群里。
        scope = self._menu_scope(event)
        latest = await asyncio.to_thread(self._rosters.read, scope)
        if latest.get(gid) != data[gid]:
            return event.plain_result("角色库已更新，请重新查询。")
        # 读角色库也可能等待文件锁。发出图片、文字和队号前逐人复核本页。
        if adapter.tracks_previews:
            for name in {n for row, _ in result.choices for n in row.members}:
                adapter.check_card_delivery(name, self.paths)
        self._team_materials.publish(scope, marker, gid, data[gid], result)
        return image if image is not None else event.plain_result(result.text())

    async def _material_reply(self, event, action: str, args: str, selected: MaterialQuery | None = None):
        async def render(gp, plan):
            return await self._render_personal(event, render_materials, gp, plan)

        try:
            message_id = getattr(getattr(event, "message_obj", None), "message_id", None)
            key = str(message_id).strip() if type(message_id) in (int, str) else ""
            result = await self._materials.reply(
                self._menu_scope(event), action, args, self.enabled_games, render, selected,
                message_id=key if key and key != "0" else "",
            )
        except (OSError, ValueError, RecursionError):
            return event.plain_result("材料、计划或库存读写失败，请联系管理员检查本地数据目录。")
        return event.plain_result(result) if isinstance(result, str) else result

    async def _select_result(self, event, args: str):
        match = re.fullmatch(r"([0-9]{1,2})(?:\s+(简|配装|状态|配队|手法|文字|材料))?", args)
        if not match:
            yield event.plain_result("请使用 /card 选 1，也可以指定速查形式，例如 /card 选 1 简。")
            return
        menu = self._menus.get(self._menu_scope(event))
        if not menu or not menu.choices:
            yield event.plain_result("当前没有可选列表或已过期，请重新查名或打开图鉴。")
            return
        number = int(match[1])
        if not 1 <= number <= len(menu.choices):
            yield event.plain_result(f"请从当前列表中选择 1 到 {len(menu.choices)} 的编号。")
            return
        pick = menu.choices[number - 1]
        gid, name = pick.game_id, pick.name
        adapter = self._get_adapter(gid)
        if adapter is None or safe_filename(name) != name:
            yield event.plain_result("名单已变动，请重新查询。")
            return
        adapter.check_card_delivery(name, self.paths)
        if pick.preview and normalize_key(name) in self._catalog_previews(gid):
            yield event.plain_result(f"「{name}」仍为预告，请在开放后重新查询。")
            return
        mode = match[2] or pick.mode
        if mode == "材料":
            target = pick.material or MaterialQuery(gid, (name,))
            yield await self._material_reply(event, mode, "", target)
            return
        if mode == "我的配队":
            try:
                scope = self._menu_scope(event)
                marker = self._team_materials.begin(scope)
                data = await asyncio.to_thread(self._rosters.read, scope)
                yield await self._team_result(event, data, gid, name, marker, picture=pick.picture, page=pick.page)
            except (OSError, ValueError):
                yield event.plain_result("暂时无法读取本地资料，请联系管理员检查。")
            return
        if mode:
            yield await self._quick_result(event, gid, name, mode, pick.exclude if mode == "配队" else "")
            return
        path = await asyncio.to_thread(selected_path, self.paths.for_game(gid), name)
        if not path:
            if not (pick.online and self.enable_on_demand_sync and gid in self.enabled_games):
                yield event.plain_result(f"「{name}」的本地资料已变动，请重新查询。")
                return
            try:
                exact, _ = await asyncio.wait_for(self._lookup_catalog_entry_match(
                    gid, name, allow_prefix=False, allow_substring=False,
                ), self._catalog_query_timeout)
            except asyncio.TimeoutError:
                exact = None
            if exact != name or normalize_key(name) in self._catalog_previews(gid):
                yield event.plain_result(f"暂时无法确认「{name}」的目录记录，请重新查询。")
                return
        async for res in self._reply_card_with_on_demand(
            event, gid, name, not_found_text=f"未找到「{name}」的可用卡片。",
            hit=(name, str(path)) if path else None, catalog_name=None if path else name,
        ):
            yield res

    async def _index_old_profiles(self, gid, index):
        try:
            while True:
                await asyncio.sleep(.08)
                if not await asyncio.to_thread(index.advance):
                    break
        except (OSError, ValueError, CardRecoveryError) as exc:
            logger.warning(f"[game_card] {gid} 图鉴索引暂停：{type(exc).__name__}")
        finally:
            self._atlas_workers.pop(gid, None)

    async def _atlas_rows(self, gid: str) -> tuple[tuple[Entry, ...], str]:
        if gid not in self.enabled_games or not self.enable_on_demand_sync:
            return (), "该游戏未启用或按需同步已关闭，仅展示本地资料。"
        cached = self._catalog_name_cache.get(gid)
        if not cached or time.monotonic() - cached[0] >= HIT_TTL or gid not in self._atlas_catalog:
            try:
                names, _ = await asyncio.wait_for(self._refresh_catalog(gid), self._catalog_query_timeout)
            except asyncio.TimeoutError:
                names = []
            if not names:
                return (), "在线目录暂时不可用，仅展示本地资料。"
        return self._atlas_catalog[gid], ""

    async def _atlas_reply(self, event, action: str, args: str):
        scope = self._menu_scope(event)
        if action in {"图鉴", "atlas"}:
            parts = args.split()
            gid = resolve_game_id(parts[0], adapters=self.adapters) if parts else None
            if not gid:
                games = "、".join(a.display_name for a in self.adapters)
                return event.plain_result(
                    f"角色图鉴｜{games}\n/card 图鉴 鸣潮\n/card 图鉴 鸣潮 在线 热熔 5星\n"
                    "可加 文字 或 第2页，多个筛选条件用空格分开。"
                )
            try:
                query = AtlasQuery.parse(gid, parts[1:])
            except ValueError as exc:
                return event.plain_result(str(exc))
        else:
            previous = self._menus.get(scope)
            if not previous or not previous.atlas:
                return event.plain_result("图鉴已过期或尚未打开，请发送 /card 图鉴 <游戏>。")
            if args:
                return event.plain_result(f"请直接发 /card {action}，或使用 /card 图鉴 <游戏> 第2页。")
            number = previous.atlas.page + {"上一页": -1, "下一页": 1, "刷新": 0}[action]
            if not 1 <= number <= previous.pages:
                return event.plain_result("已经是第一页。" if number < 1 else "已经是最后一页。")
            query = replace(previous.atlas, page=number)
            gid = query.game_id

        adapter = self._get_adapter(gid)
        if gid not in self._atlas_indices:
            self._atlas_indices[gid] = AtlasIndex(adapter, self.paths)
        index = self._atlas_indices[gid]
        owned = None
        if query.registration:
            if not all(scope):
                return event.plain_result("无法确认当前会话和发送者，未读取角色库。")
            try:
                owned = (await asyncio.to_thread(self._rosters.read, scope)).get(gid, [])
            except (OSError, ValueError):
                return event.plain_result("暂时无法读取角色库，请联系管理员检查。")
        catalog, warning = await self._atlas_rows(gid) if query.online else ((), "")
        try:
            page = await asyncio.to_thread(index.page, query, catalog, warning, owned)
            if page.pending and gid not in self._atlas_workers:
                self._atlas_workers[gid] = asyncio.create_task(self._index_old_profiles(gid, index))
            if page.pending and query.filters:
                # 旧库第一次使用筛选时给后台小批整理留出时间，避免把首屏当成完整结果。
                await asyncio.wait({self._atlas_workers[gid]}, timeout=2.0)
                page = await asyncio.to_thread(index.page, query, catalog, warning, owned)
        except (OSError, ValueError):
            return event.plain_result("暂时无法读取本地图鉴，请检查角色目录。")
        if not page.entries and gid not in self.enabled_games and not page.total and not query.filters:
            return event.plain_result(f"《{adapter.display_name}》未启用，且没有可展示的本地角色。")

        interactive = all(scope)
        image = None
        if page.entries and not query.text:
            try:
                html = await atlas_html(page, self._avatar_slots, self.http_proxy, interactive=interactive)
                if query.registration:
                    image = await self._render_personal(event, render_panel, html)
                else:
                    async with self._render_lock:
                        png = await asyncio.to_thread(render_quick, html, self.paths.help_cache_dir / "atlas")
                    image = event.image_result(str(png)) if png else None
            except Exception as exc:
                logger.warning(f"[game_card] 图鉴渲染失败，返回文字：{type(exc).__name__}")
        if query.registration:
            try:
                latest = (await asyncio.to_thread(self._rosters.read, scope)).get(gid, [])
            except (OSError, ValueError):
                return event.plain_result("暂时无法读取角色库，请联系管理员检查。")
            if owned != latest:
                self._menus.forget(scope)
                return event.plain_result("角色库已更新，请重新打开图鉴。")
        if not await asyncio.to_thread(index.current, page):
            self._menus.forget(scope)
            return event.plain_result("角色资料或开放时间已变化，请重新打开图鉴。")
        picks = tuple(Choice(gid, r.name, online=r.online_only, preview=r.preview) for r in page.entries)
        if picks or page.pending:
            self._menus.put(scope, Menu(picks, query, page.pages))
        else:
            self._menus.forget(scope)
        return image if image is not None else event.plain_result(page.text(interactive))

    def _choice_text(self, event, query, hits, ambiguous,
                     *, mode="", exclude="", heading="", online=False, picture=False, page=1) -> str:
        names = self._adapter_display_map()
        options = [(gid, name) for gid, name, *_ in hits]
        options.extend((gid, name) for gid, group in ambiguous.items() for name in group)
        title = "多个游戏中均有匹配" if len({g for g, _ in options}) > 1 else "匹配到多个相似角色"
        lines = [heading or f"「{query}」{title}，请发送完整指令："]
        suffix = f" {mode}" if mode else ""
        prefix = ""
        if mode == "我的配队":
            prefix = "我的配队 "
            suffix = (f" 第{page}页" if page > 1 else "") + (" 图片" if picture else "")
        if exclude:
            prefix, suffix = "配队 ", f" 缺{exclude}"
        scope = self._menu_scope(event)
        self._menus.forget(scope)
        if options and all(scope):
            picks = tuple(Choice(g, n, online, mode, exclude, picture=picture, page=page)
                          for g, n in options[:8])
            self._menus.put(scope, Menu(picks))
        for i, (g, n) in enumerate(options[:8], 1):
            lines.append(f"{i:02}  /card {prefix}{names.get(g, g)} {n}{suffix}")
        if options and all(scope):
            lines.append(f"{CHOICE_TTL} 秒内也可发送 /card 选 1。")
        if len(options) > 8:
            lines.append(f"共 {len(options)} 项，请补充更完整的角色名。")
        return "\n".join(lines)

    async def _search_catalogs(self, query: str):
        games = [g for g in self.enabled_games if is_profile_query(query, self.multi_resolver.get_resolver(g))]

        async def lookup(gid):
            try:
                return await asyncio.wait_for(
                    self._catalog_match(gid, query, allow_substring=True), self._catalog_query_timeout,
                )
            except asyncio.TimeoutError:
                return None

        results = await asyncio.gather(*(lookup(g) for g in games))
        unavailable = [g for g, result in zip(games, results) if result is None]
        candidates = [(g, r) for g, r in zip(games, results) if r and (r.canonical or r.ambiguous)]
        exact = [(g, r) for g, r in candidates if r.match_tier in ("L1", "L2")]
        selected = exact or candidates
        hits = [(g, r.canonical) for g, r in selected if r.canonical]
        ambiguous = {g: r.ambiguous for g, r in selected if r.ambiguous}
        return hits, ambiguous, unavailable

    async def _quick_reply(self, event, mode: str, query: str):
        """速查仅查本地，沿用完整卡的身份校验、延期门控和歧义规则。"""
        event.stop_event()
        exclude = ""
        if mode == "配队" and " 缺" in query:
            query, exclude = (v.strip() for v in query.rsplit(" 缺", 1))
            if not exclude:
                return event.plain_result("请写明缺少的队员，例如 /card 配队 妮夏 缺早雾")
        parts = query.split(None, 1)
        if not parts:
            return event.plain_result("请提供角色名，例如 /card status 异环 妮夏 或 /card 妮夏 简")
        gid = resolve_game_id(parts[0], adapters=self.adapters)
        if gid and len(parts) == 1:
            return event.plain_result("请在游戏名后填写角色名。")
        name = parts[1] if gid else query
        hits, amb = self.multi_resolver.resolve_any_game_detailed(
            name, self.paths, enabled_games=[gid] if gid else self.enabled_games,
            include_json=True, allow_substring=True,
        )
        if amb or len(hits) > 1:
            return event.plain_result(self._choice_text(event, name, hits, amb, mode=mode, exclude=exclude))
        if not hits:
            if gid and gid not in self.enabled_games:
                return event.plain_result("该游戏未启用，且没有本地资料。")
            self._check_missing_card(gid, name)
            return event.plain_result(f"本地暂无资料，请先查完整卡：/card {query}")
        gid, canonical, _ = hits[0]
        return await self._quick_result(event, gid, canonical, mode, exclude)

    async def _quick_result(self, event, gid: str, canonical: str, mode: str, exclude: str):
        adapter = self._get_adapter(gid)
        adapter.check_card_delivery(canonical, self.paths)
        gp = self.paths.for_game(gid)
        snapshot, data = await asyncio.to_thread(SyncSnapshot.read, gp, canonical)
        retry = f"请先查完整卡：/card {adapter.display_name} {canonical}"
        if not data:
            return event.plain_result("本地档案缺失或身份不符，" + retry)
        if exclude:
            exclude = self.multi_resolver.resolve_name(gid, exclude)
        try:
            previews = self._catalog_previews(gid)
            summary = summarize(adapter, data, mode, exclude, previews=previews)
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            return event.plain_result("本地资料格式异常，" + retry)
        png = None
        if mode == "简" and summary.state not in ("仅有姓名索引", "待复核"):
            try:
                async with self._render_lock:
                    html = quick_html(summary, gid)
                    png = await asyncio.to_thread(render_quick, html, self.paths.help_cache_dir / "quick")
            except Exception as exc:
                logger.warning(f"[game_card] 速查图渲染失败，返回文字：{type(exc).__name__}")
        if mode == "简" and (await asyncio.to_thread(SyncSnapshot.read, gp, canonical))[0] != snapshot:
            return event.plain_result("资料已更新，请重新查询速查卡。")
        if mode == "简" and previews != self._catalog_previews(gid):
            return event.plain_result("角色开放状态已更新，请重新查询速查卡。")
        adapter.check_card_delivery(canonical, self.paths)
        return event.image_result(str(png)) if png else event.plain_result(summary.text())

    @_handle_card_errors
    async def _handle_card_query(self, event: AstrMessageEvent, raw_query: str) -> Any:
        """统一处理 /card <游戏> <角色>、/card <角色> 与 /一图流 查图请求。"""
        query = str(raw_query or "").strip()
        parts = query.split(None, 1)
        action = parts[0].lower() if parts else ""
        args = parts[1] if len(parts) == 2 else ""
        if action in {"我的角色", "添加", "登记", "删除", "清空角色", "我的配队", "双队"}:
            event.stop_event()
            try:
                yield await self._personal_reply(event, action, args)
            except (OSError, ValueError):
                yield event.plain_result("角色库读写失败，请联系管理员检查本地数据目录。")
            return
        if self._materials.handles(self._menu_scope(event), action):
            event.stop_event()
            yield await self._material_reply(event, action, args)
            return
        suffix = query.rsplit(None, 1)
        if len(suffix) == 2 and suffix[1] == "材料" and action not in {"图鉴", "atlas", "选", "选择", "pick"}:
            event.stop_event()
            yield await self._material_reply(event, "材料", suffix[0])
            return
        if action in {"图鉴", "atlas", "上一页", "下一页", "刷新"}:
            event.stop_event()
            yield await self._atlas_reply(event, action, args)
            return
        if action in {"选", "选择", "pick"}:
            event.stop_event()
            async for result in self._select_result(event, args):
                yield result
            return
        mode, short_query = parse_mode(query)
        if mode:
            yield await self._quick_reply(event, mode, short_query)
            return
        if not query:
            async for res in self._reply_help(event, ""):
                yield res
            return

        # 兼容在明确指令中保留自然语言后缀，仅在完整匹配游戏和姓名时拆分。
        natural = self._multi_query_pattern.fullmatch(query)
        if natural:
            parts = [natural.group(1), natural.group(2)]
        first_gid = resolve_game_id(parts[0], adapters=self.adapters)
        names_map = self._adapter_display_map()

        if first_gid and len(parts) == 2 and parts[1].strip():
            raw_name = parts[1].strip()
            canonical = self.multi_resolver.resolve_name(first_gid, raw_name)
            gname = names_map.get(first_gid, first_gid)
            not_found_text = f"未找到《{gname}》角色「{raw_name}」（归一化：{canonical}）的本地一图流卡片。"
            async for res in self._reply_card_with_on_demand(
                event,
                first_gid,
                raw_name,
                not_found_text=not_found_text,
                allow_substring=True,
            ):
                yield res
            return

        # 未显式指定游戏前缀时，在已启用游戏中跨作用域智能检索
        hits, amb_by_game = self.multi_resolver.resolve_any_game_detailed(
            query,
            self.paths,
            enabled_games=self.enabled_games,
            include_json=True,
            allow_prefix=True,
            allow_substring=True,
        )
        if len(hits) == 1 and not amb_by_game:
            gid, cname, hit_path = hits[0]
            async for res in self._reply_card_with_on_demand(
                event, gid, query, not_found_text="", hit=(cname, str(hit_path)),
            ):
                yield res
            return
        if hits or amb_by_game:
            event.stop_event()
            yield event.plain_result(self._choice_text(event, query, hits, amb_by_game))
            return

        if self.enable_on_demand_sync:
            catalog_hits, catalog_amb, unavailable = await self._search_catalogs(query)
            if unavailable:
                event.stop_event()
                games = self._format_games_label(unavailable)
                hint = f"《{games}》目录暂时不可用，无法确认唯一结果，请指定游戏或稍后重试。"
                yield event.plain_result(self._choice_text(event, query, catalog_hits, catalog_amb, heading=hint, online=True))
                return
            if len(catalog_hits) == 1 and not catalog_amb:
                hit_gid, hit_name = catalog_hits[0]
                gname = names_map.get(hit_gid, hit_gid)
                async for res in self._reply_card_with_on_demand(
                    event,
                    hit_gid,
                    query,
                    not_found_text=f"未找到《{gname}》角色「{query}」的本地一图流卡片。",
                    catalog_name=hit_name,
                ):
                    yield res
                return
            if catalog_hits or catalog_amb:
                event.stop_event()
                yield event.plain_result(self._choice_text(event, query, catalog_hits, catalog_amb, online=True))
                return

        event.stop_event()
        yield event.plain_result(
            f"未找到角色「{query}」的本地一图流卡片，可尝试附带游戏前缀（如：/card zzz 星见雅）。"
        )

    async def _render_help_via_subprocess(self, html_str: str, target_png: Path) -> Path | None:
        """当独立配置的 Playwright Python 与宿主进程不同时，通过子进程渲染 Help 卡片。"""
        py_exe = await asyncio.to_thread(_select_sync_python, self.sync_python_path)
        if not py_exe or os.path.normcase(os.path.abspath(py_exe)) == os.path.normcase(os.path.abspath(sys.executable)):
            return None

        self.paths.output_dir.mkdir(parents=True, exist_ok=True)
        self.paths.help_cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_html = self.paths.output_dir / f"_help_subproc_{uuid4().hex}.html"

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env[ENV_DATA_DIR] = str(self.paths.data_dir)
        cmd = [
            py_exe,
            "cli.py",
            "--render-help-html-file",
            str(tmp_html),
            "--output",
            str(target_png),
        ]

        proc: asyncio.subprocess.Process | None = None
        try:
            tmp_html.write_text(html_str, encoding="utf-8")
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=PLUGIN_DIR,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            self._active_async_procs.add(proc)
            _, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=self._help_subproc_timeout
            )
            if proc.returncode == 0 and target_png.is_file() and target_png.stat().st_size > 0:
                return target_png
            err_msg = stderr_b.decode("utf-8", errors="replace").strip()
            logger.warning(f"[game_card] 独立 Playwright 子进程渲染 Help 失败 (code={proc.returncode}): {err_msg}")
        except asyncio.TimeoutError:
            await self._terminate_async_proc(proc)
            logger.warning("[game_card] 独立 Playwright 子进程渲染 Help 超时")
        except asyncio.CancelledError:
            await self._terminate_async_proc(proc)
            raise
        except Exception as exc:
            await self._terminate_async_proc(proc)
            logger.warning(f"[game_card] 独立 Playwright 子进程渲染 Help 异常: {exc}")
        finally:
            if proc is not None:
                self._active_async_procs.discard(proc)
            tmp_html.unlink(missing_ok=True)
        return None

    async def _reply_help(self, event: AstrMessageEvent, mode: str = "") -> Any:
        """四层渲染降级输出 Help 卡片：缓存/Playwright PNG -> 独立 Playwright 子进程 -> AstrBot html_render -> 纯文本。"""
        resolved_mode = str(mode or "").strip().lower()
        session_subs = self.sub_store.get_session_games(event.unified_msg_origin)
        help_kwargs = {
            "runtime_paths": self.paths,
            "adapters": self.adapters,
            "enabled_games": self.enabled_games,
            "session_subscriptions": session_subs,
            "enable_auto_sync": self.enable_auto_sync,
            "sync_interval_minutes": self.sync_interval_minutes,
            "enable_push": self.enable_push,
        }

        if resolved_mode in {"text", "txt", "plain", "纯文本"}:
            yield event.plain_result(build_help_text(**help_kwargs))
            return

        # 第 1 层：命中 help_cache 或内置 Playwright 渲染
        try:
            png_path, _ = await asyncio.to_thread(render_help_card_png, **help_kwargs)
            if png_path.is_file() and png_path.stat().st_size > 0:
                yield event.image_result(str(png_path))
                return
        except Exception as exc:
            logger.warning(f"[game_card] 内置 Playwright 渲染 Help 卡片失败，尝试后续降级: {exc}")

        html_str, cache_key = build_help_html(**help_kwargs)

        # 第 1.5 层：若配置了独立的 Playwright Python 运行时，使用子进程渲染并落入 help_cache
        cache_png = self.paths.help_cache_dir / f"help_{cache_key}.png"
        sub_png = await self._render_help_via_subprocess(html_str, cache_png)
        if sub_png is not None:
            yield event.image_result(str(sub_png))
            return

        # 第 2 层：尝试 AstrBot 宿主 html_render
        renderer = getattr(self, "html_render", None)
        if callable(renderer):
            for opts in (_HELP_RENDER_OPTIONS, _HELP_RENDER_MID_OPTIONS, _HELP_RENDER_COMPAT_OPTIONS):
                try:
                    img_url = await renderer(html_str, {}, options=dict(opts))
                    if img_url:
                        yield event.image_result(img_url)
                        return
                except Exception as exc:
                    logger.warning(f"[game_card] html_render 渲染 Help 失败: {exc}")

        # 第 3 层：纯文本兜底
        yield event.plain_result(build_help_text(**help_kwargs))

    @filter.regex(CARD_DIRECT_QUERY_PATTERN)
    async def on_card_direct_query(self, event: AstrMessageEvent) -> Any:
        """支持 /card <游戏> <角色> 与 /card <角色> 快捷查图。"""
        msg = _get_event_message_text(event)
        m = CARD_DIRECT_QUERY_PATTERN.match(msg)
        if not m:
            return
        async for res in self._handle_card_query(event, m.group(1)):
            yield res

    @filter.command_group("card")
    def card_group(self) -> None:
        """多游戏角色高清一图流指令组"""

    @card_group.command("help")
    async def card_help(self, event: AstrMessageEvent, mode: str = "") -> Any:
        """显示多游戏一图流帮助卡片（支持 /card help text 输出纯文本）"""
        resolved_mode = mode or _extract_command_tail(event, _HELP_PATTERNS)
        async for res in self._reply_help(event, resolved_mode):
            yield res

    @filter.command("一图流")
    async def cmd_yituliu_alias(self, event: AstrMessageEvent) -> Any:
        """/card 指令组的中文别名入口（支持 /一图流 help/games/subs/sub/unsub/sync/<游戏> <角色>）。"""
        tail = _extract_yituliu_tail(event)
        if not tail:
            async for res in self._reply_help(event, ""):
                yield res
            return

        parts = tail.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub == "help":
            async for res in self._reply_help(event, rest):
                yield res
            return
        if sub == "games":
            async for res in self.card_games(event):
                yield res
            return
        if sub == "subs":
            async for res in self.card_subs(event):
                yield res
            return
        if sub == "sub":
            async for res in self.card_sub(event):
                yield res
            return
        if sub == "unsub":
            async for res in self.card_unsub(event):
                yield res
            return
        if sub == "sync":
            is_admin = bool(event.is_admin()) if hasattr(event, "is_admin") else False
            if not is_admin:
                yield event.plain_result("权限不足：仅 Bot 管理员可执行同步指令。")
                return
            async for res in self.card_sync(event):
                yield res
            return

        async for res in self._handle_card_query(event, tail):
            yield res

    @card_group.command("games")
    @_handle_card_errors
    async def card_games(self, event: AstrMessageEvent) -> Any:
        """查看当前支持的所有游戏、别名与本地已缓存卡片统计"""
        lines = ["当前支持的角色一图流游戏："]
        for adapter in self.adapters:
            gid = adapter.game_id
            enabled_txt = "已启用" if gid in self.enabled_games else "未启用"
            cards_count = len(AliasResolver.list_available_cards(self.paths.for_game(gid).cards_dir))
            aliases_txt = " / ".join(adapter.aliases)
            lines.append(
                f"- {adapter.display_name} ({gid}) [{enabled_txt}]｜本地卡片：{cards_count} 张｜别名：{aliases_txt}"
            )
        yield event.plain_result("\n".join(lines))

    @card_group.command("subs")
    async def card_subs(self, event: AstrMessageEvent) -> Any:
        """查看当前会话已订阅的游戏及自动巡检状态"""
        subs = self.sub_store.get_session_games(event.unified_msg_origin)
        subs_txt = self._format_games_label(subs) if subs else "暂无（未订阅任何游戏）"
        lines = [
            f"当前会话已订阅推送：{subs_txt}",
            f"自动巡检：{'开启' if self.enable_auto_sync else '关闭'}（间隔 {self.sync_interval_minutes} 分钟）",
            f"自动推送：{'开启' if self.enable_push else '关闭'}｜攻略就绪门控：{'严格' if self.push_readiness_required else '宽松'}",
        ]
        for gid in self.enabled_games:
            summary = self.push_state.get_game_summary(gid)
            c = summary["counts"]
            name = self._adapter_display_map().get(gid, gid)
            baseline = "已初始化" if summary["baseline_seeded"] else "待首轮初始化"
            lines.append(
                f"- {name}：基线{baseline}｜预告 {c['preview']}｜观察中 {c['watching']}"
            )
            sid = self.sub_store.subscription_id(event.unified_msg_origin, gid)
            if sid:
                delivery = self.push_state.delivery_counts(gid, sid)
                lines.append(
                    f"  本次订阅 已发送 {delivery['sent']}｜待发送 {delivery['pending']}"
                    f"｜已跳过 {delivery['skipped']}｜失败停止 {delivery['failed']}"
                )
        if subs:
            lines.append("已发送按插件发送结果统计，不代表客户端已收到。")
        yield event.plain_result("\n".join(lines))

    @card_group.command("sub")
    async def card_sub(self, event: AstrMessageEvent) -> Any:
        """订阅指定或全部游戏的新角色一图流自动推送（群管/Bot管/私聊可用）"""
        if not self._check_subscription_permission(event):
            yield event.plain_result("权限不足：群聊中仅群管理员、群主或 Bot 管理员可修改自动推送订阅。")
            return

        tail = _extract_command_tail(event, _SUB_PATTERNS)
        parsed = parse_subscription_targets(
            tail,
            adapters=self.adapters,
            enabled_games=self.enabled_games,
            default_games=self.default_games,
        )
        if not parsed.game_ids:
            err_parts: list[str] = []
            if parsed.unknown_tokens:
                err_parts.append(f"未识别的游戏：{', '.join(parsed.unknown_tokens)}")
            if parsed.disabled_games:
                err_parts.append(f"未启用的游戏：{', '.join(parsed.disabled_games)}")
            err_parts.append(f"当前可订阅：{self._format_games_label(self.enabled_games)}")
            yield event.plain_result("\n".join(err_parts))
            return

        uid = str(event.get_sender_id() or "") if hasattr(event, "get_sender_id") else ""
        added, current = self.sub_store.subscribe(
            event.unified_msg_origin,
            parsed.game_ids,
            updated_by=uid,
        )
        msg_lines = [f"当前会话已订阅推送：{self._format_games_label(current)}"]
        if added:
            msg_lines.insert(0, f"本次新增订阅：{self._format_games_label(added)}")
        else:
            msg_lines.insert(0, "所选游戏已在当前会话订阅列表中。")
        if parsed.unknown_tokens:
            msg_lines.append(f"已忽略未识别项：{', '.join(parsed.unknown_tokens)}")
        if parsed.disabled_games:
            msg_lines.append(f"已跳过未启用游戏：{', '.join(parsed.disabled_games)}")
        if not self.enable_push:
            msg_lines.append("提示：当前全局 enable_push=false，请在插件配置中开启后生效。")
        yield event.plain_result("\n".join(msg_lines))

    @card_group.command("unsub")
    async def card_unsub(self, event: AstrMessageEvent) -> Any:
        """退订指定游戏或清空当前会话的自动推送订阅（群管/Bot管/私聊可用）"""
        if not self._check_subscription_permission(event):
            yield event.plain_result("权限不足：群聊中仅群管理员、群主或 Bot 管理员可取消自动推送订阅。")
            return

        tail = _extract_command_tail(event, _UNSUB_PATTERNS)
        uid = str(event.get_sender_id() or "") if hasattr(event, "get_sender_id") else ""
        if not tail or tail.lower() in {"all", "全部", "所有", "*"}:
            removed, _ = self.sub_store.unsubscribe(event.unified_msg_origin, None, updated_by=uid)
            if removed:
                yield event.plain_result(f"已清空当前会话订阅（移除：{self._format_games_label(removed)}）。")
            else:
                yield event.plain_result("当前会话暂未订阅任何游戏推送。")
            return

        parsed = parse_subscription_targets(tail, adapters=self.adapters)
        targets = list(dict.fromkeys([*parsed.game_ids, *parsed.disabled_games]))
        if not targets:
            yield event.plain_result(f"未识别到要退订的游戏：{tail}")
            return

        removed, remaining = self.sub_store.unsubscribe(
            event.unified_msg_origin,
            targets,
            updated_by=uid,
        )
        if not removed:
            yield event.plain_result("当前会话未订阅上述游戏。")
            return
        if remaining:
            yield event.plain_result(
                f"已退订：{self._format_games_label(removed)}\n"
                f"当前仍保留：{self._format_games_label(remaining)}"
            )
        else:
            yield event.plain_result(f"已退订：{self._format_games_label(removed)}，当前会话已无订阅。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @card_group.command("sync")
    async def card_sync(self, event: AstrMessageEvent) -> Any:
        """管理员指令：手动触发指定游戏或全部游戏的后台增量同步"""
        if self._sync_task and not self._sync_task.done():
            yield event.plain_result("后台同步任务正在运行中，请等待当前任务完成后再试。")
            return

        tail = _extract_command_tail(event, _SYNC_PATTERNS)
        tokens = [t for t in re.split(r"[\s,，、]+", tail) if t]
        if "单人" in tokens:
            gid = resolve_game_id(tokens[0], adapters=self.adapters)
            if (len(tokens) != 3 or tokens[1] != "单人" or not gid or not normalize_key(tokens[2])
                    or safe_filename(tokens[2]) != tokens[2] or len(tokens[2]) > 80):
                yield event.plain_result("请提供一款游戏和一个完整角色名，例如 /card sync 鸣潮 单人 长离。")
                return
            if gid not in self.enabled_games:
                yield event.plain_result("该游戏未启用，未启动单人更新。")
                return
            self._sync_task = asyncio.create_task(
                self._run_single_sync_background(event.unified_msg_origin, gid, tokens[2])
            )
            yield event.plain_result(f"正在核对《{self._adapter_display_map()[gid]}》目录，仅更新「{tokens[2]}」。")
            return
        force = False
        fix_missing = False
        game_tokens: list[str] = []
        for tok in tokens:
            low = tok.lower()
            if low in {"force", "--force", "强制", "全量"}:
                force = True
            elif low in {"fix", "--fix-missing", "修复", "补全"}:
                fix_missing = True
            else:
                game_tokens.append(tok)

        target_games = []
        all_games = not game_tokens
        for gt in game_tokens:
            if gt.lower() in {"all", "全部"}:
                all_games = True
                continue
            gid = resolve_game_id(gt, adapters=self.adapters)
            if not gid:
                yield event.plain_result(f"未识别的游戏标识：{gt}")
                return
            if gid not in target_games:
                target_games.append(gid)
        if all_games:
            target_games = list(self.enabled_games)

        umo = event.unified_msg_origin
        self._sync_task = asyncio.create_task(
            self._run_multi_sync_background(
                umo=umo,
                game_ids=target_games,
                force=force,
                fix_missing=fix_missing,
            )
        )
        mode_text = "全量强制重刷" if force else ("残缺修复同步" if fix_missing else "增量同步")
        yield event.plain_result(
            f"已启动后台{mode_text}任务：{self._format_games_label(target_games)}，完成后将发送汇总结果。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("更新鸣潮一图流")
    async def cmd_update_ww_cards(self, event: AstrMessageEvent, arg: str = ""):
        """管理员指令（向后兼容保留）：后台异步增量同步库街区鸣潮一图流数据。"""
        if self._sync_task and not self._sync_task.done():
            yield event.plain_result("鸣潮一图流后台同步正在运行中，请等待本轮完成后再试。")
            return

        force = arg.strip().lower() in ("force", "--force", "强制", "全量")
        umo = event.unified_msg_origin
        self._sync_task = asyncio.create_task(
            self._run_multi_sync_background(umo=umo, game_ids=[DEFAULT_GAME_ID], force=force)
        )
        mode_text = "全量强制重刷" if force else "增量同步"
        yield event.plain_result(
            f"已启动鸣潮一图流后台{mode_text}任务，期间不影响正常聊天，完成后会自动发送更新结果。"
        )

    @staticmethod
    def _extract_sync_error_summary(stdout_text: str, stderr_text: str) -> str:
        """从同步子进程输出中优先提取 [ERROR]/Traceback 关键行，避免末尾 [SKIP] 覆盖真实报错。"""
        err_lines = [
            ln.strip()[:120]
            for ln in (stdout_text or "").splitlines()
            if "[ERROR]" in ln
        ]
        if err_lines:
            if len(err_lines) <= 3:
                return "；".join(err_lines)
            # 先列出受影响的角色，再按原因合并。避免只看见前三个失败角色。
            groups: dict[str, list[str]] = {}
            for line in err_lines:
                name, _, reason = line.partition("[ERROR]")[2].strip().partition(":")
                groups.setdefault(reason.strip(), []).append(name)
            detail = "；".join(
                f"[ERROR] {'、'.join(names)}: {reason}" for reason, names in groups.items()
            )
            if len(detail) > 460:
                names = "、".join(name for group in groups.values() for name in group)
                detail = f"{names[:260]}{'…' if len(names) > 260 else ''}（{'；'.join(groups)[:180]}…）"
            return f"{detail}，共 {len(err_lines)} 项失败"
        stderr_clean = (stderr_text or "").strip()
        if stderr_clean:
            return stderr_clean[-250:]
        stdout_clean = (stdout_text or "").strip()
        return stdout_clean[-250:]

    async def _single_sync_report(self, gid: str, requested: str) -> str:
        """管理员主动请求时才更新指定角色。记录任务前后的版本，避免将旧档误报为新结果。"""
        name, ambiguous = await asyncio.wait_for(self._lookup_catalog_entry_match(
            gid, requested, allow_prefix=False, allow_substring=False,
        ), timeout=self._catalog_query_timeout)
        if not name or name != requested or ambiguous:
            return "无法在目录中唯一核实该全名，未启动更新。请检查角色全名和目录状态。"
        if normalize_key(name) in self._catalog_previews(gid):
            return "角色仍为预告，未启动更新。"
        adapter = self._get_adapter(gid)
        adapter.check_card_delivery(name, self.paths)
        key = (gid, name)
        if key in self._in_flight_chars:
            return "该角色正在同步，请稍后重试。"
        gp = self.paths.for_game(gid)
        self._in_flight_chars.add(key)
        try:
            before, _ = await asyncio.to_thread(SyncSnapshot.read, gp, name)
            ok, detail = await self._sync_single_char_subprocess(gid, name, exact_refresh=True)
            if not ok:
                adapter.check_card_delivery(name, self.paths)
                return _SYNC_BUSY if detail == _SYNC_BUSY else "单人同步未完成，请管理员检查日志。"
            after, data = await asyncio.to_thread(SyncSnapshot.read, gp, name)
            adapter.check_card_delivery(name, self.paths)
            if (not after.refreshed(before) or not data or data["character"].get("name") != name
                    or normalize_key(name) in self._catalog_previews(gid)):
                return "未核实到该角色的新档案和图片，请检查来源和本地资料。"
            groups = verified_groups(gid, data)
            labels = [g.title for g in GROUPS.get(gid, ()) if g.key in groups]
            return ("已更新档案和卡片。可核对的材料明细有 " + "、".join(labels) + "。" if labels else
                    "已更新档案和卡片，来源暂未提供完整的可拆分材料明细。")
        finally:
            self._in_flight_chars.discard(key)

    async def _run_single_sync_background(self, umo: str, gid: str, name: str) -> None:
        try:
            summary = await self._single_sync_report(gid, name)
        except CardDeliveryHeld as exc:
            summary = str(exc)
        except asyncio.TimeoutError:
            summary = "目录核验超时，未启动更新。"
        except Exception as exc:
            logger.exception(f"[game_card] 单人同步异常 ({gid}/{name}): {exc}")
            summary = "单人更新未完成，请管理员检查日志。"
        await self._send_sync_report(umo, f"《{self._adapter_display_map()[gid]}》{name}　{summary}")

    async def _run_multi_sync_background(
        self,
        umo: str,
        game_ids: Sequence[str],
        force: bool = False,
        fix_missing: bool = False,
    ) -> None:
        self.paths.ensure_dirs()
        py_exe = await asyncio.to_thread(_select_sync_python, self.sync_python_path)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env[ENV_DATA_DIR] = str(self.paths.data_dir)

        summary_lines: list[str] = []
        names_map = self._adapter_display_map()

        try:
            for gid in game_ids:
                gname = names_map.get(gid, gid)
                cmd = [py_exe, "cli.py", "--game", gid, "--sync"]
                if force:
                    cmd.append("--force")
                if fix_missing:
                    cmd.append("--fix-missing")
                if self.http_proxy:
                    cmd.extend(["--proxy", self.http_proxy])

                async with self._sync_lock:
                    proc: asyncio.subprocess.Process | None = None
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            *cmd,
                            cwd=PLUGIN_DIR,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            env=env,
                        )
                        self._sync_proc = proc
                        self._active_async_procs.add(proc)
                        stdout_b, stderr_b = await asyncio.wait_for(
                            proc.communicate(), timeout=self._manual_sync_game_timeout
                        )
                    except asyncio.TimeoutError:
                        await self._terminate_async_proc(proc)
                        logger.warning(
                            f"[game_card] 手动同步 {gid} 超时（超过 {int(self._manual_sync_game_timeout)} 秒），已终止子进程"
                        )
                        summary_lines.append(
                            f"- {gname}：同步超时（超过 {int(self._manual_sync_game_timeout)} 秒），已终止子进程"
                        )
                        continue
                    except asyncio.CancelledError:
                        await self._terminate_async_proc(proc)
                        raise
                    finally:
                        if proc is not None:
                            self._active_async_procs.discard(proc)
                        if self._sync_proc is proc:
                            self._sync_proc = None

                stdout_text = stdout_b.decode("utf-8", errors="replace")
                stderr_text = stderr_b.decode("utf-8", errors="replace")
                done_match = re.search(
                    r"\[DONE\]\s*total=(\d+),\s*updated=(\d+),\s*skipped=(\d+),\s*failed=(\d+)",
                    stdout_text,
                )
                if proc.returncode == 0 and done_match:
                    total, upd_cnt, skip_cnt, fail_cnt = done_match.groups()
                    summary_lines.append(
                        f"- {gname}：共 {total}｜新增/更新 {upd_cnt}｜跳过 {skip_cnt}｜失败 {fail_cnt}"
                    )
                elif proc.returncode == 0:
                    summary_lines.append(f"- {gname}：同步完成")
                elif done_match:
                    total, upd_cnt, skip_cnt, fail_cnt = done_match.groups()
                    err_detail = self._extract_sync_error_summary(stdout_text, stderr_text)
                    detail_str = f"（{err_detail}）" if err_detail else ""
                    summary_lines.append(
                        f"- {gname}：共 {total}｜新增/更新 {upd_cnt}｜跳过 {skip_cnt}｜失败 {fail_cnt}{detail_str}"
                    )
                else:
                    err_detail = self._extract_sync_error_summary(stdout_text, stderr_text)
                    summary_lines.append(f"- {gname}：失败（退出码 {proc.returncode}）{err_detail}")
            self._load_aliases()
            report = "一图流同步完成：\n" + "\n".join(summary_lines)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception(f"[game_card] 后台同步异常: {e}")
            report = f"一图流后台同步异常：{e}"
        finally:
            self._sync_proc = None

        await self._send_sync_report(umo, report)

    async def _send_sync_report(self, umo: str, report: str) -> None:
        try:
            await self.context.send_message(umo, MessageChain().message(report))
        except Exception as e:
            logger.error(f"[game_card] 发送同步结果消息失败: {e}")

    async def terminate(self) -> None:
        self._menus.clear()
        self._team_materials.pages.clear()
        repairs = [*self._profile_tasks.values(), *self._catalog_probe_inflight.values(),
                   *self._atlas_workers.values()]
        for task in repairs:
            task.cancel()
        if repairs:
            await asyncio.gather(*repairs, return_exceptions=True)
            self._profile_tasks.clear()
            self._catalog_probe_inflight.clear()
            self._atlas_workers.clear()
        for task in (self._patrol_task, self._sync_task):
            if task and not task.done():
                task.cancel()

        async_procs = list(self._active_async_procs)
        if self._sync_proc is not None and self._sync_proc not in async_procs:
            async_procs.append(self._sync_proc)
        for proc in async_procs:
            await self._terminate_async_proc(proc)
            self._active_async_procs.discard(proc)
        self._sync_proc = None

        with self._active_sync_procs_lock:
            sync_procs = list(self._active_sync_procs)
        for sproc in sync_procs:
            await asyncio.to_thread(self._terminate_sync_proc, sproc)
            with self._active_sync_procs_lock:
                self._active_sync_procs.discard(sproc)

        for task in (self._patrol_task, self._sync_task):
            if task and not task.done():
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        self._patrol_task = None
        self._sync_task = None
