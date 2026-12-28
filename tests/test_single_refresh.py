"""主动补一名角色的材料。模拟目录、子进程与落盘，不访问外部服务。"""
from __future__ import annotations

import asyncio
import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import AsyncMock, MagicMock, patch

from cli import main
from core import AliasResolver, CatalogEntry, get_adapter
from core.aliases import select_sync_targets
from core.atlas import catalog_rows
from tests.test_materials import WW, profile, store_card
from tests.test_personal_lineups import PersonalCommandCase
from tests.test_phase7_reliability import _StopTrackingEvent


class ExactFilter(unittest.TestCase):
    def test_never_redirect_an_exact_target(self):
        resolver = AliasResolver(None)
        first = {"name": "测试角色"}
        second = {"name": "测试角色二"}
        rows = [first, second]
        self.assertEqual(select_sync_targets(rows, resolver, ["测试角色"], exact_char=True), [first])
        for catalog, args in [([second], ["测试角色"]), (rows, ["测"]), (rows, []),
                              (rows, ["测试角色", "测试角色二"]), ([first, first], ["测试角色"])]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                select_sync_targets(catalog, resolver, args, exact_char=True)
        self.assertEqual(select_sync_targets([first], resolver, ["测试"]), [first])
        self.assertEqual(select_sync_targets(rows, resolver, None), rows)


