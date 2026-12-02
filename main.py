"""多游戏角色高清一图流 - AstrBot 插件入口"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

try:
    import astrbot.api.message_components as Comp
except ImportError:  # pragma: no cover - test stub fallback
    Comp = None  # type: ignore[assignment]

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    from .core import (
        DEFAULT_GAME_ID,
        ENV_DATA_DIR,
        ENV_PYTHON,
        LEGACY_ENV_PYTHON,
        PLUGIN_NAME,
        AliasResolver,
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
        migrate_legacy_plugin_data_dir,
        normalize_key,
        parse_subscription_targets,
        render_help_card_png,
        render_single_json,
        resolve_game_id,
    )
except ImportError:
    if PLUGIN_DIR not in sys.path:
        sys.path.insert(0, PLUGIN_DIR)
    from core import (
        DEFAULT_GAME_ID,
        ENV_DATA_DIR,
        ENV_PYTHON,
        LEGACY_ENV_PYTHON,
        PLUGIN_NAME,
        AliasResolver,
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
        migrate_legacy_plugin_data_dir,
        normalize_key,
        parse_subscription_targets,
        render_help_card_png,
        render_single_json,
        resolve_game_id,
    )

_LEADING_TAG_PREFIX_PATTERN = r"(?:\s*[\[【][^\]】]{1,64}[\]】])*"
_LEADING_TAG_PREFIX_RE = re.compile(rf"^{_LEADING_TAG_PREFIX_PATTERN}\s*")
_CMD_BOUNDARY = r"(?:^|(?<=[\s\]】)）>:：/!！.]))(?:[/!！.]?\s*)?"
_YITULIU_CMD_PATTERN = re.compile(rf"{_CMD_BOUNDARY}一图流(?:\s+|$)")

MULTI_QUERY_PATTERN = re.compile(
    r"(鸣潮|mc|ww|绝区零|zzz|终末地|zmd|endfield)\s*的?\s*([^，。！？,!?\n]{1,18}?)\s*的?\s*一图流",
    re.IGNORECASE,
)
QUERY_PATTERN = MULTI_QUERY_PATTERN
CARD_DIRECT_QUERY_PATTERN = re.compile(
    rf"^{_LEADING_TAG_PREFIX_PATTERN}\s*[/!！.]?(?:card)\s+(?!(?:help|games|subs|sub|unsub|sync)\b)(.+)$",
    re.IGNORECASE,
)
CHAT_NOISE_WORDS = ("有没有", "怎么", "为什么", "什么", "哪里", "吗", "呢")
_CACHED_SYNC_PYTHON: str | None = None
_DEFAULT_GAMES = ["wuthering_waves", "zzz", "endfield"]
_HELP_RENDER_OPTIONS: dict[str, Any] = {
    "type": "png",
    "full_page": True,
    "viewport_width": 900,
    "device_scale_factor_level": "ultra",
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


def _parse_game_list_config(raw: Any, fallback: list[str]) -> list[str]:
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
        if items:
            return items
    elif isinstance(raw, str) and raw.strip():
        items = [x.strip() for x in re.split(r"[\s,，、]+", raw) if x.strip()]
        if items:
            return items
    return list(fallback)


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


def _select_sync_python(configured_python: str = "") -> str:
    """选择已就绪 jinja2、Pillow 与 Playwright Chromium 的 Python 解释器。"""
    global _CACHED_SYNC_PYTHON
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


def _build_push_message_chain(text: str, image_path: Path) -> MessageChain:
    chain = MessageChain().message(text)
    path_str = str(image_path)
    if hasattr(chain, "file_image"):
        chain.file_image(path_str)
    elif Comp is not None and hasattr(Comp, "Image") and hasattr(chain, "chain"):
        chain.chain.append(Comp.Image.fromFileSystem(path_str))
    return chain


class GameCardPlugin(Star):
    """多游戏角色一图流查图、自动巡检与就绪推送插件。"""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config: dict[str, Any] = dict(config) if config else {}
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        migrate_legacy_plugin_data_dir(self.data_dir, logger=logger)
        self.paths = RuntimePaths.from_data_dir(self.data_dir)
        self.paths.ensure_dirs()

        self.adapters = discover_adapters()
        registered_ids = [a.game_id for a in self.adapters]
        self.enabled_games = [
            g for g in _parse_game_list_config(self.config.get("enabled_games"), _DEFAULT_GAMES)
            if g in registered_ids
        ] or list(registered_ids)
        self.default_games = [
            g for g in _parse_game_list_config(self.config.get("default_games"), self.enabled_games)
            if g in self.enabled_games
        ] or list(self.enabled_games)
        self.enable_auto_sync = bool(self.config.get("enable_auto_sync", True))
        self.sync_interval_minutes = _parse_int_config(
            self.config.get("sync_interval_minutes", 240), 240, min_value=30
        )
        self.enable_push = bool(self.config.get("enable_push", True))
        self.push_readiness_required = bool(self.config.get("push_readiness_required", True))
        self.enable_on_demand_sync = bool(self.config.get("enable_on_demand_sync", True))
        self.http_proxy = str(self.config.get("http_proxy") or "").strip()
        self.sync_python_path = str(self.config.get("sync_python_path") or "").strip()

        self.multi_resolver = MultiGameAliasResolver.from_adapters(self.adapters)
        self.resolver = self.multi_resolver.get_resolver(DEFAULT_GAME_ID)
        self.sub_store = SubscriptionStore(self.paths.subscriptions_path)
        self.push_state = PushStateStore(self.paths.push_state_path)

        self._sync_lock = asyncio.Lock()
        self._sync_task: asyncio.Task[Any] | None = None
        self._patrol_task: asyncio.Task[Any] | None = None
        self._sync_proc: asyncio.subprocess.Process | None = None
        self._catalog_name_cache: dict[str, tuple[float, dict[str, str]]] = {}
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

    async def _lookup_catalog_entry_name(self, game_id: str, canonical: str) -> str | None:
        """阶段一纯 HTTP 目录探测查找官方标准角色名（带 600s 内存缓存与 60s 未命中冷却）。"""
        adapter = self._get_adapter(game_id)
        if adapter is None:
            return None
        target_norm = normalize_key(canonical)
        if not target_norm:
            return None

        now = time.monotonic()
        cached = self._catalog_name_cache.get(game_id)
        if cached is not None:
            fetched_at, name_map = cached
            if (now - fetched_at) < 600.0:
                if target_norm in name_map:
                    return name_map[target_norm]
                if (now - fetched_at) <= 60.0:
                    return None

        try:
            entries = await asyncio.to_thread(
                adapter.probe_catalog,
                proxy=self.http_proxy or None,
            )
        except Exception as exc:
            logger.warning(f"[game_card] 阶段一目录探测 {game_id} 失败: {exc}")
            if cached is not None:
                return cached[1].get(target_norm)
            return None

        fresh_map = {
            normalize_key(e.name): e.name
            for e in entries
            if getattr(e, "name", "") and normalize_key(e.name)
        }
        self._catalog_name_cache[game_id] = (time.monotonic(), fresh_map)
        return fresh_map.get(target_norm)

    async def _try_render_local_json(self, game_id: str, canonical: str) -> tuple[str, str | None]:
        """若本地已有结构化 JSON 但缺失 PNG 卡片，直接离线单卡渲染。"""
        game_paths = self.paths.for_game(game_id)
        resolver = self.multi_resolver.get_resolver(game_id)
        json_name, json_path = resolver.resolve_json_path(canonical, data_chars_dir=game_paths.chars_dir)
        if json_path is None:
            return canonical, None
        adapter = self._get_adapter(game_id)
        template_name = getattr(adapter, "template_name", "card_ww.html") if adapter else "card_ww.html"
        target_png = game_paths.cards_dir / f"{json_path.stem}.png"
        try:
            await asyncio.to_thread(
                render_single_json,
                json_path,
                target_png,
                data_dir=self.paths.data_dir,
                game_id=game_id,
                template_name=template_name,
            )
            if target_png.is_file() and target_png.stat().st_size > 0:
                return json_name, str(target_png)
        except Exception as exc:
            logger.warning(f"[game_card] 本地 JSON 离线补绘失败 ({game_id}/{canonical}): {exc}")
        return canonical, None

    async def _sync_single_char_subprocess(self, game_id: str, char_name: str) -> tuple[bool, str]:
        """在外部 Playwright Python 子进程中同步并渲染指定单个角色。"""
        self.paths.ensure_dirs()
        py_exe = await asyncio.to_thread(_select_sync_python, self.sync_python_path)
        cmd = [py_exe, "cli.py", "--game", game_id, "--sync", "--char", char_name]
        if self.http_proxy:
            cmd.extend(["--proxy", self.http_proxy])

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env[ENV_DATA_DIR] = str(self.paths.data_dir)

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
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=180)
            except asyncio.TimeoutError:
                if proc and proc.returncode is None:
                    proc.terminate()
                return False, "同步超时"
            except Exception as exc:
                logger.warning(f"[game_card] 按需同步子进程异常 ({game_id}/{char_name}): {exc}")
                return False, str(exc)

        stdout_text = stdout_b.decode("utf-8", errors="replace")
        stderr_text = stderr_b.decode("utf-8", errors="replace")
        if proc.returncode == 0:
            self._load_aliases()
            return True, ""
        err_tail = (stderr_text.strip() or stdout_text.strip())[-200:]
        logger.warning(f"[game_card] 按需同步 {game_id}/{char_name} 返回 {proc.returncode}: {err_tail}")
        return False, err_tail

    async def _reply_card_with_on_demand(
        self,
        event: AstrMessageEvent,
        game_id: str,
        raw_name: str,
        *,
        not_found_text: str,
    ) -> Any:
        """统一查图管线：本地卡片 -> 本地 JSON 补绘 -> 阶段一目录命中按需单角色同步 -> 未找到提示。"""
        canonical, card_path = self._resolve_card_path(raw_name, game_id=game_id)
        if card_path:
            logger.info(f"[game_card] 命中查询({game_id}): {raw_name} -> {canonical} ({card_path})")
            event.stop_event()
            yield event.image_result(card_path)
            return

        r_name, r_path = await self._try_render_local_json(game_id, canonical)
        if r_path:
            logger.info(f"[game_card] 离线补绘命中({game_id}): {raw_name} -> {r_name} ({r_path})")
            event.stop_event()
            yield event.image_result(r_path)
            return

        if self.enable_on_demand_sync and game_id in self.enabled_games:
            matched_name = await self._lookup_catalog_entry_name(game_id, canonical)
            if matched_name:
                gname = self._adapter_display_map().get(game_id, game_id)
                key = (game_id, matched_name)
                if key in self._in_flight_chars:
                    event.stop_event()
                    yield event.plain_result(
                        f"《{gname}》角色「{matched_name}」正在同步生成中，请稍后再试。"
                    )
                    return

                self._in_flight_chars.add(key)
                event.stop_event()
                yield event.plain_result(
                    f"本地尚未缓存《{gname}》角色「{matched_name}」，正在按需联网同步并生成一图流，请稍候…"
                )
                try:
                    _, err_tail = await self._sync_single_char_subprocess(game_id, matched_name)
                finally:
                    self._in_flight_chars.discard(key)

                _, new_card_path = self._resolve_card_path(matched_name, game_id=game_id)
                if new_card_path:
                    logger.info(
                        f"[game_card] 按需同步成功({game_id}): {raw_name} -> {matched_name} ({new_card_path})"
                    )
                    yield event.image_result(new_card_path)
                    return

                detail = f"（{err_tail}）" if err_tail else ""
                yield event.plain_result(
                    f"按需同步《{gname}》角色「{matched_name}」失败{detail}，请稍后再试或联系管理员执行 /card sync {game_id}。"
                )
                return

        event.stop_event()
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

        proc = subprocess.run(
            cmd,
            cwd=PLUGIN_DIR,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip()[-300:]
            logger.warning(f"[game_card] 阶段二同步 {adapter.game_id} 返回 {proc.returncode}: {err_msg}")
        return {"returncode": proc.returncode}

    async def _push_ready_items(self, ready_items: Sequence[ReadyPushItem]) -> int:
        """向订阅了对应游戏的会话节流推送新就绪的一图流卡片。"""
        sent_count = 0
        for item in ready_items:
            subscribers = self.sub_store.list_subscribers(item.game_id)
            if self.enable_push and subscribers:
                chain = _build_push_message_chain(item.summary_text, item.card_path)
                for umo in subscribers:
                    try:
                        await self.context.send_message(umo, chain)
                        sent_count += 1
                    except Exception as exc:
                        logger.warning(f"[game_card] 推送 {item.char_name} 到 {umo} 失败: {exc}")
                    await asyncio.sleep(1.5)

            # 无论当前有无订阅者均记录为已推送，避免后续新建订阅时向新群补推历史老角色
            self.push_state.mark_pushed(item.game_id, item.entry_id)
        return sent_count

    async def run_patrol_once(
        self,
        *,
        scheduler: UpdateScheduler | None = None,
    ) -> dict[str, Any]:
        """执行一轮全游戏两阶段巡检，并在就绪时自动触发推送。"""
        async with self._sync_lock:
            sched = scheduler or UpdateScheduler(
                runtime_paths=self.paths,
                push_state=self.push_state,
                adapters=self.adapters,
                sync_executor=self._subprocess_sync_executor,
            )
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
    async def on_game_card_query(self, event: AstrMessageEvent):
        """监听「<游戏> xx 一图流」自然语言消息并回复本地高清一图流图片（缺失时支持按需同步）。"""
        msg = _strip_leading_identity_tags(_get_event_message_text(event))
        match = MULTI_QUERY_PATTERN.search(msg)
        if not match:
            return

        game_token = match.group(1).strip()
        raw_name = match.group(2).strip()
        game_id = resolve_game_id(game_token, adapters=self.adapters) or DEFAULT_GAME_ID
        canonical, card_path = self._resolve_card_path(raw_name, game_id=game_id)

        if card_path:
            logger.info(f"[game_card] 命中查询({game_id}): {raw_name} -> {canonical} ({card_path})")
            event.stop_event()
            yield event.image_result(card_path)
            return

        if len(raw_name) > 12 or any(w in raw_name for w in CHAT_NOISE_WORDS):
            return

        gname = self._adapter_display_map().get(game_id, game_id)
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
        ):
            yield res

    async def _handle_card_query(self, event: AstrMessageEvent, raw_query: str) -> Any:
        """统一处理 /card <游戏> <角色>、/card <角色> 与 /一图流 查图请求。"""
        query = str(raw_query or "").strip()
        if not query:
            async for res in self._reply_help(event, ""):
                yield res
            return

        parts = query.split(None, 1)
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
            ):
                yield res
            return

        # 未显式指定游戏前缀时，在已启用游戏中跨作用域精确检索
        hits = self.multi_resolver.resolve_any_game(
            query,
            self.paths,
            enabled_games=self.enabled_games,
        )
        if len(hits) == 1:
            _, _, hit_path = hits[0]
            event.stop_event()
            yield event.image_result(str(hit_path))
            return
        if len(hits) > 1:
            choices = "、".join(f"{names_map.get(gid, gid)}({cname})" for gid, cname, _ in hits)
            yield event.plain_result(
                f"「{query}」在多个游戏中均有匹配：{choices}。\n请补充游戏前缀，例如：/card 鸣潮 {query}"
            )
            return

        if self.enable_on_demand_sync:
            catalog_hits: list[tuple[str, str]] = []
            for gid in self.enabled_games:
                canonical = self.multi_resolver.resolve_name(gid, query)
                matched = await self._lookup_catalog_entry_name(gid, canonical)
                if matched:
                    catalog_hits.append((gid, matched))
            if len(catalog_hits) == 1:
                hit_gid, hit_name = catalog_hits[0]
                gname = names_map.get(hit_gid, hit_gid)
                async for res in self._reply_card_with_on_demand(
                    event,
                    hit_gid,
                    hit_name,
                    not_found_text=f"未找到《{gname}》角色「{query}」的本地一图流卡片。",
                ):
                    yield res
                return
            if len(catalog_hits) > 1:
                choices = "、".join(f"{names_map.get(gid, gid)}({cname})" for gid, cname in catalog_hits)
                yield event.plain_result(
                    f"「{query}」在多个游戏中均有匹配：{choices}。\n请补充游戏前缀，例如：/card 鸣潮 {query}"
                )
                return

        yield event.plain_result(
            f"未找到角色「{query}」的本地一图流卡片，可尝试附带游戏前缀（如：/card zzz 星见雅）。"
        )

    async def _reply_help(self, event: AstrMessageEvent, mode: str = "") -> Any:
        """三层渲染降级输出 Help 卡片：缓存/Playwright PNG -> AstrBot html_render -> 纯文本。"""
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
            logger.warning(f"[game_card] 内置 Playwright 渲染 Help 卡片失败，尝试宿主降级: {exc}")

        # 第 2 层：尝试 AstrBot 宿主 html_render
        renderer = getattr(self, "html_render", None)
        if callable(renderer):
            html_str, _ = build_help_html(**help_kwargs)
            for opts in (_HELP_RENDER_OPTIONS, _HELP_RENDER_COMPAT_OPTIONS):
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
                f"- {name}：基线{baseline}｜观察中 {c.get('watching', 0)}｜已推送 {c.get('pushed', 0)}"
            )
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
        force = False
        game_tokens: list[str] = []
        for tok in tokens:
            if tok.lower() in {"force", "--force", "强制", "全量"}:
                force = True
            else:
                game_tokens.append(tok)

        if not game_tokens or any(t.lower() in {"all", "全部"} for t in game_tokens):
            target_games = list(self.enabled_games)
        else:
            target_games = []
            for gt in game_tokens:
                gid = resolve_game_id(gt, adapters=self.adapters)
                if gid and gid not in target_games:
                    target_games.append(gid)
            if not target_games:
                yield event.plain_result(f"未识别的游戏标识：{' '.join(game_tokens)}")
                return

        umo = event.unified_msg_origin
        self._sync_task = asyncio.create_task(
            self._run_multi_sync_background(umo=umo, game_ids=target_games, force=force)
        )
        mode_text = "全量强制重刷" if force else "增量同步"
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

    async def _run_multi_sync_background(
        self,
        umo: str,
        game_ids: Sequence[str],
        force: bool = False,
    ) -> None:
        self.paths.ensure_dirs()
        py_exe = await asyncio.to_thread(_select_sync_python, self.sync_python_path)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env[ENV_DATA_DIR] = str(self.paths.data_dir)

        summary_lines: list[str] = []
        names_map = self._adapter_display_map()

        async with self._sync_lock:
            try:
                for gid in game_ids:
                    gname = names_map.get(gid, gid)
                    cmd = [py_exe, "cli.py", "--game", gid, "--sync"]
                    if force:
                        cmd.append("--force")
                    if self.http_proxy:
                        cmd.extend(["--proxy", self.http_proxy])

                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        cwd=PLUGIN_DIR,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=env,
                    )
                    self._sync_proc = proc
                    stdout_b, stderr_b = await proc.communicate()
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
                    else:
                        err_tail = (stderr_text.strip() or stdout_text.strip())[-250:]
                        summary_lines.append(f"- {gname}：失败（退出码 {proc.returncode}）{err_tail}")
                self._load_aliases()
                report = "一图流同步完成：\n" + "\n".join(summary_lines)
            except asyncio.CancelledError:
                if self._sync_proc and self._sync_proc.returncode is None:
                    self._sync_proc.terminate()
                raise
            except Exception as e:
                logger.exception(f"[game_card] 后台同步异常: {e}")
                report = f"一图流后台同步异常：{e}"
            finally:
                self._sync_proc = None

        try:
            await self.context.send_message(umo, MessageChain().message(report))
        except Exception as e:
            logger.error(f"[game_card] 发送同步结果消息失败: {e}")

    async def terminate(self) -> None:
        if self._sync_proc and self._sync_proc.returncode is None:
            try:
                self._sync_proc.terminate()
            except Exception:
                pass
        for task in (self._patrol_task, self._sync_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._patrol_task = None
        self._sync_task = None
