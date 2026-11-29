"""鸣潮角色一图流 - AstrBot 插件入口"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    from .core.aliases import AliasResolver
    from .core.paths import ALIASES_PATH, ENV_DATA_DIR, PLUGIN_NAME, RuntimePaths
except ImportError:
    if PLUGIN_DIR not in sys.path:
        sys.path.insert(0, PLUGIN_DIR)
    from core.aliases import AliasResolver
    from core.paths import ALIASES_PATH, ENV_DATA_DIR, PLUGIN_NAME, RuntimePaths

QUERY_PATTERN = re.compile(
    r"鸣潮\s*的?\s*([^，。！？,!?\n]{1,16}?)\s*的?\s*一图流",
    re.IGNORECASE,
)
CHAT_NOISE_WORDS = ("有没有", "怎么", "为什么", "什么", "哪里", "吗", "呢")
_CACHED_SYNC_PYTHON: str | None = None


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


def _discover_python_candidates() -> list[str]:
    """按优先级收集可能已安装 Playwright Chromium 运行时的 Python 路径。"""
    candidates: list[str] = []

    def _add(path: str | None) -> None:
        if path and os.path.isfile(path) and path not in candidates:
            candidates.append(path)

    _add(os.environ.get("WW_CARD_PYTHON"))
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


def _select_sync_python() -> str:
    """选择已就绪 jinja2、Pillow 与 Playwright Chromium 的 Python 解释器。"""
    global _CACHED_SYNC_PYTHON
    if _CACHED_SYNC_PYTHON and os.path.isfile(_CACHED_SYNC_PYTHON):
        return _CACHED_SYNC_PYTHON
    for candidate in _discover_python_candidates():
        if _python_has_runtime(candidate):
            _CACHED_SYNC_PYTHON = candidate
            return candidate
    return sys.executable


class WwCardPlugin(Star):
    """鸣潮角色一图流查图与自动同步插件。"""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        self.paths = RuntimePaths.from_data_dir(self.data_dir)
        self.paths.ensure_dirs()
        self.resolver = AliasResolver(ALIASES_PATH)
        self._sync_task: asyncio.Task | None = None
        self._sync_proc: asyncio.subprocess.Process | None = None
        logger.info(
            f"[ww_card] 已加载 {len(self.resolver.exact)} 条角色别名映射，"
            f"持久化数据目录: {self.paths.data_dir}"
        )

    def _load_aliases(self) -> None:
        if not os.path.isfile(ALIASES_PATH):
            logger.warning(f"[ww_card] 别名文件不存在: {ALIASES_PATH}")
            return
        try:
            count = self.resolver.reload()
            logger.info(f"[ww_card] 已加载 {count} 条角色别名映射")
        except Exception as e:
            logger.error(f"[ww_card] 加载别名文件失败: {e}")

    def _resolve_card_path(self, raw_name: str) -> tuple[str, str | None]:
        """将输入角色名/外号归一化并定位本地卡片 PNG 绝对路径。"""
        canonical, path = self.resolver.resolve_card_path(raw_name, self.paths.cards_dir)
        return canonical, str(path) if path else None

    @filter.regex(QUERY_PATTERN)
    async def on_ww_card_query(self, event: AstrMessageEvent):
        """监听“鸣潮 xx 一图流”消息并回复本地高清一图流图片。"""
        msg = event.get_message_str().strip()
        match = QUERY_PATTERN.search(msg)
        if not match:
            return

        raw_name = match.group(1).strip()
        canonical, card_path = self._resolve_card_path(raw_name)

        if card_path:
            logger.info(f"[ww_card] 命中查询: {raw_name} -> {canonical} ({card_path})")
            event.stop_event()
            yield event.image_result(card_path)
            return

        if len(raw_name) <= 10 and not any(w in raw_name for w in CHAT_NOISE_WORDS):
            event.stop_event()
            yield event.plain_result(
                f"未找到角色「{raw_name}」的一图流卡片（归一化名称：{canonical}）。\n"
                "请检查角色名或尝试常见简称；漂泊者请区分形态，例如：光主、暗主、风主、雷主。"
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("更新鸣潮一图流")
    async def cmd_update_ww_cards(self, event: AstrMessageEvent, arg: str = ""):
        """管理员指令：后台异步增量同步库街区鸣潮一图流数据。"""
        if self._sync_task and not self._sync_task.done():
            yield event.plain_result("鸣潮一图流后台同步正在运行中，请等待本轮完成后再试。")
            return

        core_syncer = os.path.join(PLUGIN_DIR, "core", "syncer.py")
        if not os.path.isfile(core_syncer):
            yield event.plain_result(f"同步核心模块不存在：{core_syncer}")
            return

        force = arg.strip().lower() in ("force", "--force", "强制", "全量")
        umo = event.unified_msg_origin
        self._sync_task = asyncio.create_task(
            self._run_sync_background(umo=umo, force=force)
        )
        mode_text = "全量强制重刷" if force else "增量同步"
        yield event.plain_result(
            f"已启动鸣潮一图流后台{mode_text}任务，期间不影响正常聊天，完成后会自动发送更新结果。"
        )

    async def _run_sync_background(
        self,
        umo: str,
        force: bool = False,
        extra_args: list[str] | None = None,
    ) -> None:
        self.paths.ensure_dirs()
        cards_dir = str(self.paths.cards_dir)
        before_cards: set[str] = set()
        if os.path.isdir(cards_dir):
            before_cards = {
                os.path.splitext(f)[0]
                for f in os.listdir(cards_dir)
                if f.lower().endswith(".png")
            }

        py_exe = await asyncio.to_thread(_select_sync_python)
        cmd = [py_exe, "-m", "core.syncer"]
        if force:
            cmd.append("--force")
        if extra_args:
            cmd.extend(extra_args)

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env[ENV_DATA_DIR] = str(self.paths.data_dir)

        try:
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

            ok_names = re.findall(r"->\s*OK:\s*(.+?)\.json\b", stdout_text)
            added = [n for n in ok_names if n not in before_cards]
            updated = [n for n in ok_names if n in before_cards]
            done_match = re.search(
                r"\[DONE\]\s*total=(\d+),\s*updated=(\d+),\s*skipped=(\d+),\s*failed=(\d+)",
                stdout_text,
            )

            self._load_aliases()

            if proc.returncode == 0:
                lines = ["鸣潮一图流同步完成："]
                if done_match:
                    total, upd_cnt, skip_cnt, fail_cnt = done_match.groups()
                    lines.append(
                        f"- 统计：共 {total} 名角色｜新增/更新 {upd_cnt}｜跳过未变动 {skip_cnt}｜失败 {fail_cnt}"
                    )
                if added:
                    lines.append(f"- 本次新增（{len(added)}）：{'、'.join(added)}")
                if updated:
                    lines.append(f"- 本次更新（{len(updated)}）：{'、'.join(updated)}")
                if not added and not updated:
                    lines.append("- 本次无新增或变更角色，全部已是最新。")
                report = "\n".join(lines)
            else:
                err_tail = (stderr_text.strip() or stdout_text.strip())[-400:]
                report = (
                    f"鸣潮一图流同步失败（退出码 {proc.returncode}）。\n"
                    f"已处理：{len(ok_names)} 名角色。\n"
                    f"错误摘要：\n{err_tail}"
                )
        except asyncio.CancelledError:
            if self._sync_proc and self._sync_proc.returncode is None:
                self._sync_proc.terminate()
            raise
        except Exception as e:
            logger.exception(f"[ww_card] 后台同步异常: {e}")
            report = f"鸣潮一图流同步异常：{e}"
        finally:
            self._sync_proc = None

        try:
            await self.context.send_message(umo, MessageChain().message(report))
        except Exception as e:
            logger.error(f"[ww_card] 发送同步结果消息失败: {e}")

    async def terminate(self) -> None:
        if self._sync_proc and self._sync_proc.returncode is None:
            try:
                self._sync_proc.terminate()
            except Exception:
                pass
        if self._sync_task and not self._sync_task.done():
            self._sync_task.cancel()
