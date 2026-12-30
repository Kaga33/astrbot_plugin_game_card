# 项目开发规范（AGENTS.md）

多游戏全角色高清一图流插件 / 独立工具（支持《鸣潮》《绝区零》《明日方舟：终末地》《异环》《原神》《崩坏：星穹铁道》）。**改动代码或模板前请遵守以下约束。**

## 1. 核心约束

1. **核心层严格解耦与分游戏持久化**：`core/`、`cli.py`、`api_server.py` 与 `sync_wiki.py` **严禁导入 `astrbot`**；全库严禁导入 Python 内置 `logging` 模块（AstrBot 插件市场上架规范），仅允许在 `main.py` 从 `astrbot.api` 导入 `logger`，`core/` 如需输出日志须由入口层注入；`core/` 内部模块互相导入（含动态 `pkgutil`/`importlib` 扫描）**严禁使用 `import core...` / `from core...` 绝对导入，必须统一使用相对导入**（AstrBot 以 `data.plugins.<plugin>.main` 包方式加载时插件目录不在 `sys.path` 上，绝对导入 `core` 会导致 `No module named 'core'` 加载失败，且双命名空间会破坏 `issubclass` 判定）；`core/` 内 `playwright` 与 `PIL` 须在函数内**延迟导入**（严禁模块顶层导入）；库函数严禁 `raise SystemExit`（退出码仅由 CLI 入口控制）；全部路径经 `core.paths` 动态解析，严禁写死本机绝对路径。新增游戏须置于 `core/games/<game_id>/` 并继承 `BaseGameAdapter`，入口层自然语言正则与默认启用游戏列表须由 `discover_adapters()` 动态派生（严禁写死游戏列表），且新增适配器升级时须经 `config_state.json`（`known_games` + `reconcile_game_list_config`）自动将版本新增游戏合入已持久化 `enabled_games`/`default_games` 并回写宿主配置（同时尊重用户手动禁用记录，查询未启用且无本地卡片的游戏须明确提示未启用而非等待同步）；角色匹配统一走 `core.aliases` 多级引擎（L1 别名 -> L2 分段/英文名 -> L3 唯一前缀 -> L4 显式包含，歧义只提示不乱猜）。运行时数据（`games/<game_id>/{chars,cards,kb_docs,assets}`、`subscriptions.json`、`push_state.json`、`config_state.json`、`help_cache/`、`overrides/`）统一存于 `data/plugin_data/astrbot_plugin_game_card`（启动时自动兼容无损迁移旧目录 `astrbot_plugin_ww_card`，同进程迁移锁须用 `threading.RLock()` 防嵌套自死锁；状态文件损坏须先备份 `.corrupt-<ts>` 再重置），不得写入源码目录；`overrides/` 优先级最高且不被爬虫覆盖。
2. **卡片视觉规范**（全游戏共享精密战术板体系见 `DESIGN.md` 与 `templates/base.html`；《鸣潮》专属约束以 `templates/card_ww.html` 为准）：
   - 视觉体系：采用无边框冷石板层级（禁用背景网格线、四角装饰角标与 `< 11px` 微型字），`templates/card_ww.html` 顶部徽章区仅保留 **星级 + 属性 + 武器类型** 三项，不添加 `damage_type` 标签。
   - **属性标签**沿用属性主题强调色（图标反色白加微光晕，不套实心圆底）；**武器类型标签**固定为中性冷灰风格。
   - **共鸣链与技能图标**保持深底圆圈与亮显反色，确保深色背景下清晰可辨。
   - **立绘去重影与透明裁剪**：透明全身立绘下载及渲染前须经 `core.dict_cache.trim_transparent_image` / `BaseGameAdapter.prepare_render_context` 自动裁去四周多余透明留白并贴底渐隐（`bottom: 0` + `object-position: center bottom`），禁止 1:1 透明画布悬空缩成小图；严禁同张立绘同时渲染 `.hero-bg-splash` 与 `.hero-stand` 产生背景重影（无独立背景图时必须置 `show_bg_splash: false` 或不渲染背景 `<img>`）。
   - **新游戏验收**按 `DESIGN.md` 检查首屏主体、档案、徽章、节点、技能、配队和养成。按槽位区分专属图、通用阶标和无图三种情况，缺图保留真名，缺资料收起空块，禁止重复编号、伪造推荐或星级。取景不确定时完整贴底展示。
   - **视觉更新**统一复用 `BaseGameAdapter` 的本地单卡重绘。模板使用静态引用，模板之外的公共构图规则变化须更新 `get_template_hash` 中的布局版本。查询只处理命中项，禁止因样式变化启动联网同步、改抓取时间或触发新角色推送。失败保留可用旧图和旧指纹。
