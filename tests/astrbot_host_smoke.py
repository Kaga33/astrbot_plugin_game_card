"""可选宿主联调。安装 AstrBot 和插件依赖后运行 python tests/astrbot_host_smoke.py。

独立进程使用临时宿主目录、合成角色与随包 PNG。没有平台账号，不接入消息网络。
"""

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

NAME = "astrbot_plugin_game_card"
GAME = "wuthering_waves"
SAMPLE = "联调角色"


def _stage_plugin(source: Path, plugin: Path):
    """只复制联调需要的随包文件。不得遍历本机角色、订阅或图片缓存。"""
    def checked(path):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"联调目录不接受链接或重解析点 {path.name}")
        return info.st_mode

    def copy(path):
        if not stat.S_ISREG(checked(path)):
            raise ValueError(f"联调需要普通文件 {path.name}")
        dest = plugin / path.relative_to(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)

    def stage_dir(folder, extensions):
        if not stat.S_ISDIR(checked(folder)):
            raise ValueError(f"找不到联调目录 {folder.name}")
        for item in folder.iterdir():
            if item.name.startswith(".") or item.name == "__pycache__":
                continue
            if stat.S_ISDIR(checked(item)):
                stage_dir(item, extensions)
            elif item.suffix.lower() in extensions:
                copy(item)

    for parent in ("assets", "data"):
        checked(source / parent)
    for file in ("main.py", "metadata.yaml", "requirements.txt", "logo.png", "_conf_schema.json",
                 "assets/logo.png", "data/aliases.json"):
        copy(source / file)
    stage_dir(source / "core", {".py", ".json"})
    stage_dir(source / "templates", {".html"})
    stage_dir(source / "data/guides", {".json"})
    for folder in ("game_icons", "weapon_types"):
        stage_dir(source / "assets" / folder, {".png"})


def _isolate():
    # 等宿主完全退出后再删除 SQLite 和日志，避免 Windows 文件占用。
    source = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="card-host-") as tmp:
        root = Path(tmp).resolve()
        plugin = root / "data/plugins" / NAME
        plugin.mkdir(parents=True)
        (root / "data/config").mkdir()
        (root / "data/temp").mkdir()
        _stage_plugin(source, plugin)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("ASTRBOT_", "GAME_CARD_", "WW_CARD_"))}
        env.update(ASTRBOT_ROOT=str(root), ASTRBOT_RELOAD="0",
                   GAME_CARD_DATA_DIR=str(root / "data/plugin_data" / NAME))
        subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c",
             "import runpy, sys; runpy.run_path(sys.argv[1])['_start']()", str(Path(__file__).resolve())],
            cwd=root, env=env, check=True, timeout=60,
        )


def _start():
    def offline(event, args):
        if event == "socket.connect" and args[1][0] in ("127.0.0.1", "::1"):
            return  # Windows asyncio 创建本机 socketpair。
        if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
            raise RuntimeError(f"宿主测试禁止 {event}")

    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    asyncio.run(asyncio.wait_for(_test(), timeout=30))


def _seed(plugin, core):
    gp = plugin.paths.for_game(GAME)
    gp.ensure_dirs()
    card = {
        "meta": {"game_id": GAME, "catalog_update_at": "v1", "ww_source_revision": 2,
                 "template_hash": core.get_template_hash(plugin._get_adapter(GAME).get_template_path())},
        "character": {"name": SAMPLE, "resonance_chains": [
            {"node_num": i, "title": f"节点{i}", "summary": "说明"} for i in range(1, 7)
        ]},
        "weapons": {"items": [{"name": "武器"}]}, "echoes": {"sets": [{"name": "套装"}]},
        "teams": {"general_note": "配队说明"}, "skills": {"priority": [{"name": "技能", "rank": 1}]},
        "materials": {"ascension_90": [{"name": "材料"}], "skill_upgrade": [{"name": "材料"}]},
    }
    (gp.chars_dir / f"{SAMPLE}.json").write_text(json.dumps(card), encoding="utf-8")
    png = Path("data/plugins") / NAME / "logo.png"
    shutil.copyfile(png, gp.cards_dir / f"{SAMPLE}.png")
    old, new = _catalog(core)
    plugin.push_state.seed_baseline(GAME, [old])
    plugin.push_state.diff_catalog(GAME, [old, new])
    plugin.push_state.record_sync_outcome(GAME, new, ready=True)
    return png.read_bytes()


def _catalog(core):
    return [core.CatalogEntry("1", "原有角色", "v1"), core.CatalogEntry("2", SAMPLE, "v1")]


