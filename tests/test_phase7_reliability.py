"""Phase 7 稳定性、并发锁粒度、状态机与边界安全离线单测（零网络、零真实 AstrBot）。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest import mock

import cli
from api_server import _LAST_ONLINE_SYNC_AT, dispatch_api_request
from core import (
    CatalogEntry,
    PushStateStore,
    RuntimePaths,
    SubscriptionStore,
    UpdateScheduler,
    get_adapter,
    render_and_commit_character,
    rewrite_paths_for_render,
    safe_filename,
)
from core.bwiki import (
    is_bwiki_retryable_error,
    reset_bwiki_rate_limiter,
    wait_bwiki_slot,
)
from core.paths import ROOT_DIR
from core.scheduler import ReadyPushItem
from tests.test_phase4_scheduler import (
    _FakeAdapter,
    _FakeContext,
    _FakeEvent,
    _collect_async_gen,
    _install_astrbot_stubs,
    _restore_modules,
)


class _StopTrackingEvent(_FakeEvent):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stop_calls = 0

    def stop_event(self) -> None:
        self.stop_calls += 1


def _load_main_module(data_dir: Path, mod_name: str):
    saved_mods = _install_astrbot_stubs(data_dir)
    spec = importlib.util.spec_from_file_location(mod_name, ROOT_DIR / "main.py")
    assert spec and spec.loader
    main_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main_mod)
    return main_mod, saved_mods


class TestPhase7Reliability(unittest.TestCase):
    def test_core_and_main_import_without_playwright_or_pil(self) -> None:
        script = """
import importlib
import importlib.abc
import sys
import tempfile
import types
from pathlib import Path

root_dir = Path(sys.argv[1]).resolve()
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

class _BlockPkgs(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".", 1)[0]
        if top in {"playwright", "PIL"}:
            raise ModuleNotFoundError(f"blocked {fullname}")
        return None

sys.meta_path.insert(0, _BlockPkgs())

core = importlib.import_module("core")
adapters = core.discover_adapters(refresh=True)
assert [a.game_id for a in adapters] == ["wuthering_waves", "zzz", "endfield", "nte"], adapters

with tempfile.TemporaryDirectory() as tmp:
    data_dir = Path(tmp) / "plugin_data"
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")
    comp_mod = types.ModuleType("astrbot.api.message_components")

    class _Logger:
        def info(self, *a, **kw): pass
        def warning(self, *a, **kw): pass
        def error(self, *a, **kw): pass
        def exception(self, *a, **kw): pass

    class _Filter:
        class PermissionType:
            ADMIN = "ADMIN"
        @staticmethod
        def regex(*a, **kw): return lambda fn: fn
        @staticmethod
        def command(*a, **kw): return lambda fn: fn
        @staticmethod
        def permission_type(*a, **kw): return lambda fn: fn
        @staticmethod
        def command_group(*a, **kw):
            def _dec(fn):
                fn.command = lambda *_a, **_kw: (lambda f: f)
                return fn
            return _dec

    class _Star:
        def __init__(self, ctx): self.context = ctx

    class _StarTools:
        @staticmethod
        def get_data_dir(_name=""): return data_dir

    api_mod.logger = _Logger()
    event_mod.AstrMessageEvent = object
    event_mod.MessageChain = object
    event_mod.filter = _Filter()
    star_mod.Context = object
    star_mod.Star = _Star
    star_mod.StarTools = _StarTools
    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.api.message_components"] = comp_mod

    main_mod = importlib.import_module("main")
    assert hasattr(main_mod, "GameCardPlugin")