3. **免登录零 Token 数据源避坑红线**：
   - **身份与来源**须核对目录、详情和素材所属角色（含数字、形态、语言及 ID），多义、未完成页或已知串角不参与拼装、重绘和发送。资料缺项与样式过期分别判断，备用素材记录实际成功 URL 指纹，同一组测算口径一致，分组校验材料完整性，完整旧卡不得被残缺资料覆盖。
   - **推荐与旧卡保护**。技能优先级、等级、节点收益、星级与装备建议须有对应角色的来源，缺项留空并按攻略就绪条件复检。校验同类资料和具体质量问题的变化，不能用其他新增项抵消丢失的正文、图标或材料。手工覆盖合并后重新评估。
   - **阶段一与按需同步门控**：阶段一 `probe_catalog` 须走纯 HTTP 公开接口，严禁启动 Playwright 或调用付费 LLM；入口层按需单角色同步（`enable_on_demand_sync`）须先过噪音词过滤与阶段一目录缓存命中门控，未命中官方目录严禁拉起 Playwright 子进程；
   - **区服进度与攻略就绪**。按目标区服核实实装时间，其他区服的预告标记只约束该来源。剧情、预告、别名或资料站建页均不能单独证明角色已开放。发现角色、允许查询档案、允许推送攻略分开验收。档案待补时只展示核实项并继续巡检，即使放宽推送条件也不发半成品。阶段一核实的改期须独立持久化，重启或到达新时刻后仍须复核开放证据，查卡和待发重试不得绕过。覆盖跨时区开放、来源滞后、资料补齐及目录 ID 切换后不重复推送的测试。
   - **预告复核**。按最终目标和本次目录逐人复核，角标过期、排期到达或其他角色已开放均不能单独解除已知预告。预告记录损坏时保留尚未核实的范围。清单按库存、计划的顺序加锁，角色登记先锁角色库。随后按游戏 ID 排序，每款游戏先锁卡片再锁预告，只锁实际需要的记录。
   - **社区攻略复核**。先核对原作者、开放后的原帖、角色身份、技能与节点，再按白名单读取结构化字段。保留出处、复核日期与测算条件，独立模拟、累计收益和装备对比须分开标明基准。资料文件不得指定请求地址或本地路径。验证同角色攻略更新、缺源回退、整组素材缺失及完整旧卡防降级。
   - **巡检基线与防刷屏熔断**：各适配器 `probe_catalog` 返回空目录须显式抛异常禁止覆盖或完成基线；`PushStateStore` 禁止空目录置 `baseline_seeded=true`、支持按归一化角色名平滑迁移 `entry_id`（兼容 `pageid`/`prydwen:` 切换），并对单轮超阈值的异常增量与残余积压自动折叠为 `seeded` 防止群聊刷屏；老角色静默更新每轮设上限且与推送候选批隔离执行，结合退出码、每个目标角色的 JSON 与 PNG 更新及目录修订校验后再推进状态，重启待发也须按当前目录和攻略就绪条件复核；所有子进程须设超时并在 `terminate()` 时 `terminate/kill/wait` 清理，`_sync_lock` 仅锁阶段二同步（严禁锁阶段一探测或消息推送）。
   - **预告与会话推送**。首巡静默保留已核实预告，预告期与攻略观察期分开。覆盖长预告、修订不变时补齐和低频复查与新增批次并存。首次分发固定订阅范围，逐会话保存结果，重试前复核订阅、角色与目录修订。重启、换 ID 或部分失败不得重发已成功会话，退订再订阅不继承旧任务。跳过和失败不得计为发送成功，插件发送结果不能充当客户端回执。
   - **BWIKI** 须经共享线程安全 `core.bwiki.wait_bwiki_slot`（间隔 **≥1.5s**）与 `is_bwiki_retryable_error`（优先判定 `HTTPError.code` 567/429/503）退避请求，单干员页合并 `prop=wikitext|text` 一次拉取；
   - **原神与星铁**按国服图鉴及养成计算器交叉确认角色开放，分别校验图鉴条目号、游戏角色号与具体形态。原神祈愿图须核对角色目录的素材标识，配队按明确的配装流派筛选，保留队内定位与示例命座。星铁须用 `sr_wiki` 专属详情，避免同编号跨游戏错页。强化前后的行迹与星魂不混用。突破、晋阶与逐项技能消耗按升阶明细核验，不按汇总反推。
   - **Prydwen & 终末地滞后回退**：Prydwen 须解析 `self.__next_f` RSC 载荷（勿用已 `410` 的 `page-data.json`）；ZZZ/终末地/异环拉取 Prydwen 目录与详情须经 `core.dict_cache.is_retryable_http_error` 对瞬态 HTTP 异常及空 RSC 载荷退避重试（404 快速失败），避免无 BWIKI 建档角色单次抖动失败；新角色 `analytics` 为空时绝区零须回退解析 `teams` 编辑推荐配队；终末地 BWIKI 目录滞后时须合并 Prydwen 目录并消费 `fullImageUrl`（占位星级置 `0` 以免覆盖 Prydwen 真实星级）；
   - **HoYoWiki 新角色双语回退**：`zh-cn` 技能材料须按 `ep_id` 反查简体中文并过滤假名；详情接口须校验 `retcode` 与非空 `data.page` 并退避重试；新角色 `zh-cn` 列表/详情为空占位时须从 `en-us` 补查 `entry_page_id` 并仅提取立绘、图标与中文化材料，严禁英文文案泄漏到中文卡片；仅当双语均返回有效页面且均未录入材料时方可标记 `hoyowiki_materials_pending` 放行 `missing_materials`（保留 `--fix-missing` 自动补齐，且 `should_preserve_existing_card` 仍禁止无材料新版覆盖已有材料旧卡）。
   - **词典持久缓存、资产指纹与质量门控**：外部词典须经 `core.dict_cache` 持久化并支持分项回退，在线与缓存全缺失须 Fail-Fast 中止；图片资产须经 `.url_manifest.json` 校验 URL 指纹变更自动覆盖刷新；全部卡片须过 `core.quality.evaluate_card_quality`（禁英文泄漏与残缺占位）及 `should_preserve_existing_card` 防降级覆盖保护，落盘须经 `render_and_commit_character` 先渲染临时 PNG 再依次原子替换 `PNG -> MD -> JSON`。同游戏写入与读取共用短时文件锁，先写入备份和事务日志，整组校验后才确认提交。启动和读写前恢复未完成事务，无法确认一致性时保留现场并暂停发送。禁止跨渲染、联网或发送持锁。
