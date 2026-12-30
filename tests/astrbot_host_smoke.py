"""可选宿主联调。安装 AstrBot 和插件依赖后运行 python tests/astrbot_host_smoke.py。

独立进程使用临时宿主目录、合成角色与随包 PNG。原始消息经事件总线和完整消息管道，
只在本地接收回复及主动推送。没有平台账号，不接入消息网络。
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
from unittest.mock import AsyncMock, patch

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
        "meta": {"game_id": GAME, "entry_id": "2", "catalog_update_at": "v1", "ww_source_revision": 2,
                 "template_hash": core.get_template_hash(plugin._get_adapter(GAME).get_template_path())},
        "character": {"name": SAMPLE, "resonance_chains": [
            {"node_num": i, "title": f"节点{i}", "summary": "说明"} for i in range(1, 7)
        ]},
        "weapons": {"items": [{"name": "武器"}]}, "echoes": {"sets": [{"name": "套装"}]},
        "teams": {"items": [{"tag": "联调队", "members": [
            {"name": SAMPLE}, {"name": "队员甲"}, {"name": "队员乙"},
        ]}]},
        "skills": {"priority": [{"name": "技能", "rank": 1}]},
        "materials": {
            "ascension_90": [{"name": "贝币", "count": 170000}, {"name": "测试材料", "count": 8}],
            "skill_upgrade": [{"name": "贝币", "count": 2030000}],
            "steps": {"ascension_90": {"突破": [
                {"贝币": 5000, "测试材料": 8}, {"贝币": 10000}, {"贝币": 15000},
                {"贝币": 20000}, {"贝币": 40000}, {"贝币": 80000},
            ]}},
        },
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
    import_module("astrbot.api")  # 4.17 需要先初始化公共 API。
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.event_bus import EventBus
    from astrbot.core.message.components import Image, Plain
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.scheduler import PipelineScheduler
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.platform_message_history_mgr import PlatformMessageHistoryManager
    from astrbot.core.provider.func_tool_manager import FunctionToolManager
    from astrbot.core.star.context import Context
    from astrbot.core.star.star_manager import PluginManager
    from astrbot.core.umop_config_router import UmopConfigRouter

    attempts, received = [], []

    async def assert_original_image(image):
        # 平台可能延后读取图片。模拟另一笔同步原子换图，已生成的回复和推送仍应是原卡。
        card = plugin.paths.for_game(GAME).cards_dir / f"{SAMPLE}.png"
        staged = card.with_name(f".{SAMPLE}.next.png")
        assert card.read_bytes() == expected
        staged.write_bytes(replacement)
        staged.replace(card)
        try:
            actual = Path(await image.convert_to_file_path()).read_bytes()
            assert actual == expected, "宿主延后读取时拿到了另一版卡片"
        finally:
            staged.write_bytes(expected)
            staged.replace(card)

    class LocalEvent(AstrMessageEvent):
        async def send(self, message):
            self.replies.append(tuple(message.chain))
            self._has_send_oper = True

    class ObservedPipeline(PipelineScheduler):
        async def execute(self, event):
            # 事件总线另起任务。等待整条管道完成后再数回复，避免第一条到达时漏掉重复消息。
            event.scheduled.set_result(asyncio.current_task())
            await super().execute(event)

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
            await assert_original_image(image)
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
    queue = asyncio.Queue()
    astrbot_config["provider_settings"]["enable"] = False
    astrbot_config["admins_id"] = ["bot-admin"]
    astrbot_config["platform_settings"]["rate_limit"]["count"] = 120
    providers = SimpleNamespace(llm_tools=FunctionToolManager(), get_using_provider=lambda **kw: None,
                                get_using_provider_async=AsyncMock(return_value=None))
    ctx = Context(queue, astrbot_config, db_helper, providers,
                  SimpleNamespace(platform_insts=[platform]), None, PlatformMessageHistoryManager(db_helper),
                  None, config, None, None)
    pm = PluginManager(ctx, astrbot_config)
    pipeline = PipelineContext(astrbot_config, pm, "default")
    if hasattr(pipeline, "agent_runtimes"):
        # 4.30 即便关闭 AI 也检查本地运行时是否注册。联调中没有任何模型服务。
        pipeline.agent_runtimes["astrbot"] = None
    pipeline_scheduler = ObservedPipeline(pipeline)
    bus = EventBus(queue, {"default": pipeline_scheduler}, config)
    dispatcher = None
    commands = 0
    single_replies = 0

    async def command(sid, cmd, expected_handler, *, sender="operator", message_id=None):
        nonlocal commands, single_replies
        commands += 1
        msg = AstrBotMessage()
        msg.type = MessageType.GROUP_MESSAGE
        msg.self_id, msg.message_id = "bot", message_id or str(commands)
        msg.sender = MessageMember(sender, "管理员")
        msg.message_str, msg.message = cmd, [Plain(cmd)]
        msg.session_id = msg.group_id = sid
        msg.raw_message = {"sender": {"role": "admin"}}
        event = LocalEvent(cmd, msg, platform.meta(), sid)
        event.replies = []
        event.scheduled = asyncio.get_running_loop().create_future()
        await queue.put(event)
        task = await asyncio.wait_for(event.scheduled, timeout=5)
        await asyncio.wait_for(task, timeout=5)
        activated = [h.handler_name for h in event.get_extra("activated_handlers", [])]
        if expected_handler is None:
            assert not activated and not event.replies, (cmd, activated, event.replies)
            return None
        # 4.17 的正则从开头匹配，4.30 会在指令中搜索到「鸣潮…一图流」。
        # 后者可先激活自然语言处理器，但只能由明确指令执行查询。
        allowed = [[expected_handler]]
        if cmd.endswith("一图流") and expected_handler in ("on_card_direct_query", "cmd_yituliu_alias"):
            allowed.append(["on_game_card_query", expected_handler])
        assert activated in allowed, (cmd, activated)
        assert len(event.replies) == 1 and len(event.replies[0]) == 1, (cmd, event.replies)
        single_replies += 1
        return event.replies[0][0]

    async def subscribe(sid, cmd="/card sub 鸣潮"):
        reply = await command(sid, cmd, "card_sub")
        assert isinstance(reply, Plain) and "本次新增订阅" in reply.text and "鸣潮" in reply.text

    async def subscriptions(sid, cmd="/card subs"):
        reply = await command(sid, cmd, "card_subs")
        assert isinstance(reply, Plain) and "当前会话已订阅推送" in reply.text
        return reply.text

    async def query_cards():
        for cmd, handler in (
            (f"/card {SAMPLE}", "on_card_direct_query"),
            (f"/card 鸣潮 {SAMPLE}", "on_card_direct_query"),
            (f"/card   鸣潮  {SAMPLE}", "on_card_direct_query"),
            (f"card {SAMPLE}", "on_card_direct_query"),
            (f"/card 鸣潮 {SAMPLE}一图流", "on_card_direct_query"),
            (f"card 鸣潮 {SAMPLE} 的一图流", "on_card_direct_query"),
            (f"/一图流 鸣潮 {SAMPLE}", "cmd_yituliu_alias"),
            (f"/一图流 鸣潮 {SAMPLE}一图流", "cmd_yituliu_alias"),
            (f"鸣潮{SAMPLE}一图流", "on_game_card_query"),
        ):
            with patch.object(plugin, "_handle_card_query", wraps=plugin._handle_card_query) as explicit, \
                    patch.object(plugin, "_reply_card_with_on_demand", wraps=plugin._reply_card_with_on_demand) as lookup:
                reply = await command("a", cmd, handler)
                lookup.assert_called_once()
                if handler == "on_game_card_query":
                    explicit.assert_not_called()
                else:
                    explicit.assert_called_once()
            assert isinstance(reply, Image), (cmd, reply)
            await assert_original_image(reply)
        # 群聊不带唤醒前缀时，保留命令既不执行也不应误入角色查询。
        await command("a", "card  subs", None)
        await command("a", "1", None)
        no_list = await command("a", "/card 选 1", "on_card_direct_query")
        assert isinstance(no_list, Plain) and "过期" in no_list.text
        atlas = await command("a", "/card 图鉴 鸣潮 文字", "on_card_direct_query")
        assert isinstance(atlas, Plain) and SAMPLE in atlas.text and "/card 选 1" in atlas.text
        other = await command("b", "/card 选 1", "on_card_direct_query")
        assert isinstance(other, Plain) and "过期" in other.text
        state = await command("a", "/一图流 选 1 状态", "cmd_yituliu_alias")
        assert isinstance(state, Plain) and SAMPLE in state.text
        reply = await command("a", "/card 选 1", "on_card_direct_query")
        assert isinstance(reply, Image)
        await assert_original_image(reply)

    async def preview_queries():
        core = import_module(f"data.plugins.{NAME}.core")
        adapter = plugin._get_adapter("zzz")
        row = core.CatalogEntry("2296", "卡芙卡", is_preview=True)
        with patch.object(plugin, "enable_on_demand_sync", True), \
                patch.object(adapter, "probe_catalog", return_value=[row]) as probe, \
                patch.object(plugin, "_sync_single_char_subprocess") as sync:
            query = await command("a", "/card 绝区零 卡妈", "on_card_direct_query")
            assert isinstance(query, Plain) and "预告" in query.text, query
            atlas = await command("a", "/card 图鉴 绝区零 在线 预告 文字", "on_card_direct_query")
            assert isinstance(atlas, Plain) and "卡芙卡" in atlas.text, atlas
            for cmd in ("选 1", "材料 绝区零 卡妈", "绝区零 卡妈 状态", "添加 绝区零 卡妈"):
                reply = await command("a", f"/card {cmd}", "on_card_direct_query")
                assert isinstance(reply, Plain) and "预告" in reply.text, reply
            probe.assert_called_once()
            sync.assert_not_called()

    async def hoyo_queries():
        """从真实宿主入口检查分游戏别名、自然语言、卡图隔离与本地材料。"""
        core = import_module(f"data.plugins.{NAME}.core")
        assert {"genshin", "hsr"} <= set(plugin.enabled_games)
        for game, name, title, alias, key, slot, currency in (
            ("genshin", "雷电将军", "原神", "雷神", "ascension_90", "突破", "摩拉"),
            ("hsr", "黄泉", "星铁", "Acheron", "ascension_80", "晋阶", "信用点"),
        ):
            gp = plugin.paths.for_game(game)
            gp.ensure_dirs()
            data = {
                "meta": {"game_id": game, "guide_pending": True,
                         "template_hash": core.get_template_hash(plugin._get_adapter(game).get_template_path())},
                "character": {"name": name, "element": "雷"},
                "materials": {key: [{"name": currency, "count": 6000}],
                              "steps": {key: {slot: [{currency: 1000}] * 6}}},
            }
            (gp.chars_dir / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
            image = (Path("data/plugins") / NAME / "assets/game_icons" / f"{game}.png").read_bytes()
            (gp.cards_dir / f"{name}.png").write_bytes(image)
            with patch.object(plugin, "enable_on_demand_sync", False):
                for cmd, handler in (
                    (f"/card {title} {alias}", "on_card_direct_query"),
                    (f"/一图流 {game} {name}", "cmd_yituliu_alias"),
                    (f"{title}{name}一图流", "on_game_card_query"),
                ):
                    reply = await command("hoyo", cmd, handler)
                    assert isinstance(reply, Image), (cmd, reply)
                    assert Path(await reply.convert_to_file_path()).read_bytes() == image
            text = await command("hoyo", f"/card 材料 {title} {name} {slot} 1-3", "on_card_direct_query")
            assert isinstance(text, Plain) and currency in text.text and "2,000" in text.text, text
        sub = await command("hoyo", "/card sub 原神 星铁", "card_sub")
        assert isinstance(sub, Plain) and "原神" in sub.text and "星穹铁道" in sub.text, sub

    async def after_preview_reload():
        core = import_module(f"data.plugins.{NAME}.core")
        adapter = plugin._get_adapter("zzz")
        released = core.CatalogEntry("2296", "卡芙卡", is_preview=False)
        # 跨会话、重载且关闭联网后仍应遵守旧记录。复核解除后可原样读取旧图。
        with patch.object(adapter, "probe_catalog", return_value=[released]) as probe, \
                patch.object(plugin, "_sync_single_char_subprocess") as sync:
            with patch.object(plugin, "enable_on_demand_sync", False):
                denied = await command("b", "/card 绝区零 卡妈", "on_card_direct_query")
                assert isinstance(denied, Plain) and "预告" in denied.text
                probe.assert_not_called()
            with patch.object(plugin, "enable_on_demand_sync", True):
                atlas = await command("a", "/card 图鉴 绝区零 在线 文字", "on_card_direct_query")
                assert isinstance(atlas, Plain) and "卡芙卡" in atlas.text and "预告" not in atlas.text
            with patch.object(plugin, "enable_on_demand_sync", False):
                reply = await command("b", "/card 绝区零 卡妈", "on_card_direct_query")
                assert isinstance(reply, Image)
                assert Path(await reply.convert_to_file_path()).read_bytes() == expected
            probe.assert_called_once()
            sync.assert_not_called()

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
        await pipeline_scheduler.initialize()
        dispatcher = asyncio.create_task(bus.dispatch())
        for group in ("a", "b"):
            await subscribe(group)
        expected = _seed(plugin, import_module(f"data.plugins.{NAME}.core"))
        replacement = (Path("data/plugins") / NAME / "assets/game_icons" / f"{GAME}.png").read_bytes()
        assert replacement != expected
        await hoyo_queries()
        await query_cards()
        reply = await command("a", "/card 登记 1", "on_card_direct_query")
        assert isinstance(reply, Plain) and SAMPLE in reply.text and "添加 1 位" in reply.text
        other = await command("b", "/card 我的角色", "on_card_direct_query")
        assert isinstance(other, Plain) and SAMPLE not in other.text
        for group in ("a", "b"):
            mine = await command(group, "/card 图鉴 鸣潮 已登记 文字", "on_card_direct_query")
            assert isinstance(mine, Plain) and (SAMPLE in mine.text) == (group == "a")
        material = await command("a", "/card 选 1 材料", "on_card_direct_query")
        assert isinstance(material, Plain) and "2,200,000" in material.text
        changed = await command("a", "/card 库存 1=30000 2=8", "on_card_direct_query")
        assert isinstance(changed, Plain) and "已更新 2 种" in changed.text
        deficit = await command("a", "/card 缺口", "on_card_direct_query")
        assert isinstance(deficit, Plain) and "2,170,000" in deficit.text and "测试材料" not in deficit.text
        other = await command("b", "/card 库存 鸣潮", "on_card_direct_query")
        assert isinstance(other, Plain) and "暂无" in other.text
        target = await command("a", "/card 保存计划 主队", "on_card_direct_query")
        assert isinstance(target, Plain) and "已保存" in target.text
        other = await command("b", "/card 我的计划", "on_card_direct_query")
        assert isinstance(other, Plain) and "暂无" in other.text
        assert await patrol() == 1
        assert "已发送 1" in await subscriptions("a")
        assert "待发送 1" in await subscriptions("b", "/card   subs")
        await preview_queries()
        gp = plugin.paths.for_game("zzz")
        gp.ensure_dirs()
        (gp.cards_dir / "卡芙卡.png").write_bytes(expected)
        task = plugin._patrol_task
        ok, error = await pm.reload(NAME)
        assert ok, error
        meta = ctx.get_registered_star(NAME)
        assert plugin is not meta.star_cls and task.done()
        plugin = meta.star_cls
        assert plugin._patrol_task is not None
        await after_preview_reload()
        await subscribe("c", "/card  sub 鸣潮")
        saved = await command("a", "/一图流 我的角色 鸣潮", "cmd_yituliu_alias")
        assert isinstance(saved, Plain) and SAMPLE in saved.text
        expired = await command("a", "/card 库存 1=0", "on_card_direct_query")
        assert isinstance(expired, Plain) and "过期" in expired.text
        stored = await command("a", "/一图流 库存 鸣潮", "cmd_yituliu_alias")
        assert isinstance(stored, Plain) and "30,000" in stored.text
        no_undo = await command("a", "/card 撤销库存", "on_card_direct_query")
        assert isinstance(no_undo, Plain) and "没有可撤销" in no_undo.text
        targets = await command("a", "/一图流 我的计划 鸣潮", "cmd_yituliu_alias")
        assert isinstance(targets, Plain) and "主队" in targets.text and SAMPLE in targets.text
        reopened = await command("a", "/card 计划 主队 缺口", "on_card_direct_query")
        assert isinstance(reopened, Plain) and "2,170,000" in reopened.text and "测试材料" not in reopened.text
        deleted = await command("a", "/card 删除计划 主队", "on_card_direct_query")
        assert isinstance(deleted, Plain) and "已删除" in deleted.text
        material = await command("a", f"/card 材料 鸣潮 {SAMPLE} 突破 2-4", "on_card_direct_query")
        assert isinstance(material, Plain) and "35,000" in material.text and "缺 5,000" in material.text
        with patch.object(import_module(f"data.plugins.{NAME}.main"), "render_materials",
                          return_value=expected) as rendered:
            pic = await command("a", "/card 缺口 图片", "on_card_direct_query")
            rendered.assert_called_once()
            assert isinstance(pic, Image)
            await assert_original_image(pic)
        cleared = await command("a", "/card 清空库存 鸣潮", "on_card_direct_query")
        assert isinstance(cleared, Plain) and "共 2 种" in cleared.text
        with patch.object(plugin, "_run_single_sync_background") as single, \
                patch.object(plugin, "_run_multi_sync_background") as bulk:
            denied = await command("a", f"/一图流 sync 鸣潮 单人 {SAMPLE}", "cmd_yituliu_alias")
            assert isinstance(denied, Plain) and "权限不足" in denied.text
            single.assert_not_called()
            started = await command("a", f"/card sync 鸣潮 单人 {SAMPLE}", "card_sync", sender="bot-admin")
            assert isinstance(started, Plain) and "正在核对" in started.text
            await plugin._sync_task
            single.assert_awaited_once()
            assert single.await_args.args[1:] == (GAME, SAMPLE)
            bulk.assert_not_called()
        reply = await command("a", "/card 我的配队 鸣潮", "on_card_direct_query")
        assert isinstance(reply, Plain) and "已登记 1 位" in reply.text and "缺 队员甲、队员乙" in reply.text
        assert "/card 队伍材料 1" in reply.text
        full = await command("a", "/card 队伍材料 1", "on_card_direct_query")
        assert isinstance(full, Plain) and "队员甲" in full.text and "队员乙" in full.text and "未合并" in full.text
        only = await command("a", "/card 队伍材料 1 已登记 突破 2-4", "on_card_direct_query")
        assert isinstance(only, Plain) and "需 35,000" in only.text
        other = await command("b", "/card 队伍材料 1", "on_card_direct_query")
        assert isinstance(other, Plain) and "过期" in other.text
        # 本地宿主禁用浏览器进程。这一步用随包图片单独验证内存发送和指令路由。
        with patch.object(import_module(f"data.plugins.{NAME}.main"), "render_lineups",
                          return_value=expected) as rendered:
            reply = await command("a", f"/card 我的配队 鸣潮 {SAMPLE} 图片", "on_card_direct_query")
            rendered.assert_called_once()
            assert isinstance(reply, Image)
            await assert_original_image(reply)
        folder = plugin.paths.for_game(GAME).chars_dir
        costs = json.loads((folder / f"{SAMPLE}.json").read_text(encoding="utf-8"))["materials"]
        for name in ("队员甲", "队员乙"):
            doc = {"meta": {"game_id": GAME}, "character": {"name": name}, "materials": costs}
            (folder / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")
        team = await command("a", "/一图流 队伍材料 01 突破 2-4 1-2 3-5", "cmd_yituliu_alias")
        assert isinstance(team, Plain) and "需 105,000" in team.text and "队员乙 3→5 阶" in team.text
        costs = await command("a", "/card 明细 1", "on_card_direct_query")
        assert isinstance(costs, Plain) and "35,000" in costs.text and "10,000" in costs.text
        assert "60,000" in costs.text and "合计需 105,000" in costs.text
        stored = await command("a", "/card 保存计划 全队", "on_card_direct_query")
        assert isinstance(stored, Plain) and "已保存" in stored.text
        trial = await command("a", "/card 试算 全队 3-4 2-3 4-5", "on_card_direct_query")
        assert isinstance(trial, Plain) and "试算未保存" in trial.text and "需 75,000" in trial.text
        cleared = await command("a", "/card 清空角色 鸣潮", "on_card_direct_query")
        assert isinstance(cleared, Plain) and "已清除 1 条" in cleared.text
        reopened = await command("a", "/card 计划 全队", "on_card_direct_query")
        assert isinstance(reopened, Plain) and "需 105,000" in reopened.text
        trial = await command("a", "/card 试算 全队 3-4 2-3 4-5", "on_card_direct_query")
        assert isinstance(trial, Plain) and "需 75,000" in trial.text
        revised = await command("a", "/card 保存计划 全队 覆盖", "on_card_direct_query")
        assert isinstance(revised, Plain) and "已保存" in revised.text
        reopened = await command("a", "/card 计划 全队", "on_card_direct_query")
        assert isinstance(reopened, Plain) and "需 75,000" in reopened.text and "试算未保存" not in reopened.text
        extra = await command("a", f"/card 材料 鸣潮 {SAMPLE} 突破 2-4", "on_card_direct_query")
        assert isinstance(extra, Plain) and "需 35,000" in extra.text
        stored = await command("a", "/card 保存计划 备用", "on_card_direct_query")
        assert isinstance(stored, Plain) and "已保存" in stored.text
        stock = await command("a", "/card 库存 贝币=30000", "on_card_direct_query")
        assert isinstance(stock, Plain) and "已更新 1 种" in stock.text
        combined = await command("a", "/一图流 合算 全队 备用 缺口", "cmd_yituliu_alias")
        assert isinstance(combined, Plain) and "需 90,000　有 30,000　缺 60,000" in combined.text
        detail = await command("a", "/card 明细 1", "on_card_direct_query")
        assert isinstance(detail, Plain) and "重叠部分已扣除 20,000" in detail.text
        progress = await command("a", "/card 进度", "on_card_direct_query")
        assert isinstance(progress, Plain) and "同步可升 0/4 步" in progress.text and "缺 40,000" in progress.text
        stock = await command("a", "/card 库存 1+=4万", "on_card_direct_query", message_id="delivery-1")
        assert isinstance(stock, Plain) and "30,000→70,000" in stock.text
        retry = await command("a", "/card 库存 1+=4万", "on_card_direct_query", message_id="delivery-1")
        assert isinstance(retry, Plain) and "重复投递" in retry.text
        refreshed = await command("a", "/一图流 刷新", "cmd_yituliu_alias")
        assert isinstance(refreshed, Plain) and "同步可升 3/4 步" in refreshed.text and "缺 20,000" in refreshed.text
        undone = await command("a", "/一图流 撤销库存", "cmd_yituliu_alias")
        assert isinstance(undone, Plain) and "70,000→30,000" in undone.text
        goal = await command("a", "/card 清单", "on_card_direct_query")
        assert isinstance(goal, Plain) and "需 90,000　有 30,000　缺 60,000" in goal.text
        ready = await command("a", "/card 备齐 本页", "on_card_direct_query")
        assert isinstance(ready, Plain) and "贝币 30,000→90,000" in ready.text
        again = await command("a", "/一图流 备齐 1", "cmd_yituliu_alias")
        assert isinstance(again, Plain) and "未修改" in again.text
        complete = await command("a", "/card 缺口", "on_card_direct_query")
        assert isinstance(complete, Plain) and "全部备齐" in complete.text
        other = await command("b", "/card 合算 全队 备用", "on_card_direct_query")
        assert isinstance(other, Plain) and "没有" in other.text
        refused = await command("a", "/card 保存计划 全队 覆盖", "on_card_direct_query")
        assert isinstance(refused, Plain) and "单个计划" in refused.text
        cleared = await command("a", "/card 清空计划 全部", "on_card_direct_query")
        assert isinstance(cleared, Plain) and "共 2 个" in cleared.text
        expired = await command("a", "/card 库存 1=0", "on_card_direct_query")
        assert isinstance(expired, Plain) and "过期" in expired.text
        for name in ("队员甲", "队员乙"):
            (folder / f"{name}.json").unlink()
        removed = await command("a", "/card 我的角色", "on_card_direct_query")
        assert isinstance(removed, Plain) and SAMPLE not in removed.text
        await query_cards()
        assert await patrol() == 1
        assert await patrol() == 0
        assert attempts == ["a", "b", "b"] and received == ["a", "b"]
        assert "已发送 1" in await subscriptions("b")
        assert "已发送 0" in await subscriptions("c")
        await pm._terminate_plugin(meta)
        assert plugin._patrol_task is None
        print("HOST TEST OK", attempts, received, "messages", commands, "single replies", single_replies)
    finally:
        if dispatcher is not None:
            dispatcher.cancel()
            await asyncio.gather(dispatcher, return_exceptions=True)
            if hasattr(bus, "close"):
                await bus.close()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    _isolate()