class SingleRefresh(PersonalCommandCase):
    async def command(self, text, *, alias=False, admin=True):
        event = _StopTrackingEvent(umo="g", sender_id="p", is_admin=admin,
                                   message_str=("/一图流 " if alias else "/card ") + "sync " + text)
        handler = self.plugin.cmd_yituliu_alias if alias else self.plugin.card_sync
        responses = [r async for r in handler(event)]
        self.assertEqual(len(responses), 1)
        if self.plugin._sync_task:
            await self.plugin._sync_task
        return responses[0][1]

    async def test_permission_alias_and_invalid_form(self):
        with patch.object(self.plugin, "_run_multi_sync_background") as all_sync, \
                patch.object(self.plugin, "_run_single_sync_background") as one:
            self.assertIn("权限不足", await self.command("鸣潮 单人 长离", alias=True, admin=False))
            for invalid in ("鸣潮 单人", "单人", "all 单人 长离", "ww 单人 甲 乙", "鸣潮 单人 ../长离",
                            "鸣潮 单人 长离 force", "鸣潮 单人 --force --sync"):
                self.assertIn("请提供", await self.command(invalid))
            self.plugin.enabled_games = ["zzz"]
            self.assertIn("未启用", await self.command("鸣潮 单人 长离"))
            one.assert_not_awaited()
            self.assertIn("正在核对", await self.command("绝区零 单人 星见雅", alias=True))
            one.assert_awaited_once_with("g", "zzz", "星见雅")
            all_sync.assert_not_awaited()

    async def test_verifies_before_running_and_never_claims_success_for_stale_output(self):
        gp = self.plugin.paths.for_game(WW)
        card = profile()
        store_card(self.plugin.paths, card)
        png = gp.cards_dir / "长离.png"
        png.write_bytes(b"old")
        with patch.object(self.plugin, "_lookup_catalog_entry_match") as lookup, \
                patch.object(self.plugin, "_sync_single_char_subprocess", return_value=(True, "")) as sync:
            for invalid in [(None, []), ("长离二", []), ("长离", ["长离", "另一位"])]:
                lookup.return_value = invalid
                self.assertIn("未启动", await self.plugin._single_sync_report(WW, "长离"))
            lookup.return_value = ("长离", [])
            self.plugin._atlas_catalog[WW] = catalog_rows([CatalogEntry("1", "长离", is_preview=True)])
            self.assertIn("预告", await self.plugin._single_sync_report(WW, "长离"))
            self.plugin._atlas_catalog.clear()
            sync.assert_not_awaited()
            self.assertIn("未核实", await self.plugin._single_sync_report(WW, "长离"))
            sync.assert_awaited_once_with(WW, "长离", exact_refresh=True)

            async def redraw_only(*args, **kwargs):
                png.write_bytes(b"redrawn")
                store_card(self.plugin.paths, card)
                return True, ""
            sync.side_effect = redraw_only
            self.assertIn("未核实", await self.plugin._single_sync_report(WW, "长离"))

            async def update(*args, **kwargs):
                png.write_bytes(b"newly-synced")
                card["meta"]["fetched_at"] = "fresh"
                store_card(self.plugin.paths, card)
                return True, ""
            sync.side_effect = update
            self.assertIn("正在核对", await self.command("ww 单人 长离"))
            session, chain = self.plugin.context.sent[-1]
            self.assertEqual(session, "g")
            self.assertIn("已更新档案和卡片", chain.texts[0])
            self.assertIn("突破", chain.texts[0])
            self.assertNotIn("技能", chain.texts[0])
            self.assertFalse(self.plugin._in_flight_chars)
            lookup.assert_awaited_with(WW, "长离", allow_prefix=False, allow_substring=False)

    async def test_failure_timeout_and_cancel_release_character(self):
        with patch.object(self.plugin, "_lookup_catalog_entry_match", return_value=("长离", [])) as lookup, \
                patch.object(self.plugin, "_sync_single_char_subprocess", return_value=(False, "private")) as sync:
            await self.command("ww 单人 长离")
            text = self.plugin.context.sent[-1][1].texts[0]
            self.assertIn("未完成", text)
            self.assertNotIn("private", text)
            self.assertFalse(self.plugin._in_flight_chars)
            lookup.side_effect = TimeoutError
            await self.command("ww 单人 长离")
            self.assertIn("超时", self.plugin.context.sent[-1][1].texts[0])
            self.assertEqual(sync.await_count, 1)
            lookup.side_effect = None
            sync.side_effect = asyncio.CancelledError
            with self.assertRaises(asyncio.CancelledError):
                await self.plugin._single_sync_report(WW, "长离")
            self.assertFalse(self.plugin._in_flight_chars)

    async def test_subprocess_receives_exactly_one_target(self):
        proc = MagicMock(returncode=0)
        proc.communicate = AsyncMock(return_value=(b"", b""))
        with patch.object(self.module, "_select_sync_python", return_value="python"), \
                patch.object(self.module.asyncio, "create_subprocess_exec", return_value=proc) as launch:
            ok, _ = await self.plugin._sync_single_char_subprocess(WW, "长离", exact_refresh=True)
            self.assertTrue(ok)
            self.assertEqual(launch.call_args.args, (
                "python", "cli.py", "--game", WW, "--sync", "--force", "--exact-char=长离",
            ))
            self.assertFalse(self.plugin._active_async_procs)
            self.assertFalse(self.plugin._sync_lock.locked())

    def test_cli_rejects_missing_target_and_conflicting_modes(self):
        args = ["--data-dir", str(self.plugin.paths.data_dir), "--game", "ww"]
        with patch.object(get_adapter(WW), "sync_all", return_value={"total": 1, "updated": 1}) as sync, \
                redirect_stderr(io.StringIO()):
            for extra in (["--exact-char=长离"], ["--exact-char=", "--sync"],
                          ["--sync", "--exact-char=长离", "--char", "乙"],
                          ["--sync", "--exact-char=长离", "--render-only"]):
                self.assertEqual(main(args + extra), 1)
            with self.assertRaises(SystemExit):
                main(args + ["--sync", "--char"])
            sync.assert_not_called()
            self.assertEqual(main(args + ["--sync", "--force", "--exact-char=长离"]), 0)
            self.assertTrue(sync.call_args.kwargs["exact_char"])
            self.assertEqual(sync.call_args.kwargs["chars"], ["长离"])
            sync.return_value = {"total": 0}
            self.assertEqual(main(args + ["--sync", "--force", "--exact-char=长离"]), 1)
