"""Phase 4 零 Token 自动巡检、订阅管理、权限校验与就绪推送离线单元测试（不依赖真实 AstrBot、不撞网）。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from core import (
    CatalogEntry,
    PushStateStore,
    ReadinessResult,
    RuntimePaths,
    SubscriptionStore,
    UpdateScheduler,
    can_manage_subscription,
    discover_adapters,
    parse_subscription_targets,
)
from core.aliases import safe_filename
from core.paths import ROOT_DIR


class _FakeAdapter:
    """用于离线测试两阶段巡检与状态机的轻量游戏适配器。"""

    def __init__(
        self,
        game_id: str,
        display_name: str,
        *,
        catalog: list[CatalogEntry] | None = None,
        ready_map: dict[str, tuple[bool, list[str]]] | None = None,
        probe_error: Exception | None = None,
    ) -> None:
        self.game_id = game_id
        self.display_name = display_name
        self.aliases = (display_name, game_id)
        self.catalog = list(catalog or [])
        self.ready_map = dict(ready_map or {})
        self.probe_error = probe_error
        self.probe_calls = 0

    def probe_catalog(self, *, proxy: str | None = None, timeout: float = 15.0) -> list[CatalogEntry]:
        self.probe_calls += 1
        if self.probe_error is not None:
            raise self.probe_error
        return list(self.catalog)

    def probe_catalog_for_runtime(self, *, runtime_paths: RuntimePaths, proxy=None):
        return self.probe_catalog(proxy=proxy)

    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        name = (char_json.get("character") or {}).get("name", "")
        ok, missing = self.ready_map.get(name, (True, []))
        return ReadinessResult(ready=ok, missing_fields=list(missing))


def _install_astrbot_stubs(data_dir: Path) -> dict[str, Any]:
    """注入轻量级 astrbot 模块桩，用于离线单测 main.py 权限与自动推送逻辑。"""
    saved: dict[str, Any] = {}
    mod_names = (
        "astrbot",
        "astrbot.api",
        "astrbot.api.event",
        "astrbot.api.star",
        "astrbot.api.message_components",
    )
    for name in mod_names:
        saved[name] = sys.modules.get(name)

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")
    comp_mod = types.ModuleType("astrbot.api.message_components")

    class _Logger:
        def info(self, *args, **kwargs): ...
        def warning(self, *args, **kwargs): ...
        def error(self, *args, **kwargs): ...
        def exception(self, *args, **kwargs): ...

    class _MessageChain:
        def __init__(self) -> None:
            self.texts: list[str] = []
            self.images: list[str] = []
            self.chain: list[Any] = []

        def message(self, txt: str) -> "_MessageChain":
            self.texts.append(txt)
            return self

        def file_image(self, path: str) -> "_MessageChain":
            self.images.append(path)
            return self

    class _PermissionType:
        ADMIN = "ADMIN"

    class _CommandGroupProxy:
        def __init__(self, fn) -> None:
            self.fn = fn

        def __call__(self, *args, **kwargs):
            return self.fn(*args, **kwargs)

        def command(self, *_args, **_kwargs):
            def _dec(fn):
                return fn
            return _dec

    class _Filter:
        PermissionType = _PermissionType

        @staticmethod
        def regex(*_args, **_kwargs):
            return lambda fn: fn

        @staticmethod
        def command(*_args, **_kwargs):
            return lambda fn: fn

        @staticmethod
        def permission_type(*_args, **_kwargs):
            return lambda fn: fn

        @staticmethod
        def command_group(*_args, **_kwargs):
            def _dec(fn):
                return _CommandGroupProxy(fn)
            return _dec

    class _Star:
        def __init__(self, context) -> None:
            self.context = context

    class _StarTools:
        @staticmethod
        def get_data_dir(_name: str = "") -> Path:
            return data_dir

    class _AstrMessageEvent:
        pass

    class _Context:
        pass

    class _ImageComp:
        @staticmethod
        def fromFileSystem(path: str):
            return ("image", path)

    api_mod.logger = _Logger()
    event_mod.AstrMessageEvent = _AstrMessageEvent
    event_mod.MessageChain = _MessageChain
    event_mod.filter = _Filter()
    star_mod.Context = _Context
    star_mod.Star = _Star
    star_mod.StarTools = _StarTools
    comp_mod.Image = _ImageComp

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.api.message_components"] = comp_mod
    return saved


def _restore_modules(saved: dict[str, Any]) -> None:
    for name, orig in saved.items():
        if orig is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = orig


def _step_coro(coro):
    """在无 socketpair 依赖的受限沙盒中同步步进协程/异步生成器辅助函数。"""
    try:
        while True:
            coro.send(None)
    except StopIteration as stop:
        return stop.value


def _collect_async_gen(agen):
    """用真实事件循环执行指令，覆盖目录探测任务的共享和取消。"""
    async def collect():
        return [item async for item in agen]

    return asyncio.run(collect())


class _ImmediateLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


async def _inline_to_thread(fn, *args, **kwargs):
    return fn(*args, **kwargs)


async def _noop_sleep(_seconds):
    return None


class _FakeContext:
    def __init__(self, *, fail_umos: set[str] | None = None) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.fail_umos = set(fail_umos or set())

    async def send_message(self, umo: str, chain: Any) -> None:
        if umo in self.fail_umos:
            raise RuntimeError(f"模拟会话 {umo} 发送失败")
        self.sent.append((umo, chain))


class _FakeEvent:
    def __init__(
        self,
        *,
        umo: str,
        message_str: str = "",
        is_private: bool = False,
        is_admin: bool = False,
        sender_role: str = "member",
        sender_id: str = "10001",
    ) -> None:
        self.unified_msg_origin = umo
        self.message_str = message_str
        self._is_private = is_private
        self._is_admin = is_admin
        self._sender_id = sender_id
        self.message_obj = types.SimpleNamespace(
            sender=types.SimpleNamespace(role=sender_role),
            raw_message={"sender": {"role": sender_role}},
        )

    def get_message_str(self) -> str:
        return self.message_str

    def is_private_chat(self) -> bool:
        return self._is_private

    def is_admin(self) -> bool:
        return self._is_admin

    def get_sender_id(self) -> str:
        return self._sender_id

    def plain_result(self, text: str) -> tuple[str, str]:
        return ("plain", text)

    def image_result(self, path: str) -> tuple[str, str]:
        return ("image", path)

    def stop_event(self) -> None:
        pass


class TestPhase4Scheduler(unittest.TestCase):
    def test_conf_schema_and_target_parsing(self) -> None:
        schema_path = ROOT_DIR / "_conf_schema.json"
        self.assertTrue(schema_path.is_file())
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for key in (
            "enabled_games",
            "enable_auto_sync",
            "sync_interval_minutes",
            "enable_push",
            "default_games",
            "push_readiness_required",
            "http_proxy",
            "sync_python_path",
        ):
            self.assertIn(key, schema)

        adapters = discover_adapters(refresh=True)
        # 空参数回退 default_games
        res_empty = parse_subscription_targets(
            "",
            adapters=adapters,
            enabled_games=["wuthering_waves", "zzz", "endfield"],
            default_games=["zzz"],
        )
        self.assertEqual(res_empty.game_ids, ["zzz"])

        # all / 全部
        res_all = parse_subscription_targets("all", adapters=adapters)
        self.assertEqual(res_all.game_ids, ["wuthering_waves", "zzz", "endfield", "nte"])
        self.assertTrue(res_all.is_all)

        # 逗号/顿号/空格混合 & 别名归一化
        res_mix = parse_subscription_targets("mc, 绝区零、zmd, yh", adapters=adapters)
        self.assertEqual(res_mix.game_ids, ["wuthering_waves", "zzz", "endfield", "nte"])

        # 无空格连写切分
        res_concat = parse_subscription_targets("鸣潮绝区零终末地异环", adapters=adapters)
        self.assertEqual(res_concat.game_ids, ["wuthering_waves", "zzz", "endfield", "nte"])
        self.assertEqual(res_concat.unknown_tokens, [])

        # 未启用游戏与未知 token 隔离
        res_disabled = parse_subscription_targets(
            "鸣潮 zzz 未知游戏",
            adapters=adapters,
            enabled_games=["wuthering_waves"],
        )
        self.assertEqual(res_disabled.game_ids, ["wuthering_waves"])
        self.assertEqual(res_disabled.disabled_games, ["zzz"])
        self.assertEqual(res_disabled.unknown_tokens, ["未知游戏"])

    def test_subscription_store_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sub_path = Path(tmp) / "subscriptions.json"
            store = SubscriptionStore(sub_path)

            added, current = store.subscribe("group:1", ["wuthering_waves", "zzz"], updated_by="u1")
            self.assertEqual(added, ["wuthering_waves", "zzz"])
            self.assertEqual(current, ["wuthering_waves", "zzz"])

            # 重复订阅幂等
            added2, current2 = store.subscribe("group:1", ["zzz", "endfield"], updated_by="u1")
            self.assertEqual(added2, ["endfield"])
            self.assertEqual(current2, ["wuthering_waves", "zzz", "endfield"])

            # 重新加载验证持久化
            reloaded = SubscriptionStore(sub_path)
            self.assertEqual(reloaded.list_subscribers("zzz"), ["group:1"])

            # 退订单个与清空全部
            removed, remaining = reloaded.unsubscribe("group:1", ["zzz"])
            self.assertEqual(removed, ["zzz"])
            self.assertEqual(remaining, ["wuthering_waves", "endfield"])
            self.assertEqual(reloaded.list_subscribers("zzz"), [])

            cleared, left = reloaded.unsubscribe("group:1", None)
            self.assertEqual(cleared, ["wuthering_waves", "endfield"])
            self.assertEqual(left, [])
            self.assertEqual(reloaded.get_session_games("group:1"), [])

    def test_scheduler_baseline_watching_ready_pushed_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            state = PushStateStore(paths.push_state_path)

            synced_calls: list[tuple[str, list[str]]] = []

            def fake_sync(adapter, char_names, *, data_dir, proxy=None, force=True):
                synced_calls.append((adapter.game_id, list(char_names)))
                gp = RuntimePaths.from_data_dir(data_dir).for_game(adapter.game_id)
                gp.ensure_dirs()
                for cname in char_names:
                    sname = safe_filename(cname)
                    char_payload = {
                        "meta": {"fetched_at": str(ef.ready_map.get(cname)),
                                 "catalog_update_at": next(e.update_at for e in ef.catalog if e.name == cname)},
                        "character": {
                            "name": cname,
                            "rarity": 6,
                            "element": "灼热",
                            "op_class": "突击",
                        }
                    }
                    (gp.chars_dir / f"{sname}.json").write_text(
                        json.dumps(char_payload, ensure_ascii=False), encoding="utf-8"
                    )
                    (gp.cards_dir / f"{sname}.png").write_bytes(b"PNG-DATA")
                return {"updated": len(char_names)}

            t0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
            ef = _FakeAdapter(
                "endfield",
                "明日方舟：终末地",
                catalog=[CatalogEntry(entry_id="1", name="佩丽卡", update_at="v1")],
                ready_map={"佩丽卡": (True, []), "莱万汀": (False, ["weapons", "teams"])},
            )
            broken = _FakeAdapter(
                "zzz",
                "绝区零",
                probe_error=RuntimeError("模拟网络超时"),
            )

            sched = UpdateScheduler(
                runtime_paths=paths,
                push_state=state,
                adapters=[broken, ef],
                sync_executor=fake_sync,
            )

            # 1. 首次巡检：执行基线静默（0 次阶段二同步，0 条推送），同时 broken 游戏异常不影响 endfield
            rep1 = sched.run_cycle(now=t0)
            self.assertEqual(len(rep1.game_reports), 2)
            self.assertIn("模拟网络超时", rep1.game_reports[0].error)
            self.assertEqual(rep1.game_reports[1].baseline_seeded_count, 1)
            self.assertEqual(synced_calls, [])
            self.assertEqual(rep1.ready_items, [])
            self.assertTrue(state.is_baseline_seeded("endfield"))

            # 2. 二次巡检无变化：零阶段二同步
            rep2 = sched.run_cycle(now=t0 + timedelta(hours=4))
            self.assertEqual(synced_calls, [])
            self.assertEqual(rep2.ready_items, [])

            # 3. 发现新角色“莱万汀”，但攻略未就绪 -> 仅抓取莱万汀，进入 watching，不推送
            ef.catalog.append(CatalogEntry(entry_id="2", name="莱万汀", update_at="v1"))
            rep3 = sched.run_cycle(now=t0 + timedelta(hours=8))
            self.assertEqual(synced_calls, [("endfield", ["莱万汀"])])
            self.assertEqual(rep3.ready_items, [])
            self.assertEqual(rep3.game_reports[1].still_watching, ["莱万汀"])

            # 4. 下一轮巡检，莱万汀攻略补全就绪 -> 转为 ready 并返回 ReadyPushItem
            synced_calls.clear()
            ef.ready_map["莱万汀"] = (True, [])
            rep4 = sched.run_cycle(now=t0 + timedelta(hours=12))
            self.assertEqual(synced_calls, [("endfield", ["莱万汀"])])
            self.assertEqual(len(rep4.ready_items), 1)
            self.assertEqual(rep4.ready_items[0].char_name, "莱万汀")
            self.assertIn("新角色一图流就绪", rep4.ready_items[0].summary_text)

            # 5. 标记已推送后，再次巡检不再重复推送
            synced_calls.clear()
            state.mark_pushed("endfield", "2", now=t0 + timedelta(hours=12))
            rep5 = sched.run_cycle(now=t0 + timedelta(hours=16))
            self.assertEqual(synced_calls, [])
            self.assertEqual(rep5.ready_items, [])

            # 6. 已推送/基线老角色 update_at 变更 -> 静默刷新，不触发推送
            ef.catalog[0] = CatalogEntry(entry_id="1", name="佩丽卡", update_at="v2")
            rep6 = sched.run_cycle(now=t0 + timedelta(hours=20))
            self.assertEqual(synced_calls, [("endfield", ["佩丽卡"])])
            self.assertEqual(rep6.ready_items, [])

            # 7. 超过 14 天转入低频复查，超过 90 天才停止。
            synced_calls.clear()
            ef.catalog.append(CatalogEntry(entry_id="3", name="新观察角色", update_at="v1"))
            ef.ready_map["新观察角色"] = (False, ["teams"])
            sched.run_cycle(now=t0 + timedelta(days=1))
            synced_calls.clear()
            self.assertFalse(sched.run_cycle(now=t0 + timedelta(days=16)).ready_items)
            self.assertEqual(synced_calls, [("endfield", ["新观察角色"])])
            synced_calls.clear()
            self.assertFalse(sched.run_cycle(now=t0 + timedelta(days=16, hours=4)).ready_items)
            rep_expired = sched.run_cycle(now=t0 + timedelta(days=92), watch_ttl_days=14)
            self.assertEqual(synced_calls, [])
            self.assertEqual(state.get_game_summary("endfield")["counts"]["expired"], 1)
            self.assertEqual(rep_expired.ready_items, [])

            # 8. push_readiness_required=False 时未就绪角色也可直接就绪
            ef.catalog.append(CatalogEntry(entry_id="4", name="宽松模式角色", update_at="v1"))
            ef.ready_map["宽松模式角色"] = (False, ["gear"])
            rep_loose = sched.run_cycle(
                now=t0 + timedelta(days=93),
                push_readiness_required=False,
            )
            self.assertEqual([x.char_name for x in rep_loose.ready_items], ["宽松模式角色"])

    def test_permission_matrix_and_main_plugin_integration(self) -> None:
        # 纯函数权限矩阵校验
        self.assertTrue(can_manage_subscription(is_private=True, is_bot_admin=False, sender_role="member"))
        self.assertTrue(can_manage_subscription(is_private=False, is_bot_admin=True, sender_role="member"))
        self.assertTrue(can_manage_subscription(is_private=False, is_bot_admin=False, sender_role="admin"))
        self.assertTrue(can_manage_subscription(is_private=False, is_bot_admin=False, sender_role="owner"))
        self.assertFalse(can_manage_subscription(is_private=False, is_bot_admin=False, sender_role="member"))

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            saved_mods = _install_astrbot_stubs(data_dir)
            try:
                spec = importlib.util.spec_from_file_location(
                    "game_card_main_test",
                    ROOT_DIR / "main.py",
                )
                assert spec and spec.loader
                main_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(main_mod)

                ctx = _FakeContext(fail_umos={"group:broken"})
                plugin = main_mod.GameCardPlugin(
                    ctx,
                    config={
                        "enabled_games": ["wuthering_waves", "zzz", "endfield"],
                        "enable_auto_sync": False,
                        "sync_interval_minutes": 10,  # 应被强制钳位到 >= 30
                        "enable_push": True,
                        "default_games": ["zzz", "endfield"],
                    },
                )
                self.assertEqual(plugin.sync_interval_minutes, 30)

                plugin._sync_lock = _ImmediateLock()

                # 群聊普通成员执行 sub / unsub 均被拦截
                ev_member = _FakeEvent(
                    umo="group:100",
                    message_str="/card sub zzz",
                    is_private=False,
                    is_admin=False,
                    sender_role="member",
                )
                res_member = _collect_async_gen(plugin.card_sub(ev_member))
                self.assertIn("权限不足", res_member[0][1])
                self.assertEqual(plugin.sub_store.get_session_games("group:100"), [])

                ev_member_unsub = _FakeEvent(
                    umo="group:100",
                    message_str="/card unsub all",
                    is_private=False,
                    is_admin=False,
                    sender_role="member",
                )
                res_member_unsub = _collect_async_gen(plugin.card_unsub(ev_member_unsub))
                self.assertIn("权限不足", res_member_unsub[0][1])

                # 群管理员执行 sub 放行
                ev_group_admin = _FakeEvent(
                    umo="group:100",
                    message_str="/card sub 绝区零 终末地",
                    is_private=False,
                    is_admin=False,
                    sender_role="admin",
                )
                res_admin = _collect_async_gen(plugin.card_sub(ev_group_admin))
                self.assertIn("绝区零", res_admin[0][1])
                self.assertEqual(plugin.sub_store.get_session_games("group:100"), ["zzz", "endfield"])

                # 私聊普通用户放行
                ev_private = _FakeEvent(
                    umo="private:200",
                    message_str="/card sub 鸣潮",
                    is_private=True,
                    is_admin=False,
                    sender_role="member",
                )
                _collect_async_gen(plugin.card_sub(ev_private))
                self.assertEqual(plugin.sub_store.get_session_games("private:200"), ["wuthering_waves"])

                # 故障群订阅后推送时，单个群失败不影响其他已订阅群，且未订阅群不收消息
                plugin.sub_store.subscribe("group:broken", ["endfield"])

                gp_ef = plugin.paths.for_game("endfield")
                gp_ef.ensure_dirs()
                (gp_ef.chars_dir / "莱万汀.json").write_text(
                    json.dumps({"character": {"name": "莱万汀", "rarity": 6, "element": "灼热", "op_class": "突击"}}),
                    encoding="utf-8",
                )
                (gp_ef.cards_dir / "莱万汀.png").write_bytes(b"PNG-DATA")

                fake_ef = _FakeAdapter(
                    "endfield",
                    "明日方舟：终末地",
                    catalog=[CatalogEntry(entry_id="10", name="佩丽卡", update_at="v1")],
                )
                plugin.push_state.seed_baseline("endfield", fake_ef.catalog)
                fake_ef.catalog.append(CatalogEntry(entry_id="11", name="莱万汀", update_at="v1"))

                def sync_fixture(*args, **kwargs):
                    (gp_ef.chars_dir / "莱万汀.json").write_text(json.dumps({
                        "character": {"name": "莱万汀", "rarity": 6, "element": "灼热", "op_class": "突击"},
                        "meta": {"catalog_update_at": "v1", "fetched_at": "2026-12-01 10:00:00"},
                    }), encoding="utf-8")
                    (gp_ef.cards_dir / "莱万汀.png").write_bytes(b"PNG-UPDATED")
                    return {"updated": 1}

                sched = UpdateScheduler(
                    runtime_paths=plugin.paths,
                    push_state=plugin.push_state,
                    adapters=[fake_ef],
                    sync_executor=sync_fixture,
                )
                with (
                    mock.patch.object(main_mod.asyncio, "to_thread", _inline_to_thread),
                    mock.patch.object(main_mod.asyncio, "sleep", _noop_sleep),
                ):
                    patrol_res = _step_coro(plugin.run_patrol_once(scheduler=sched))
                    self.assertEqual(patrol_res["ready"], 1)
                    self.assertEqual(patrol_res["pushed"], 1)
                    self.assertEqual([umo for umo, _ in ctx.sent], ["group:100"])
                    self.assertIn("莱万汀", ctx.sent[0][1].texts[0])
                    self.assertEqual(len(ctx.sent[0][1].images), 1)

                    # 仅重试失败会话，不重复发送到已成功的群。
                    patrol_res2 = _step_coro(plugin.run_patrol_once(scheduler=sched))
                    self.assertEqual(patrol_res2["ready"], 1)
                    self.assertEqual(patrol_res2["pushed"], 0)
                    self.assertEqual(len(ctx.sent), 1)

                    _step_coro(plugin.terminate())
            finally:
                sys.modules.pop("game_card_main_test", None)
                _restore_modules(saved_mods)

    def test_empty_catalog_poisoned_baseline_entry_id_drift_and_flood_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            t0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)

            # 1. 空目录不置 baseline_seeded=True；后续非空目录静默初始化 0 推送
            state_empty = PushStateStore(paths.push_state_path)
            ef_empty = _FakeAdapter("endfield", "明日方舟：终末地", catalog=[])
            sched_empty = UpdateScheduler(
                runtime_paths=paths,
                push_state=state_empty,
                adapters=[ef_empty],
                sync_executor=lambda *a, **kw: {"updated": 0},
            )
            rep_empty = sched_empty.run_cycle(now=t0)
            self.assertIn("目录探测返回空列表", rep_empty.game_reports[0].error)
            self.assertFalse(state_empty.is_baseline_seeded("endfield"))
            self.assertEqual(rep_empty.ready_items, [])

            ef_empty.catalog = [
                CatalogEntry(entry_id="101", name="佩丽卡", update_at="v1"),
                CatalogEntry(entry_id="102", name="陈千语", update_at="v1"),
            ]
            rep_seeded = sched_empty.run_cycle(now=t0 + timedelta(hours=1))
            self.assertTrue(state_empty.is_baseline_seeded("endfield"))
            self.assertEqual(rep_seeded.game_reports[0].baseline_seeded_count, 2)
            self.assertEqual(rep_seeded.ready_items, [])

            # 2. 已被污染的空基线 (baseline_seeded=True, entries={}) 自动静默自愈，0 推送
            poisoned_path = Path(tmp) / "poisoned_push_state.json"
            poisoned_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "games": {
                            "endfield": {
                                "baseline_seeded": True,
                                "seeded_at": "2026-12-01T00:00:00+00:00",
                                "last_probe_at": "2026-12-01T00:00:00+00:00",
                                "entries": {},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            state_poisoned = PushStateStore(poisoned_path)
            diff_heal = state_poisoned.diff_catalog("endfield", ef_empty.catalog, now=t0)
            self.assertTrue(diff_heal.is_first_seed)
            self.assertEqual(diff_heal.baseline_seeded_count, 2)
            self.assertEqual(diff_heal.new_entries, [])

            # 3. entry_id 漂移（pageid <-> prydwen:<slug> <-> 中文名）按归一化名平滑迁移，0 推送
            diff_drift1 = state_poisoned.diff_catalog(
                "endfield",
                [
                    CatalogEntry(entry_id="prydwen:perlica", name="佩丽卡", update_at="v1"),
                    CatalogEntry(entry_id="陈千语", name="陈千语", update_at="v1"),
                ],
                now=t0 + timedelta(hours=2),
            )
            self.assertFalse(diff_drift1.is_first_seed)
            self.assertEqual(diff_drift1.new_entries, [])
            self.assertEqual(diff_drift1.watching_entries, [])
            diff_drift2 = state_poisoned.diff_catalog(
                "endfield",
                [
                    CatalogEntry(entry_id="201", name="佩丽卡", update_at="v1"),
                    CatalogEntry(entry_id="202", name="陈千语", update_at="v1"),
                ],
                now=t0 + timedelta(hours=3),
            )
            self.assertEqual(diff_drift2.new_entries, [])
            self.assertEqual(state_poisoned.get_game_summary("endfield")["counts"]["seeded"], 2)

            # 4. 单轮突发 >5 名“新角色”触发熔断，静默合入 seeded，0 同步 0 推送
            surge_catalog = list(ef_empty.catalog) + [
                CatalogEntry(entry_id=f"30{i}", name=f"批量角色{i}", update_at="v1")
                for i in range(6)
            ]
            synced_calls: list[list[str]] = []
            ef_surge = _FakeAdapter("endfield", "明日方舟：终末地", catalog=surge_catalog)
            sched_surge = UpdateScheduler(
                runtime_paths=paths,
                push_state=state_poisoned,
                adapters=[ef_surge],
                sync_executor=lambda _a, names, **_kw: synced_calls.append(list(names)) or {"updated": len(names)},
            )
            rep_surge = sched_surge.run_cycle(now=t0 + timedelta(hours=4))
            self.assertEqual(synced_calls, [])
            self.assertEqual(rep_surge.ready_items, [])
            self.assertEqual(rep_surge.game_reports[0].anomaly_reseeded_count, 6)
            self.assertEqual(state_poisoned.get_game_summary("endfield")["counts"]["seeded"], 8)

    def test_polluted_ready_and_partial_cohort_backlog_self_heals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.from_data_dir(tmp)
            paths.ensure_dirs()
            gp_ef = paths.for_game("endfield")
            gp_ef.ensure_dirs()
            t0 = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

            # 构造两组被污染状态：
            # A) >5 名直接处于 ready 的残留
            # B) 同批次(>5)中有 4 名已被推送(pushed)、仅剩 2 名 ready + 1 名 watching，且含同名重复记录
            cohort_ts = "2026-12-02T01:00:00+00:00"
            names_a = [f"残余A{i}" for i in range(6)]
            names_b = [f"同批B{i}" for i in range(7)]
            for cname in ["佩丽卡", *names_a, *names_b]:
                sname = safe_filename(cname)
                (gp_ef.chars_dir / f"{sname}.json").write_text(
                    json.dumps({"character": {"name": cname, "rarity": 6}}, ensure_ascii=False),
                    encoding="utf-8",
                )
                (gp_ef.cards_dir / f"{sname}.png").write_bytes(b"PNG-DATA")

            # 先测试场景 A：直接 >5 个 ready
            path_a = Path(tmp) / "state_a.json"
            entries_a = {
                "1": {"entry_id": "1", "name": "佩丽卡", "status": "seeded", "first_seen_at": "2026-12-01T00:00:00+00:00"},
            }
            for idx, nm in enumerate(names_a):
                entries_a[f"a{idx}"] = {
                    "entry_id": f"a{idx}",
                    "name": nm,
                    "status": "ready",
                    "first_seen_at": cohort_ts,
                }
            path_a.write_text(
                json.dumps({"version": 1, "games": {"endfield": {"baseline_seeded": True, "entries": entries_a}}}),
                encoding="utf-8",
            )
            state_a = PushStateStore(path_a)
            catalog_a = [CatalogEntry(entry_id="1", name="佩丽卡")] + [
                CatalogEntry(entry_id=f"a{idx}", name=nm) for idx, nm in enumerate(names_a)
            ]
            sched_a = UpdateScheduler(
                runtime_paths=paths,
                push_state=state_a,
                adapters=[_FakeAdapter("endfield", "明日方舟：终末地", catalog=catalog_a)],
                sync_executor=lambda *a, **kw: {"updated": 0},
            )
            rep_a = sched_a.run_cycle(now=t0)
            self.assertEqual(rep_a.ready_items, [])
            self.assertEqual(rep_a.game_reports[0].anomaly_reseeded_count, 6)
            self.assertEqual(state_a.get_game_summary("endfield")["counts"]["ready"], 0)

            # 再测试场景 B：部分已推 + 剩余 <=5 个 ready/watching + 同名 seeded/ready 重复键
            path_b = Path(tmp) / "state_b.json"
            entries_b: dict[str, Any] = {
                "1": {"entry_id": "1", "name": "佩丽卡", "status": "seeded", "first_seen_at": "2026-12-01T00:00:00+00:00"},
                "prydwen:perlica": {
                    "entry_id": "prydwen:perlica",
                    "name": "佩丽卡",
                    "status": "ready",
                    "first_seen_at": "2026-12-02T02:00:00+00:00",
                },
            }
            for idx, nm in enumerate(names_b):
                st = "pushed" if idx < 4 else ("ready" if idx < 6 else "watching")
                entries_b[f"b{idx}"] = {
                    "entry_id": f"b{idx}",
                    "name": nm,
                    "status": st,
                    "first_seen_at": cohort_ts,
                }
            path_b.write_text(
                json.dumps({"version": 1, "games": {"endfield": {"baseline_seeded": True, "entries": entries_b}}}),
                encoding="utf-8",
            )
            state_b = PushStateStore(path_b)
            catalog_b = [CatalogEntry(entry_id="1", name="佩丽卡")] + [
                CatalogEntry(entry_id=f"b{idx}", name=nm) for idx, nm in enumerate(names_b)
            ]
            sched_b = UpdateScheduler(
                runtime_paths=paths,
                push_state=state_b,
                adapters=[_FakeAdapter("endfield", "明日方舟：终末地", catalog=catalog_b)],
                sync_executor=lambda *a, **kw: {"updated": 0},
            )
            rep_b = sched_b.run_cycle(now=t0)
            self.assertEqual(rep_b.ready_items, [])
            self.assertGreaterEqual(rep_b.game_reports[0].anomaly_reseeded_count, 3)
            summary_b = state_b.get_game_summary("endfield")["counts"]
            self.assertEqual(summary_b["ready"], 0)
            self.assertEqual(summary_b["watching"], 0)
            self.assertEqual(summary_b["pushed"], 4)
            self.assertEqual(summary_b["seeded"], 4)


if __name__ == "__main__":
    unittest.main()