"""
        res = subprocess.run(
            [sys.executable, "-c", script, str(ROOT_DIR)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")

    def test_manual_sync_timeout_kills_proc_and_releases_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            main_mod, saved_mods = _load_main_module(data_dir, "game_card_main_p7_timeout")
            try:
                ctx = _FakeContext()
                plugin = main_mod.GameCardPlugin(ctx, config={"enable_auto_sync": False})
                plugin._manual_sync_game_timeout = 0.05

                class _HangingProc:
                    def __init__(self) -> None:
                        self.returncode: int | None = None
                        self.terminated = False
                        self.killed = False
                        self.waited = 0

                    async def communicate(self):
                        await asyncio.sleep(5.0)
                        return b"", b""

                    def terminate(self) -> None:
                        self.terminated = True

                    def kill(self) -> None:
                        self.killed = True
                        self.returncode = -9

                    async def wait(self) -> int:
                        self.waited += 1
                        if self.killed:
                            self.returncode = -9
                            return -9
                        await asyncio.sleep(5.0)
                        return 0

                class _OkProc:
                    def __init__(self) -> None:
                        self.returncode: int | None = 0

                    async def communicate(self):
                        return b"[DONE] total=2, updated=1, skipped=1, failed=0\n", b""

                    def terminate(self) -> None:
                        pass

                    def kill(self) -> None:
                        pass

                    async def wait(self) -> int:
                        return 0

                hang_proc = _HangingProc()
                ok_proc = _OkProc()
                spawned = [hang_proc, ok_proc]

                async def fake_exec(*_args, **_kwargs):
                    return spawned.pop(0)

                async def fake_to_thread(fn, *args, **kwargs):
                    return fn(*args, **kwargs)

                async def run_test() -> None:
                    orig_wait_for = main_mod.asyncio.wait_for

                    async def fast_wait_for(aw, timeout=None):
                        # 让 _terminate_async_proc 内的 grace wait 也快速超时触发 kill()
                        eff_timeout = 0.02 if timeout == 3.0 else timeout
                        return await orig_wait_for(aw, timeout=eff_timeout)

                    with (
                        mock.patch.object(main_mod.asyncio, "create_subprocess_exec", side_effect=fake_exec),
                        mock.patch.object(main_mod.asyncio, "to_thread", side_effect=fake_to_thread),
                        mock.patch.object(main_mod, "_select_sync_python", return_value=sys.executable),
                        mock.patch.object(main_mod.asyncio, "wait_for", side_effect=fast_wait_for),
                    ):
                        await plugin._run_multi_sync_background("group:1", ["wuthering_waves", "zzz"])

                asyncio.run(run_test())
                self.assertTrue(hang_proc.terminated)
                self.assertTrue(hang_proc.killed)
                self.assertGreaterEqual(hang_proc.waited, 2)
                self.assertFalse(plugin._sync_lock.locked())
                self.assertEqual(len(plugin._active_async_procs), 0)
                self.assertIsNone(plugin._sync_proc)
                self.assertEqual(len(ctx.sent), 1)
                msg = ctx.sent[0][1].texts[0]
                self.assertIn("同步超时", msg)
                self.assertIn("新增/更新 1", msg)
            finally:
                sys.modules.pop("game_card_main_p7_timeout", None)
                _restore_modules(saved_mods)

    def test_on_demand_lock_busy_fast_fail_and_terminate_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            main_mod, saved_mods = _load_main_module(data_dir, "game_card_main_p7_lock")
            try:
                plugin = main_mod.GameCardPlugin(_FakeContext(), config={"enable_auto_sync": False})
                zzz_adapter = plugin._get_adapter("zzz")
                assert zzz_adapter is not None

                class _FakeAsyncProc:
                    def __init__(self) -> None:
                        self.returncode: int | None = None
                        self.terminated = False
                        self.waited = False

                    def terminate(self) -> None:
                        self.terminated = True

                    def kill(self) -> None:
                        self.returncode = -9

                    async def wait(self) -> int:
                        self.waited = True
                        self.returncode = 0
                        return 0

                class _FakeSyncPopen:
                    def __init__(self) -> None:
                        self.terminated = False
                        self.waited = False
                        self._rc: int | None = None

                    def poll(self) -> int | None:
                        return self._rc

                    def terminate(self) -> None:
                        self.terminated = True

                    def kill(self) -> None:
                        self._rc = -9

                    def wait(self, timeout=None) -> int:
                        self.waited = True
                        self._rc = 0
                        return 0

                async def run_test() -> None:
                    # 1. 锁被占用时直接提示忙碌，不发“正在同步”也不拉起子进程
                    await plugin._sync_lock.acquire()
                    try:
                        with (
                            mock.patch.object(
                                zzz_adapter,
                                "probe_catalog",
                                return_value=[CatalogEntry(entry_id="1", name="挽昼", update_at="u1")],
                            ),
                            mock.patch.object(
                                plugin,
                                "_sync_single_char_subprocess",
                                side_effect=AssertionError("锁忙时不应触发子进程"),
                            ),
                        ):
                            ev = _StopTrackingEvent(umo="group:1", message_str="绝区零 挽昼 一图流")
                            replies = []
                            async for item in plugin.on_game_card_query(ev):
                                replies.append(item)
                            self.assertEqual(len(replies), 1)
                            self.assertIn("后台正在执行同步/巡检任务", replies[0][1])
                            self.assertEqual(ev.stop_calls, 1)
                    finally:
                        plugin._sync_lock.release()

                    # 2. terminate() 清理所有活跃 async 子进程与 sync Popen 子进程
                    ap = _FakeAsyncProc()
                    sp = _FakeSyncPopen()
                    plugin._active_async_procs.add(ap)  # type: ignore[arg-type]
                    with plugin._active_sync_procs_lock:
                        plugin._active_sync_procs.add(sp)  # type: ignore[arg-type]

                    await plugin.terminate()
                    self.assertTrue(ap.terminated and ap.waited)
                    self.assertTrue(sp.terminated and sp.waited)
                    self.assertEqual(len(plugin._active_async_procs), 0)
                    self.assertEqual(len(plugin._active_sync_procs), 0)

                asyncio.run(run_test())
            finally:
                sys.modules.pop("game_card_main_p7_lock", None)
                _restore_modules(saved_mods)

    def test_patrol_lock_granularity_no_lock_on_noop_and_push_outside_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            main_mod, saved_mods = _load_main_module(data_dir, "game_card_main_p7_patrol")
            try:
                ctx = _FakeContext()
                plugin = main_mod.GameCardPlugin(
                    ctx,
                    config={
                        "enabled_games": ["endfield"],
                        "enable_auto_sync": False,
                        "enable_push": True,
                    },
                )
                plugin.sub_store.subscribe("group:1", ["endfield"])

                class _SpyLock:
                    def __init__(self) -> None:
                        self._inner = asyncio.Lock()
                        self.acquire_count = 0

                    def locked(self) -> bool:
                        return self._inner.locked()

                    async def acquire(self) -> bool:
                        self.acquire_count += 1
                        return await self._inner.acquire()

                    def release(self) -> None:
                        self._inner.release()

                    async def __aenter__(self):
                        await self.acquire()
                        return self

                    async def __aexit__(self, exc_type, exc, tb):
                        self.release()
                        return False

                spy_lock = _SpyLock()
                plugin._sync_lock = spy_lock  # type: ignore[assignment]

                ef = _FakeAdapter(
                    "endfield",
                    "明日方舟：终末地",
                    catalog=[CatalogEntry(entry_id="1", name="佩丽卡", update_at="v1")],
                )
                plugin.push_state.seed_baseline("endfield", ef.catalog)

                def fake_sync(adapter, char_names, *, data_dir, proxy=None, force=True):
                    gp = RuntimePaths.from_data_dir(data_dir).for_game(adapter.game_id)
                    gp.ensure_dirs()
                    for cname in char_names:
                        sname = safe_filename(cname)
                        (gp.chars_dir / f"{sname}.json").write_text(
                            json.dumps({"character": {"name": cname, "rarity": 6}}),
                            encoding="utf-8",
                        )
                        (gp.cards_dir / f"{sname}.png").write_bytes(b"PNG")
                    return {"returncode": 0}

                sched = UpdateScheduler(
                    runtime_paths=plugin.paths,
                    push_state=plugin.push_state,
                    adapters=[ef],
                    sync_executor=fake_sync,
                )

                lock_states_during_push: list[bool] = []
                orig_send = ctx.send_message

                async def spy_send(umo: str, chain: Any) -> None:
                    lock_states_during_push.append(spy_lock.locked())
                    await orig_send(umo, chain)

                ctx.send_message = spy_send  # type: ignore[method-assign]

                async def run_test() -> None:
                    # 无更新时，阶段一探测不拿 _sync_lock
                    rep_noop = await plugin.run_patrol_once(scheduler=sched)
                    self.assertEqual(rep_noop["ready"], 0)
                    self.assertEqual(spy_lock.acquire_count, 0)

                    # 有新角色时，仅阶段二拿 1 次锁，推送在锁外执行
                    ef.catalog.append(CatalogEntry(entry_id="2", name="莱万汀", update_at="v1"))
                    with mock.patch.object(main_mod.asyncio, "sleep", return_value=None):
                        rep_new = await plugin.run_patrol_once(scheduler=sched)
                    self.assertEqual(rep_new["ready"], 1)
                    self.assertEqual(rep_new["pushed"], 1)
                    self.assertEqual(spy_lock.acquire_count, 1)
                    self.assertEqual(lock_states_during_push, [False])

                asyncio.run(run_test())
            finally:
                sys.modules.pop("game_card_main_p7_patrol", None)
                _restore_modules(saved_mods)

    def test_scheduler_silent_update_cap_failed_returncode_and_batch_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            gp = paths.for_game("endfield")
            gp.ensure_dirs()
            state = PushStateStore(paths.push_state_path)
            t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

            initial = [CatalogEntry(entry_id=str(i), name=f"干员{i}", update_at="r1") for i in range(8)]
            for e in initial:
                (gp.chars_dir / f"{e.name}.json").write_text(
                    json.dumps({"character": {"name": e.name}, "meta": {"catalog_update_at": "r1"}}),
                    encoding="utf-8",
                )
                (gp.cards_dir / f"{e.name}.png").write_bytes(b"OLD-PNG")
            state.seed_baseline("endfield", initial, now=t0)

            ef = _FakeAdapter(
                "endfield",
                "明日方舟：终末地",
                catalog=[CatalogEntry(entry_id=str(i), name=f"干员{i}", update_at="r2") for i in range(8)],
            )

            batches_seen: list[list[str]] = []

            def fake_fail_sync(_adapter, names, **_kwargs):
                batches_seen.append(list(names))
                return {"returncode": 1, "timed_out": False}

            sched = UpdateScheduler(
                runtime_paths=paths,
                push_state=state,
                adapters=[ef],
                sync_executor=fake_fail_sync,
            )

            # 1. 静默更新限制为 3 名，且 returncode=1 且文件未更新时不推进 update_at
            rep1 = sched.run_cycle(max_silent_updates_per_cycle=3, now=t0 + timedelta(hours=1))
            self.assertEqual(len(batches_seen), 1)
            self.assertEqual(len(batches_seen[0]), 3)
            self.assertEqual(len(rep1.game_reports[0].failed_names), 3)
            self.assertEqual(rep1.game_reports[0].synced_count, 0)
            for i in range(8):
                self.assertEqual(state._data["games"]["endfield"]["entries"][str(i)]["update_at"], "r1")

            # 2. 新增角色与静默更新同轮存在时，静默批次超时不破坏推送批次状态
            ef.catalog.append(CatalogEntry(entry_id="99", name="新干员", update_at="r1"))
            batches_seen.clear()

            def mixed_sync(adapter, names, *, data_dir, proxy=None, force=True):
                batches_seen.append(list(names))
                if names == ["新干员"]:
                    gpath = RuntimePaths.from_data_dir(data_dir).for_game(adapter.game_id)
                    (gpath.chars_dir / "新干员.json").write_text(
                        json.dumps({"character": {"name": "新干员", "rarity": 6}}),
                        encoding="utf-8",
                    )
                    (gpath.cards_dir / "新干员.png").write_bytes(b"NEW-PNG")
                    return {"returncode": 0, "timed_out": False}
                return {"returncode": -1, "timed_out": True}

            sched.sync_executor = mixed_sync
            rep2 = sched.run_cycle(max_silent_updates_per_cycle=2, now=t0 + timedelta(hours=2))
            self.assertEqual(batches_seen[0], ["新干员"])
            self.assertEqual(len(batches_seen[1]), 2)
            self.assertEqual([x.char_name for x in rep2.ready_items], ["新干员"])
            self.assertEqual(len(rep2.game_reports[0].failed_names), 2)

    def test_render_and_commit_character_atomic_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            gp = paths.for_game("zzz")
            gp.ensure_dirs()
            json_path = gp.chars_dir / "星见雅.json"
            md_path = gp.kb_docs_dir / "星见雅.md"
            png_path = gp.cards_dir / "星见雅.png"

            json_path.write_text('{"version": "old"}', encoding="utf-8")
            md_path.write_text("old md", encoding="utf-8")
            png_path.write_bytes(b"OLD-PNG")

            with mock.patch("core.renderer.render_card_png", side_effect=RuntimeError("broken image")):
                with self.assertRaises(RuntimeError):
                    render_and_commit_character(
                        None,
                        None,  # type: ignore[arg-type]
                        {"version": "new"},
                        "new md",
                        json_path,
                        md_path,
                        png_path,
                        runtime_paths=gp,
                        game_id="zzz",
                    )

            # 失败时旧 PNG / MD / JSON 必须完整保留
            self.assertEqual(png_path.read_bytes(), b"OLD-PNG")
            self.assertEqual(md_path.read_text(encoding="utf-8"), "old md")
            self.assertEqual(json_path.read_text(encoding="utf-8"), '{"version": "old"}')

            def fake_render_png(_page, _env, _cj, out_path: Path, **_kw):
                Path(out_path).write_bytes(b"NEW-PNG")
                return (900, 1200)

            with mock.patch("core.renderer.render_card_png", side_effect=fake_render_png):
                size = render_and_commit_character(
                    None,
                    None,  # type: ignore[arg-type]
                    {"version": "new"},
                    "new md",
                    json_path,
                    md_path,
                    png_path,
                    runtime_paths=gp,
                    game_id="zzz",
                )

            self.assertEqual(size, (900, 1200))
            self.assertEqual(png_path.read_bytes(), b"NEW-PNG")
            self.assertEqual(md_path.read_text(encoding="utf-8"), "new md")
            self.assertEqual(json.loads(json_path.read_text(encoding="utf-8"))["version"], "new")

    def test_adapters_return_stats_without_system_exit_and_cli_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            for gid in ("wuthering_waves", "zzz", "endfield", "nte"):
                gp = paths.for_game(gid)
                gp.ensure_dirs()
                (gp.chars_dir / "坏数据.json").write_text("{broken-json", encoding="utf-8")

            fake_pw_cm = mock.MagicMock()
            fake_browser = mock.MagicMock()
            fake_pw_cm.__enter__.return_value.chromium.launch.return_value = fake_browser
            fake_pw_mod = mock.MagicMock(sync_playwright=mock.MagicMock(return_value=fake_pw_cm))

            with mock.patch.dict(sys.modules, {"playwright": mock.MagicMock(), "playwright.sync_api": fake_pw_mod}):
                for gid in ("wuthering_waves", "zzz", "endfield", "nte"):
                    adapter = get_adapter(gid)
                    stats = adapter.sync_all(render_only=True, data_dir=paths.data_dir)
                    self.assertEqual(stats["failed"], 1)

                rc = cli.main(["--game", "zzz", "--sync", "--render-only", "--data-dir", str(paths.data_dir)])
                self.assertEqual(rc, 1)

    def test_api_server_auth_cooldown_and_error_handling(self) -> None:
        _LAST_ONLINE_SYNC_AT.clear()
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            gp_zzz = paths.for_game("zzz")
            gp_zzz.ensure_dirs()
            (gp_zzz.cards_dir / "星见雅.png").write_bytes(b"ZZZ-PNG")

            # 1. /health 免鉴权，其余端点校验 Bearer / X-API-Token / query token
            st_h, _, _, _ = dispatch_api_request("/health", runtime_paths=paths, api_token="t123")
            self.assertEqual(st_h, HTTPStatus.OK)

            st_unauth, _, _, _ = dispatch_api_request("/card?game=zzz&name=星见雅", runtime_paths=paths, api_token="t123")
            self.assertEqual(st_unauth, HTTPStatus.UNAUTHORIZED)

            st_bearer, _, _, _ = dispatch_api_request(
                "/card?game=zzz&name=星见雅",
                runtime_paths=paths,
                api_token="t123",
                headers={"Authorization": "Bearer t123"},
            )
            self.assertEqual(st_bearer, HTTPStatus.OK)

            st_x, _, _, _ = dispatch_api_request(
                "/games",
                runtime_paths=paths,
                api_token="t123",
                headers={"X-API-Token": "t123"},
            )
            self.assertEqual(st_x, HTTPStatus.OK)

            # 2. 在线同步冷却限流返回 429
            zzz_adapter = get_adapter("zzz")
            with mock.patch.object(
                zzz_adapter,
                "ensure_character_card",
                return_value=("挽昼", gp_zzz.cards_dir / "星见雅.png"),
            ):
                st1, _, _, _ = dispatch_api_request(
                    "/card?game=zzz&name=挽昼",
                    runtime_paths=paths,
                    allow_online_sync=True,
                    sync_cooldown_seconds=60.0,
                )
                self.assertEqual(st1, HTTPStatus.OK)
                st2, _, _, hdr2 = dispatch_api_request(
                    "/card?game=zzz&name=挽昼",
                    runtime_paths=paths,
                    allow_online_sync=True,
                    sync_cooldown_seconds=60.0,
                )
                self.assertEqual(st2, HTTPStatus.TOO_MANY_REQUESTS)
                self.assertIn("Retry-After", hdr2)

            # 3. 适配器抛普通异常时返回 500 JSON，不崩溃
            with mock.patch.object(
                zzz_adapter,
                "ensure_character_card",
                side_effect=RuntimeError("mocked sync failure"),
            ):
                st_err, _, body_err, _ = dispatch_api_request(
                    "/card?game=zzz&name=星见雅",
                    runtime_paths=paths,
                )
                self.assertEqual(st_err, HTTPStatus.INTERNAL_SERVER_ERROR)
                self.assertIn("mocked sync failure", body_err.decode("utf-8"))

    def test_corrupt_subscription_and_push_state_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sub_path = Path(tmp) / "subscriptions.json"
            state_path = Path(tmp) / "push_state.json"
            sub_path.write_text("{bad json!!!", encoding="utf-8")
            state_path.write_text('{"version": 1, "games": "not-a-dict"}', encoding="utf-8")

            alerts: list[tuple[Path, Path | None, str]] = []

            def on_corrupt(src: Path, bak: Path | None, reason: str) -> None:
                alerts.append((src, bak, reason))

            sub_store = SubscriptionStore(sub_path, on_corrupt=on_corrupt)
            push_store = PushStateStore(state_path, on_corrupt=on_corrupt)

            self.assertEqual(len(alerts), 2)
            self.assertIsNotNone(sub_store.last_corrupt_backup)
            self.assertIsNotNone(push_store.last_corrupt_backup)
            assert sub_store.last_corrupt_backup is not None
            assert push_store.last_corrupt_backup is not None
            self.assertTrue(sub_store.last_corrupt_backup.is_file())
            self.assertIn(".corrupt-", sub_store.last_corrupt_backup.name)
            self.assertEqual(sub_store.last_corrupt_backup.read_text(encoding="utf-8"), "{bad json!!!")
            self.assertTrue(push_store.last_corrupt_backup.is_file())
            self.assertEqual(sub_store.list_subscribers("zzz"), [])
            self.assertFalse(push_store.is_baseline_seeded("zzz"))

    def test_bwiki_shared_threadsafe_rate_limiter_and_http_code(self) -> None:
        reset_bwiki_rate_limiter()
        timestamps: list[float] = []
        ts_lock = threading.Lock()

        def worker() -> None:
            wait_bwiki_slot(0.08)
            with ts_lock:
                timestamps.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        timestamps.sort()
        self.assertEqual(len(timestamps), 3)
        self.assertGreaterEqual(timestamps[1] - timestamps[0], 0.06)
        self.assertGreaterEqual(timestamps[2] - timestamps[1], 0.06)

        err_567 = urllib.error.HTTPError("https://example.com", 567, "Rate", {}, BytesIO(b""))
        err_429 = urllib.error.HTTPError("https://example.com", 429, "TooMany", {}, BytesIO(b""))
        err_404 = urllib.error.HTTPError("https://example.com", 404, "NotFound", {}, BytesIO(b""))
        try:
            self.assertTrue(is_bwiki_retryable_error(err_567))
            self.assertTrue(is_bwiki_retryable_error(err_429))
            self.assertFalse(is_bwiki_retryable_error(err_404))
            self.assertTrue(is_bwiki_retryable_error(RuntimeError("HTTP Error 567: rate")))
            self.assertFalse(is_bwiki_retryable_error(RuntimeError("generic 567 error")))
        finally:
            err_567.close()
            err_429.close()
            err_404.close()

    def test_push_all_failed_retries_up_to_limit_and_partial_success_marks_pushed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            main_mod, saved_mods = _load_main_module(data_dir, "game_card_main_p7_push")
            try:
                ctx = _FakeContext(fail_umos={"group:bad1", "group:bad2"})
                plugin = main_mod.GameCardPlugin(
                    ctx,
                    config={"enable_auto_sync": False, "enable_push": True},
                )
                gp = plugin.paths.for_game("endfield")
                gp.ensure_dirs()
                card = gp.cards_dir / "莱万汀.png"
                card.write_bytes(b"PNG")
                json_p = gp.chars_dir / "莱万汀.json"
                json_p.write_text('{"character":{"name":"莱万汀"}}', encoding="utf-8")

                entry = CatalogEntry(entry_id="11", name="莱万汀", update_at="v1")
                plugin.push_state.seed_baseline("endfield", [CatalogEntry(entry_id="10", name="佩丽卡")])
                plugin.push_state.record_sync_outcome("endfield", entry, ready=True, is_new_or_watching=True)

                item = ReadyPushItem(
                    game_id="endfield",
                    game_display_name="明日方舟：终末地",
                    entry_id="11",
                    char_name="莱万汀",
                    card_path=card,
                    json_path=json_p,
                    is_ready=True,
                    summary_text="test",
                )

                # 全部失败时前 2 次保留 ready，第 3 次达到上限后标为 pushed 止损
                plugin.sub_store.subscribe("group:bad1", ["endfield"])
                plugin.sub_store.subscribe("group:bad2", ["endfield"])

                async def run_all_fail() -> None:
                    with mock.patch.object(main_mod.asyncio, "sleep", return_value=None):
                        await plugin._push_ready_items([item])
                        self.assertEqual(len(plugin.push_state.get_pending_ready_items("endfield")), 1)
                        await plugin._push_ready_items([item])
                        self.assertEqual(len(plugin.push_state.get_pending_ready_items("endfield")), 1)
                        await plugin._push_ready_items([item])
                        self.assertEqual(len(plugin.push_state.get_pending_ready_items("endfield")), 0)

                asyncio.run(run_all_fail())

                # 部分成功（1 个成功 + 1 个失败）应立即标为 pushed
                entry2 = CatalogEntry(entry_id="12", name="陈千语", update_at="v1")
                plugin.push_state.record_sync_outcome("endfield", entry2, ready=True, is_new_or_watching=True)
                plugin.sub_store.subscribe("group:good", ["endfield"])
                item2 = ReadyPushItem(
                    game_id="endfield",
                    game_display_name="明日方舟：终末地",
                    entry_id="12",
                    char_name="陈千语",
                    card_path=card,
                    json_path=json_p,
                    is_ready=True,
                    summary_text="test2",
                )

                async def run_partial() -> None:
                    with mock.patch.object(main_mod.asyncio, "sleep", return_value=None):
                        sent = await plugin._push_ready_items([item2])
                        self.assertEqual(sent, 1)
                        self.assertEqual(len(plugin.push_state.get_pending_ready_items("endfield")), 0)

                asyncio.run(run_partial())
            finally:
                sys.modules.pop("game_card_main_p7_push", None)
                _restore_modules(saved_mods)

    def test_ww_probe_catalog_pagination_cap_and_duplicate_page_break(self) -> None:
        ww = get_adapter("wuthering_waves")

        class _FakeResp:
            def __init__(self, payload: dict[str, Any]) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        # 场景 A：接口忽略 page 参数每次返回相同一页且 total 很大 -> 必须在第 2 页立刻跳出
        dup_calls = 0

        def dup_open(req, timeout=15.0):
            nonlocal dup_calls
            dup_calls += 1
            recs = [
                {"entryId": f"id_{i}", "name": f"角色_{i}", "content": {"updateAt": "u1"}}
                for i in range(100)
            ]
            return _FakeResp({"data": {"results": {"total": 9999, "records": recs}}})

        fake_opener = mock.MagicMock(open=mock.MagicMock(side_effect=dup_open))
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            entries = ww.probe_catalog()
            self.assertEqual(len(entries), 100)
            self.assertEqual(dup_calls, 2)

        # 场景 B：持续返回不同页但超过 max_pages -> 在 max_pages 处停止
        page_calls = 0

        def many_open(req, timeout=15.0):
            nonlocal page_calls
            page_calls += 1
            recs = [
                {"entryId": f"p{page_calls}_{i}", "name": f"角色_{page_calls}_{i}", "content": {"updateAt": "u1"}}
                for i in range(100)
            ]
            return _FakeResp({"data": {"results": {"total": 99999, "records": recs}}})

        fake_opener2 = mock.MagicMock(open=mock.MagicMock(side_effect=many_open))
        with mock.patch("urllib.request.build_opener", return_value=fake_opener2):
            entries2 = ww.probe_catalog(max_pages=3)
            self.assertEqual(len(entries2), 300)
            self.assertEqual(page_calls, 3)

    def test_safe_filename_rewrite_paths_and_card_stop_event(self) -> None:
        # 1. Windows 保留名与末尾点清洗
        self.assertEqual(safe_filename("CON"), "_CON")
        self.assertEqual(safe_filename("nul.txt"), "_nul.txt")
        self.assertEqual(safe_filename("LPT1"), "_LPT1")
        self.assertEqual(safe_filename("角色名... "), "角色名")

        # 2. rewrite_paths_for_render 拒绝路径穿越与根外绝对路径，允许根内路径
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "game_root"
            assets = root / "assets"
            assets.mkdir(parents=True)
            inside = assets / "ok.png"
            inside.write_bytes(b"OK")
            outside = Path(tmp) / "secret.png"
            outside.write_bytes(b"NO")

            rewritten = rewrite_paths_for_render(
                {
                    "ok_rel_local": "assets/ok.png",
                    "ok_abs_local": str(inside),
                    "trav_local": "../secret.png",
                    "out_abs_local": str(outside),
                },
                base_dir=root,
            )
            self.assertTrue(rewritten["ok_rel_local"].startswith("file://"))
            self.assertTrue(rewritten["ok_abs_local"].startswith("file://"))
            self.assertEqual(rewritten["trav_local"], "")
            self.assertEqual(rewritten["out_abs_local"], "")

        # 3. _handle_card_query 在未找到与重名冲突分支均调用 stop_event()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            main_mod, saved_mods = _load_main_module(data_dir, "game_card_main_p7_stop")
            try:
                plugin = main_mod.GameCardPlugin(
                    _FakeContext(),
                    config={"enable_auto_sync": False, "enable_on_demand_sync": False},
                )
                gp_ww = plugin.paths.for_game("wuthering_waves")
                gp_zzz = plugin.paths.for_game("zzz")
                gp_ww.ensure_dirs()
                gp_zzz.ensure_dirs()
                (gp_ww.cards_dir / "重名测试.png").write_bytes(b"A")
                (gp_zzz.cards_dir / "重名测试.png").write_bytes(b"B")

                ev_conflict = _StopTrackingEvent(umo="group:1", message_str="/card 重名测试")
                res_conflict = _collect_async_gen(plugin.on_card_direct_query(ev_conflict))
                self.assertIn("多个游戏中均有匹配", res_conflict[0][1])
                self.assertGreaterEqual(ev_conflict.stop_calls, 1)

                ev_missing = _StopTrackingEvent(umo="group:1", message_str="/card 不存在的角色")
                res_missing = _collect_async_gen(plugin.on_card_direct_query(ev_missing))
                self.assertIn("未找到角色", res_missing[0][1])
                self.assertGreaterEqual(ev_missing.stop_calls, 1)
            finally:
                sys.modules.pop("game_card_main_p7_stop", None)
                _restore_modules(saved_mods)


if __name__ == "__main__":
    unittest.main()