4. **样式调整先离线预览**：修改模板或渲染逻辑时优先用本地 JSON 离线重渲染 1~2 个样本角色，验证新旧资料、缺图回退、实际导出和重复查询。**严禁无故全量重爬**。
   - **每款游戏的升级门禁**：适配器实现 `needs_profile_update`，增量跳过也要检查实际缺项。分别验证完整资料仅换版、旧结构缺资料、已换版仍缺资料。缺资料且允许联网时，先经目录核实再补当前角色，发送前重读产物。不能只改模板摘要模拟旧资料，也不能将退出码当作补齐证明。补齐失败保留可用旧图，已确认串角不得发送。
5. **控制单次读取量**：**严禁一次性批量读取 `chars/` 下的全部角色 JSON**；排查数据最多抽查 1~2 个样本或用单行统计脚本。
6. **版本与发布**：每次 `git push` 前须递增 `metadata.yaml` 版本号，并确认全库无写死本机路径、Cookie、Token、API Key 泄露。运行时版本只读 `metadata.yaml`，`CHANGELOG.md` 按版本倒序，以 `## vX.Y.Z - YYYY-MM-DD` 记录功能、依赖变动和升级方法。发版时更新交接文档并跑完整离线测试。
   - 获得发布授权后，让正式版标签、默认分支发布提交和 GitHub Release 版本一致。安装 ZIP 从该提交导出，顶层为 `astrbot_plugin_game_card/`，不得混入运行数据和本机工具目录。发布后核对远端提交、标签、附件下载与 SHA-256。已发布的标签禁止挪用，修复另升版本。

## 2. 常用验证命令

```bash
# 全量离线单测门禁（含零 astrbot 依赖与发布合规检查）
python -m unittest discover -s tests -v

# 纯 HTTP 目录探测 / 离线重渲染样本 / Help 卡片导出
python cli.py --game all --probe
python cli.py 长离 --refresh
python cli.py --sync --render-only --char 长离 菲比
python cli.py --export-help-html help_preview.html
```

## 3. 维护约定

仅在架构红线、长期视觉原则或外部数据源踩坑规避方式变化时按需补充；全文保持精简（不超过 60 行），避免与 `README.md` 或代码细节重复。