async def _test():
    from astrbot.core import astrbot_config, db_helper, sp
    import astrbot.api  # 4.17 需要先初始化公共 API。
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.message.components import Image, Plain
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.platform_message_history_mgr import PlatformMessageHistoryManager
    from astrbot.core.provider.func_tool_manager import FunctionToolManager
    from astrbot.core.star.context import Context
    from astrbot.core.star.star_handler import star_handlers_registry
    from astrbot.core.star.star_manager import PluginManager
    from astrbot.core.umop_config_router import UmopConfigRouter

    attempts, received = [], []

    class LocalPlatform:
        def meta(self):
            return PlatformMetadata("local", "memory only", "sink")

        async def send_by_session(self, session, chain):
            sid = session.session_id
            attempts.append(sid)
            if sid == "b" and attempts.count("b") == 1:
                raise RuntimeError("模拟第二个群首次发送失败")
            text, image = chain.chain
            assert isinstance(text, Plain) and SAMPLE in text.text and isinstance(image, Image)
            assert Path(await image.convert_to_file_path()).read_bytes() == expected
            received.append(sid)

    platform = LocalPlatform()
    await db_helper.initialize()
    if hasattr(sp, "initialize"):
        await sp.initialize()
    router = UmopConfigRouter(sp)
    await router.initialize()
    config = AstrBotConfigManager(astrbot_config, router, sp)
    if hasattr(config, "initialize"):
        await config.initialize()
    ctx = Context(asyncio.Queue(), astrbot_config, db_helper, SimpleNamespace(llm_tools=FunctionToolManager()),
                  SimpleNamespace(platform_insts=[platform]), None, PlatformMessageHistoryManager(db_helper),
                  None, config, None, None)
    pm = PluginManager(ctx, astrbot_config)

    async def command(sid, cmd, handler_name):
        msg = AstrBotMessage()
        msg.type = MessageType.GROUP_MESSAGE
        msg.self_id, msg.message_id = "bot", "42"
        msg.sender = MessageMember("operator", "管理员")
        msg.message_str, msg.message = cmd, [Plain(cmd)]
        msg.session_id = msg.group_id = sid
        msg.raw_message = {"sender": {"role": "admin"}}
        event = AstrMessageEvent(cmd.removeprefix("/"), msg, platform.meta(), sid)
        event.is_at_or_wake_command = True
        handlers = star_handlers_registry.get_handlers_by_module_name(meta.module_path)
        handler, = [h for h in handlers if h.handler_name == handler_name]
        assert handler.event_filters and all(f.filter(event, astrbot_config) for f in handler.event_filters)
        result = [r async for r in handler.handler(event, **(event.get_extra("parsed_params") or {}))]
        return result[0].chain[0].text

    async def patrol():
        # 重载后从插件包重新取类，避免跨版本混用目录和调度器。
        core = import_module(f"data.plugins.{NAME}.core")
        adapter = plugin._get_adapter(GAME)
        scheduler = core.UpdateScheduler(runtime_paths=plugin.paths, push_state=plugin.push_state, adapters=[adapter])
        with patch.object(adapter, "probe_catalog", return_value=_catalog(core)):
            result = await plugin.run_patrol_once(scheduler=scheduler)
            assert not result["report"].game_reports[0].error, result
            return result["pushed"]

    try:
        ok, error = await pm.load(specified_dir_name=NAME)
        assert ok, error
        meta = ctx.get_registered_star(NAME)
        assert meta and meta.star_cls, pm.failed_plugin_info
        plugin = meta.star_cls
        assert plugin.paths.data_dir == Path.cwd() / "data/plugin_data" / NAME
        for group in ("a", "b"):
            await command(group, "/card sub 鸣潮", "card_sub")
        expected = _seed(plugin, import_module(f"data.plugins.{NAME}.core"))
        assert await patrol() == 1
        assert "已发送 1" in await command("a", "/card subs", "card_subs")
        assert "待发送 1" in await command("b", "/card subs", "card_subs")
        task = plugin._patrol_task
        ok, error = await pm.reload(NAME)
        assert ok, error
        meta = ctx.get_registered_star(NAME)
        assert plugin is not meta.star_cls and task.done()
        plugin = meta.star_cls
        assert plugin._patrol_task is not None
        await command("c", "/card sub 鸣潮", "card_sub")
        assert await patrol() == 1
        assert await patrol() == 0
        assert attempts == ["a", "b", "b"] and received == ["a", "b"]
        assert "已发送 1" in await command("b", "/card subs", "card_subs")
        assert "已发送 0" in await command("c", "/card subs", "card_subs")
        await pm._terminate_plugin(meta)
        assert plugin._patrol_task is None
        print("HOST TEST OK", attempts, received)
    finally:
        await db_helper.engine.dispose()


if __name__ == "__main__":
    _isolate()
