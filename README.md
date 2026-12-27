<div align="center">
  <img src="logo.png" alt="astrbot_plugin_game_card Logo" width="128" />
  <h1>多游戏角色高清一图流 (astrbot_plugin_game_card)</h1>
  <p>支持 <b>《鸣潮》</b> · <b>《绝区零》</b> · <b>《明日方舟：终末地》</b> · <b>《异环》</b> 的插件化全角色高清一图流攻略工具</p>
  <p>三层零 LLM Token 混合管线 · 两阶段自动巡检 · 会话订阅就绪推送 · 暗色工业风 Help 卡片</p>
  <p><a href="https://github.com/Kaga33/astrbot_plugin_game_card/releases/latest">下载最新正式版</a> · <a href="CHANGELOG.md">更新日志</a> · <a href="#效果预览">卡片预览</a></p>
</div>

---

采用 **「零依赖核心层 (`core/`) + 可插拔游戏适配器 (`core/games/`) + 多入口 (`main.py` / `cli.py` / `api_server.py`)」** 架构：既可作为 **AstrBot** 插件一键安装、定时追更并向群聊自动推送新角色攻略，也可脱离 AstrBot 以 **独立 CLI** 或 **轻量 HTTP API** 运行，供 NoneBot、Koishi、脚本或 Web 服务直接调用。

---

## 支持游戏一览

| 游戏名称 | `game_id` | 常用触发别名 | 公开数据源（免登录 / 零 Token） | 卡片特色模块 |
| :--- | :--- | :--- | :--- | :--- |
| **鸣潮** | `wuthering_waves` | `鸣潮`、`mc`、`ww` | 库街区《鸣潮》官方 WIKI | 共鸣链 (6)、武器推荐、声骸套装与已核实的 COST 分配、轮切配队 |
| **绝区零** | `zzz` | `绝区零`、`zzz`、`绝` | 米游社 OBC + HoYoWiki + BWIKI + Prydwen | 影画 (6)、音擎推荐、驱动盘 `4+2` & `4/5/6` 主词条、邦布协同 |
| **明日方舟：终末地** | `endfield` | `终末地`、`zmd`、`endfield` | BWIKI + CEP + 基质工具箱 + wiki.gg + Prydwen | 干员档案、五档潜能、连携条件、武器与基质、精英化及专精材料 |
| **异环** | `nte` | `异环`、`yh`、`nte`、`yihuan` | 国服公告、NTE DB、异环信息站、Everness、BWIKI、GameKee、Prydwen、国服攻略 | 国服先行档案、六档觉醒与两次共鸣、弧盘、空幕卡带、驱动特化、异能环合配队、突破及技能材料 |

> 新游戏在 `core/games/<game_id>/` 中继承 `BaseGameAdapter` 即可接入查询。开发时请核对[设计与验收标准](DESIGN.md)和[数据源规范](docs/DATA_SOURCES.md)。

---

## 功能特性

- **按自己的角色查队伍**。从图鉴按编号登记，或直接输入全名和外号。查看已有攻略中的可用队伍、缺员和双队组合，无需绑定游戏账号。
- **旧卡按需更新**。更新并重载插件后照常查卡，无需全量 `/card sync`。纯样式变化时离线重绘，旧资料缺项时默认只联网补齐当前角色。
- **攻略缺项**。四款游戏查卡时都会检查旧版推荐依据。离线重绘会隐藏无法核实的固定加点或节点收益，保留原始资料及手工覆盖。资料暂缺时可先查档案，待补攻略不会自动推送。
- **异环国服先行角色**。发送 `/card 异环 妮夏` 可查已开放的角色。国内攻略经过核对后即可补齐推荐，无需等待国际服攻略上线。仅有档案时会标明攻略待补，暂缓自动推送。
- **高清 2x 精密战术板长图**：统一 `900px` 逻辑宽度（`1800px` 导出），按角色属性自动切换主题强调色，完整呈现养成优先级、面板参考、装备套装、配队方案与材料清单。
- **三层零 LLM Token 混合管线**：
  - **Layer A（中文官方/社区图鉴）**：精准中文名、立绘、技能/材料/头像图标与自动双语词典构建；
  - **Layer B（结构化攻略）**。使用库街区专题、Prydwen 公开数据及已核对的异环国服攻略。知识库保留国服攻略的作者、原帖、测算条件和来源链接。
  - **Layer C（本地手动覆盖 `overrides/`）**。将修正文件放在 `data_dir/overrides/<game_id>/<角色名>.json`，优先于随包的可选修正，不会被同步覆盖。
- **两阶段零 Token 自动巡检 & 就绪推送**：
  - **阶段一**：纯 HTTP 轻量探测各游戏目录，首次初始化静默建立基线（绝不向群聊补推历史老角色）；
  - **阶段二**按需处理新角色、已有角色更新及查询发现的旧资料缺项。新角色攻略尚未齐备时进入 `watching` 观察队列，待核心资料就绪后再向订阅会话节流推送。
- **暗色工业风 Help 帮助卡片**：`/card help` 动态读取 `metadata.yaml` 版本号，展示支持游戏矩阵、本地卡片统计、当前会话订阅状态与全量指令速查（支持缓存命中、`html_render` 降级与 `/card help text` 纯文本兜底）。
- **规范数据隔离与无损迁移**：所有持久化数据（`games/<game_id>/{chars,cards,kb_docs,assets}`、`subscriptions.json`、`push_state.json`、`config_state.json`、`rosters/`、`help_cache/`、`overrides/`）统一存储于 `data/plugin_data/astrbot_plugin_game_card`，插件源码目录只保留代码与静态资源；支持从旧目录 `data/plugin_data/astrbot_plugin_ww_card` 及旧版鸣潮存量目录启动时自动无损迁移至新目录与 `games/wuthering_waves/`（亦可通过环境变量 `GAME_CARD_DATA_DIR` 自定义数据目录，兼容旧变量 `WW_CARD_DATA_DIR`）。

---

## 效果预览

**角色图鉴**　发送 `/card 图鉴 鸣潮` 浏览本地名单，或用 `/card 图鉴 鸣潮 在线 热熔` 查看公开目录中的热熔角色。当前页编号从 1 开始，发送 `/card 选 1` 获取完整卡片。

<p align="center">
  <img src="docs/preview_atlas.jpg" alt="鸣潮热熔角色图鉴" width="510" />
</p>

**个人配队**　登记妮夏、达芙蒂尔、黑羽和伊洛伊后，发送 `/card 我的配队 异环 妮夏 图片`。下图使用示例名单，显示已集齐的治疗续航队和还缺早雾的黯星增伤队。

<p align="center">
  <img src="docs/preview_lineup.jpg" alt="异环妮夏个人配队和缺员提示" width="510" />
</p>

**本地速查**　首次使用先发送 `/card 异环 妮夏` 获取完整攻略，再发 `/card 妮夏 简` 查看[速查示例](docs/preview_quick.jpg)。速查只读取本地资料，不触发联网更新。核验日期来自攻略记录，采集日期仅代表抓取时间。档案内容变更后自动更新速查图，缓存目录为 `help_cache/quick/`，最多保留 64 张。

跨游戏查名优先使用本地结果。同级候选存在歧义时会给出可复制的完整指令。本地没有命中且开启按需同步时，并发探测游戏目录；有目录超时或不可用时，可指定游戏继续查询。

实际输出为 `1800px` 宽的 PNG，点击下方预览可查看完整攻略。

| 鸣潮 · 莉莉 | 绝区零 · 知更鸟 | 终末地 · 小刻 | 异环 · 残虹 |
| :---: | :---: | :---: | :---: |
| [![莉莉](docs/preview_ww_lily.jpg)](docs/preview_ww_lily.jpg) | [![知更鸟](docs/preview_zzz_robin.jpg)](docs/preview_zzz_robin.jpg) | [![小刻](docs/preview_endfield_kay.jpg)](docs/preview_endfield_kay.jpg) | [![残虹](docs/preview_nte_zankou.jpg)](docs/preview_nte_zankou.jpg) |

异环国服先行示例可对照[妮夏档案](docs/preview_nte_nitsa.jpg)和[妮夏完整攻略](docs/preview_nte_nitsa_guide.jpg)。早期样图可查看 [长离](docs/preview_changli.jpg)、[菲比](docs/preview_phoebe.jpg)、[星见雅](docs/preview_zzz_miyabi.jpg)、[莱万汀](docs/preview_endfield_laevatain.jpg) 和 [娜娜莉](docs/preview_nte_nanally.jpg)。

<details>
<summary>点击展开 Help 帮助卡片效果预览</summary>
<p align="center">
  <img src="docs/preview_help.jpg" alt="Help 帮助卡片预览" width="680" />
</p>
</details>

---

## 项目结构

```text
astrbot_plugin_game_card/
├── core/                         # 核心层（严格零 AstrBot 依赖）
│   ├── paths.py                  # 分游戏持久化路径管理与旧版数据无损迁移
│   ├── models.py                 # 标准目录/就绪模型与 Layer C overrides 合并
│   ├── aliases.py                # 分游戏作用域外号归一化与跨游戏唯一检索
│   ├── catalog.py                # 目录姓名校验与 HTTP 查询缓存
│   ├── registry.py               # GameRegistry 与适配器自动发现
│   ├── renderer.py               # Jinja2 + Playwright Chromium 通用卡片渲染器
│   ├── atlas.py / atlas_view.py   # 图鉴筛选、增量索引和当前页渲染
│   ├── roster.py                  # 手动登记、别名消歧及会话隔离
│   ├── lineups.py / lineup_view.py # 本地攻略匹配和个人配队图
│   ├── choices.py                 # 按会话和发言人隔离的限时编号
│   ├── quick_card.py              # 速查摘要和图片缓存
│   ├── help_card.py              # Help 帮助卡片构建、SVG 降级与缓存哈希
│   ├── subscriptions.py          # 会话订阅持久化、批量/连写解析与推送状态机
│   ├── scheduler.py              # 两阶段零 Token 巡检调度器
│   ├── sync_result.py            # 核对单角色同步前后的产物
│   ├── storage.py                # 临时文件、文件锁与原子替换
│   ├── card_transaction.py       # 分游戏卡片提交与中断恢复
│   └── games/                    # 可插拔游戏适配器目录
│       ├── base.py               # BaseGameAdapter 抽象基类
│       ├── wuthering_waves/      # 鸣潮适配器与库街区解析器
│       ├── zzz/                  # 绝区零适配器与三层混合管线
│       ├── endfield/             # 明日方舟：终末地适配器与三层混合管线
│       └── nte/                  # 异环适配器与三层混合管线
├── templates/                    # 共享 base.html 与分游戏/Help 模板
├── assets/                       # 静态只读资产（logo.png、game_icons/、weapon_types/）
├── data/                         # 默认别名 aliases.json 和已核对的 guides/
├── tools/                        # 维护者用的原帖核对工具
├── docs/                         # 公开数据源实测规范与预览图
├── tests/                        # 离线单元测试、可选宿主联调与发布合规门禁
├── _conf_schema.json             # AstrBot WebUI 插件配置面板定义
├── main.py                       # AstrBot 插件入口
├── cli.py                        # 独立命令行入口
├── api_server.py                 # 轻量 HTTP 服务入口
├── sync_wiki.py                  # 旧版同步脚本兼容入口
├── logo.png                      # 插件市场标准 Logo
├── metadata.yaml
└── requirements.txt
```

---

## 方式一：AstrBot 用户安装与使用

### 1. 安装插件与依赖
1. 在 AstrBot 后台选择从 GitHub 安装，填写 `https://github.com/Kaga33/astrbot_plugin_game_card`。也可下载[正式版 ZIP](https://github.com/Kaga33/astrbot_plugin_game_card/releases/latest)，解压到 `data/plugins/` 后检查 `astrbot_plugin_game_card/main.py` 是否存在。
2. 确保运行环境中已安装运行时依赖与 Chromium 浏览器：
   ```bash
   python -m pip install -r requirements.txt
   python -m playwright install chromium
   ```
   > **提示**：若 AstrBot 运行环境未内置 Chromium，可在插件配置项 `sync_python_path` 或环境变量 `GAME_CARD_PYTHON`（兼容旧变量 `WW_CARD_PYTHON`）中指定已就绪 Playwright Chromium 的 Python 解释器路径；如需自定义持久化数据目录，可设置环境变量 `GAME_CARD_DATA_DIR`（兼容旧变量 `WW_CARD_DATA_DIR`）。

### 插件升级后，旧卡怎样更新

先看[更新日志](CHANGELOG.md)中的依赖变更。使用外部 Python 时，依赖和浏览器也要安装到该解释器环境。升级保留原数据目录。

直接发送 `/card 终末地 小刻` 或 `异环残虹一图流`。插件会分别检查资料和样式。即使 v2.5.0 已经重绘过卡片，旧资料缺项仍可识别。默认开启 `enable_on_demand_sync`，只要游戏已启用、公开目录能确认同名角色且同步空闲，插件就会先尝试补齐这一位，成功后在本次查询中发送新图。这个过程可能需要几十秒，同时查询同一张旧卡会共用一次同步。首次建卡期间重复查询可能提示正在同步。

若仅样式变化，插件会用原有资料和素材离线重绘一张图，既保留抓取时间，也不会补推历史角色。后续查询直接复用新图。

终末地和异环部分旧图可能把备用图记成了原图。下一次联网采集该角色时，插件会重新确认这些素材的来源，首次采集可能多下载几张图。离线查卡不会触发下载。

| 本地情况 | 处理方式 |
| --- | --- |
| 异环国服公告改期或延迟开服 | 首次探测发现后即保存，暂停相关旧卡查询和推送，保留已有卡片和待发进度。到达新时刻仍需核实官网棋盘。可等待下一轮巡检，或用 `python cli.py --game nte --probe` 复查，无需全量同步。 |
| 写卡时被强制终止 | 插件或 HTTP 服务启动、下次查卡或同步前会自动恢复。若提示恢复未完成，按下方说明保留文件。 |
| 只有 PNG、资料不可读或暂时无法渲染 | 有可用旧图时继续发送。AstrBot 渲染失败后冷却 5 分钟，下一次查询再尝试。请确保渲染解释器已按 `requirements.txt` 安装依赖及 Chromium，部分图鉴资源需要支持 AVIF 的 Pillow。 |
| 旧 JSON 仅有姓名、别名或条目编号 | 有旧图时继续复用，无法用索引重绘。缺图时按需核对目录并补齐同名角色。离线时可先保留索引，联网后再查该角色。 |
| 本地已有 JSON，缺少 PNG | 资料可用时用本地素材生成图片。缺少核心资料时按上述开关和目录检查补齐。 |
| 正在同步、目录无法确认或补齐失败 | 有可用旧图时先返回旧图。AstrBot 实际补齐失败后，同一角色等待 5 分钟再尝试。仅因同步繁忙而跳过时不计入冷却。成功采集但资料源仍缺项时，普通查卡在 4 小时内复用本次结果。 |
| 希望后台补齐，或已关闭按需同步 | `enable_auto_sync` 独立控制后台巡检。巡检可静默补齐查询发现的缺项，每款游戏每轮最多追加一位，计入既有上限。管理员也可执行 `/card sync nte fix` 等单游戏修缺命令。 |
| 确认角色资料错配 | 暂停发送错卡。启用 `enable_on_demand_sync` 且命中目录时尝试单角色校正。关闭按需同步不影响正常离线换版。 |

**中断后如何恢复**

每款游戏分别保存写入进度。更新中的 PNG、知识库 Markdown 和角色 JSON 在整组校验成功后才算提交。未确认的更新会退回原版本，首次建卡则移除本轮半成品。离线重绘同样保护原图和模板指纹。恢复中再次中断，下次仍可重试。

若提示恢复未完成，请保留对应游戏的 `cards/.card-transaction/`、`cards/`、`kb_docs/` 和 `chars/`，先检查磁盘空间及读写权限，修复后重试。若日志或备份损坏、文件被其他程序改写，请先备份该游戏目录，核对日志和文件后再处理，勿直接删除日志。此时插件会暂停读取该游戏的卡片。断电后的恢复依赖磁盘和文件系统实际保存的记录，重要资料仍建议定期备份。

独立 CLI 普通查询允许按需补齐，`--offline` 禁止联网，`--refresh` 仅重绘已有资料。HTTP API 默认离线，启动时指定 `--allow-online-sync` 后才会在线补齐，`refresh=1` 可单独重绘已有资料。

显式使用 CLI `--force` 查卡或 HTTP `sync=1` 时会先核对公开目录。目标不唯一、同步失败或目标文件未更新时会返回错误，原有可用缓存仍保留。普通查卡可在补齐失败时复用旧图。

### 异环新角色什么时候能查到

插件会核对[国服更新公告](https://yh.wanmei.com/news/gamebroad/index.html)中的新角色棋盘和北京时间。角色已开放、国际服攻略仍在预告时，优先使用可核实的中文档案。技能、觉醒、共鸣和材料有多少显示多少，缺少可靠加点顺序时只列技能说明。剧情登场或资料站提前建页不会单独触发收录。

国服攻略需要维护者先核对原帖、队伍和测算条件。插件同步单个角色时优先读随包攻略，未内置时尝试从本项目 GitHub 主分支读取同名 JSON，联网失败会复核已有缓存。详情见[攻略来源与复核步骤](docs/DATA_SOURCES.md#57-国服攻略补充)。

即使妮夏的首发公告已移出近期列表，新安装的插件也能使用单独核实的国服开放记录。查询 `/card 异环 妮夏` 时仍需获得同名档案并验证技能、觉醒和攻略。首次制卡需要联网。

从 v2.5.1 的妮夏档案升级到 v2.6.0 或后续版本时，重载插件并发送 `/card 异环 妮夏`。默认设置下，即使刚查过旧档案，也会尝试补齐这一位，无需全量 `/card sync`。觉醒百分比表示指定队伍每次只开启一个节点时相对零觉的模拟变化。弧盘百分比来自另一组配置，以专属弧盘为基准，不能把两列数字相加。

开启巡检后，新增角色会在观察期内继续检查，配装、技能优先级、四人编队和测算就绪后才进入订阅推送。首次建立基线的已有角色不会补推。关闭巡检也可按需查卡，资料仍有缺项时会在缓存期过后重试。

### 怎样订阅新角色推送

在希望收到卡片的群里发送 `/card subs`。确认对应游戏已启用、自动巡检和推送都已开启。群管理员可用 `/card sub 鸣潮` 订阅单款游戏，或用 `/card sub all` 订阅当前启用的全部游戏。私聊可直接订阅。只运行命令行工具或 HTTP 服务不会向聊天会话推送。

| 阶段 | 插件会做什么 |
| --- | --- |
| 首次巡检 | 记录现有角色，不发历史卡片。能核实的预告单独保留。缺少明确预告或后续开放证据的已有条目保持静默。 |
| 等待资料 | 默认每 4 小时巡检。明确的预告期间只核对目录等公开信息。预告解除或发现普通新角色后，前 14 天按轮复查。随后至第 90 天，目录没变化也会轮流复查，每位至少间隔 24 小时，每款游戏每轮最多追加一位。目录修订变化可提前复查。 |
| 攻略就绪 | 向首次分发时已订阅的会话发送卡片。已发送的群不重复推送，其他群失败后按群重试，每群含首次最多尝试 3 次。重试期间会重新检查卡片。 |
| 关闭或退订 | 关闭推送时跳过已就绪的卡片。重新开启、迟订或退订后重订均不补发该批历史卡片。 |

鸣潮多个预告同时出现时，每轮最多核对两份前瞻详情，其余角色会在后续巡检中轮流核对。网络故障或暂缺角标不会直接解除已确认的预告。对已核实并随插件收录的首期唤取排期，插件会等到计划时间后再检查攻略。实际发送还取决于巡检时间和攻略是否齐全。

`/card subs` 分别显示游戏的基线、预告和观察人数，以及本次订阅的已发送、待发送、已跳过和失败停止数量。已发送只表示插件调用发送接口时没有收到失败结果。旧版本缺少分群记录，不会推算历史发送数量。升级时保留原订阅和状态文件即可，无需清空数据或重新订阅。

### 浏览、筛选与选角

| 目标 | 发送指令 |
| --- | --- |
| 查已缓存的冰属性代理人 | `/card 图鉴 绝区零 冰` |
| 查公开目录里的六星干员 | `/card 图鉴 终末地 在线 6星` |
| 查本地热熔迅刀角色 | `/card 图鉴 鸣潮 热熔 迅刀` |
| 查看异环 S 级角色的文字名单 | `/card 图鉴 异环 S级 在线 文字` |
| 查本地尚未补齐的攻略 | `/card 图鉴 鸣潮 待补齐` |
| 翻页或重新查看 | `/card 下一页`、`/card 上一页`、`/card 刷新` 或在原指令末尾加 `第2页` |
| 看本页第 3 位的完整卡或本地速查 | `/card 选 3`、`/card 选 3 简` |

- 多个条件用空格分开，角色须同时满足所有条件。不同来源包含的字段不同，未知的职业、武器或稀有度不会参与对应筛选。首次打开时按页读取旧档案，后台每批整理 4 份，若有进度提示可稍后刷新。
- 默认不联网。加 `在线` 时须启用对应游戏与按需同步。目录与查名共享短时缓存，仅在需要图片时加载本页头像。目录超时会提示并展示本地资料，缺图以首字代替。浏览不会批量同步角色或触发订阅推送。
- **未收录**表示公开目录中存在、本地还没有卡片。选中后沿用正常的单角色查卡检查。已知预告只展示目录信息，延期核验中的角色不显示。缺少本地档案时请先查完整卡。
- 图鉴的编号在 2 分钟内有效，重名候选在 30 秒内有效。新列表覆盖旧编号，只对发出查询的用户和会话生效，重载后清空。请使用明确指令，单发数字不会触发。没有可靠发送者标识的平台请使用完整角色名。

### 用自己的角色查配队

第一次使用时先查询希望参考的角色攻略，如 `/card 异环 妮夏`。收到攻略后，在同一会话发送以下指令。

```text
/card 添加 异环 妮夏 达芙蒂尔 黑羽 伊洛伊
/card 我的配队 异环 妮夏 图片
```

| 目标 | 发送指令 |
| --- | --- |
| 按当前图鉴页的编号登记 | `/card 登记 1 3`，翻页后使用新页的编号 |
| 查看当前会话的登记 | `/card 我的角色` 或 `/card 我的角色 异环` |
| 看已登记角色中的本地冰属性代理人 | `/card 图鉴 绝区零 冰 已登记` |
| 查公开目录里尚未登记的 S 级角色 | `/card 图鉴 异环 在线 S级 未登记 文字` |
| 查看该游戏在本地可用的组合 | `/card 我的配队 异环` 或 `/card 我的配队 异环 第2页` |
| 只看妮夏攻略中的队伍 | `/card 我的配队 异环 妮夏` |
| 找两套角色齐全且互不重复的队伍 | `/card 双队 异环` 或 `/card 双队 异环 图片` |
| 移除部分登记 | `/card 删除 异环 黑羽 伊洛伊` |
| 清除本人在当前会话的登记 | `/card 清空角色 异环` 或 `/card 清空角色 全部` |

- **添加与删除**　一次可写 1 至 32 个名字，用空格、逗号或顿号分隔。支持全名和已配置的别名，遇到未识别或有歧义的名字时整批保持原样。添加会查本地名单、别名和近期浏览的公开目录。若提示未识别，可先打开对应游戏的在线图鉴再登记。已知预告和等待开放时间复核的角色暂不能加入。
- **个人图鉴**　`已登记` 和 `未登记` 按本人的名单过滤当前图鉴，可与属性、星级等条件同时使用。这类图片只读本地头像，不按登记结果向外部素材站发请求。只有添加 `在线` 时才会补充公开目录。已登记但尚无本地卡片的角色可用 `/card 我的角色` 查看。
- **匹配规则**　只登记了一款游戏时可以省略游戏名。未指定角色时，候选来自与已登记角色有交集的本地就绪攻略队伍。指定角色时，只查该角色攻略。完整队伍优先，按缺少的角色数从少到多列出，每页 6 套。相同阵容只计一次，短编队标为协同参考，双队只从已集齐的完整队伍中选择。漂泊者按登记的形态查缺，不能在两队里同时上场。邦布仅作推荐。结果不包含练度或强度测算。
- **文字与图片**　配队默认发文字。在指令末尾加 `图片` 可以看队员头像、定位和缺员标记。只读取已有的本地资料和头像。缺头像时保留角色名，图片不可用时自动改发文字。若攻略未就绪，请先用 `/card status 异环 妮夏` 查看缺项。
- **隐私**　角色库仅供 AstrBot 聊天指令使用，按会话和发言人分别保存。群友能看到群内发出的指令和回复，如需私密查询请在私聊中登记。插件不绑定游戏账号，不读取游戏库存，也不会自动登记查过的角色。缺少会话或发送者标识时不读写角色库。
- **数据位置**　插件数据目录的 `rosters/<摘要>.json` 保存游戏与角色名。文件名取自会话和发送者标识的摘要，文件内容未加密。删除最后一个角色会移除对应文件。损坏的文件会保留为 `.corrupt-*` 供管理员恢复，清空命令只处理当前有效记录。个人配队图和按登记状态筛选的图鉴由插件在内存中生成，不写入公共图片缓存。宿主和聊天平台仍可能保留消息记录。

### 2. 聊天指令速查（`/card` 与 `/一图流` 互通）

| 指令 / 口令 | 权限 | 说明 |
| :--- | :--- | :--- |
| `<游戏> <角色名> 一图流` | 所有人 | 自然语言查图，如 `鸣潮长离一图流`、`绝区零鲨鱼妹一图流`、`终末地42姐一图流`、`异环娜娜莉一图流` |
| `/card <游戏> <角色名>` | 所有人 | 按游戏精准查图（支持外号）；省略游戏前缀时仅全局唯一命中直出，重名时提示补充前缀 |
| `/card status 异环 妮夏` | 所有人 | 查本地攻略就绪状态、资料缺项及核验或采集日期，也支持 `/card 妮夏 状态` |
| `/card 妮夏 简` | 所有人 | 生成手机速查图，渲染不可用时返回文字；`/card 妮夏 文字` 直接看文字摘要 |
| `/card 长离 配装` | 所有人 | 后缀可换为 `配队` 或 `手法`，支持加游戏前缀 |
| `/card 配队 异环 妮夏 缺早雾` | 所有人 | 从已有队伍中过滤掉包含早雾的队伍；一次可排除一位，不自动拼接新队伍 |
| `/card help [text]` | 所有人 | 发送暗色工业风 Help 帮助长图；传入 `text` 输出纯文本帮助 |
| `/card games` | 所有人 | 查看当前支持的所有游戏、`game_id`、触发别名与本地已缓存卡片数 |
| `/card subs` | 所有人 | 查看当前会话已订阅游戏、巡检开关、预告与观察人数、本次订阅发送结果 |
| `/card sub [游戏列表 / all]` | 群管 / Bot管 / 私聊 | 订阅指定、多个（支持空格/逗号/连写如 `鸣潮绝区零`）或全部游戏的新角色自动推送 |
| `/card unsub [游戏 / all]` | 群管 / Bot管 / 私聊 | 退订指定游戏或清空当前会话的自动推送订阅 |
| `/card sync [游戏 / all] [force / fix]` | Bot 管理员 | 手动后台增量同步。`force` 强制重刷，`fix` 检查缺项和过期模板并联网修复 |
| `/一图流 <子指令或角色>` | 对应权限 | `/card` 指令组的中文别名，如 `/一图流 sub zzz`、`/一图流 终末地 佩丽卡` |
| `/更新鸣潮一图流 [force]` | Bot 管理员 | **向后兼容保留**：等价于 `/card sync wuthering_waves [force]` |

### 3. 插件配置项（`_conf_schema.json`）

| 配置键 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `enabled_games` | `list[string]` | `["wuthering_waves", "zzz", "endfield", "nte"]` | 全局启用的游戏 ID 列表（版本新增游戏时自动合入一次，手动禁用会保留） |
| `enable_auto_sync` | `bool` | `true` | 是否开启后台巡检及资料缺项的静默补齐。离线换版不依赖此项 |
| `sync_interval_minutes` | `int` | `240` | 自动巡检周期（分钟，最低限制 `30`） |
| `enable_push` | `bool` | `true` | 是否向已订阅会话自动推送新就绪角色一图流 |
| `default_games` | `list[string]` | `["wuthering_waves", "zzz", "endfield", "nte"]` | `/card sub` 不传参数时默认订阅的游戏列表（升级新增游戏自动对齐） |
| `push_readiness_required` | `bool` | `true` | 是否严格等待攻略核心字段齐备后再推送。关闭后仍不会推送仅有档案的待补角色或已确认错配的卡片 |
| `http_proxy` | `string` | `""` | 可选代理地址（访问海外结构化源时使用） |
| `enable_on_demand_sync` | `bool` | `true` | 本地缺卡、旧资料缺项或确认错配时，命中公开角色目录后是否按需联网同步这一位 |
| `sync_python_path` | `string` | `""` | 可选覆盖外部 Playwright Python 解释器路径 |

---

## 方式二：非 AstrBot 用户独立使用

### 1. 环境准备
```bash
git clone https://github.com/Kaga33/astrbot_plugin_game_card.git astrbot_plugin_game_card
cd astrbot_plugin_game_card
pip install -r requirements.txt
playwright install chromium
```

### 2. 命令行使用 (`cli.py`)
```bash
# 1) 阶段一纯 HTTP 轻量目录探测（不启动浏览器）
python cli.py --game all --probe
python cli.py --game endfield --probe

# 2) 按游戏同步数据与渲染卡片
python cli.py --game zzz --sync --limit 2
python cli.py --game endfield --sync --char 佩丽卡 莱万汀
python cli.py --game wuthering_waves --sync --render-only   # 仅离线重渲染本地 JSON
python cli.py --game endfield --sync --render-only --char 小刻   # 仅离线重绘单张

# 3) 单角色查图 / 按需生成（支持外号）
python cli.py 今汐
python cli.py 鲨鱼妹 --game zzz
python cli.py 42姐 --game endfield
python cli.py 娜娜莉 --game nte
python cli.py 光主 --refresh
python cli.py --list --game zzz

# 4) 导出与渲染 Help 帮助卡片
python cli.py --export-help-html help_preview.html
python cli.py --render-help-png
```

### 3. 轻量 HTTP 接口 (`api_server.py`)
基于 Python 标准库启动即可供 **NoneBot、Koishi、QQ/Discord 机器人或 Web 服务** 调用：

```bash
python api_server.py --host 127.0.0.1 --port 8765
# 如需在本地无缓存时自动联网抓取并渲染，可附加 --allow-online-sync（以及可选 --proxy）；
# 若绑定 0.0.0.0 对外监听，强烈建议配置 --token（或环境变量 GAME_CARD_API_TOKEN）鉴权
python api_server.py --host 0.0.0.0 --port 8765 --allow-online-sync --token <YOUR_TOKEN>
```

接口列表：
- `GET /games`：返回所有已注册游戏、别名与本地缓存数量统计
- `GET /health`：返回服务状态与各游戏缓存统计
- `GET /characters?game=zzz`：返回指定游戏（省略 `game` 默认 `wuthering_waves`）本地已同步角色与卡片列表
- `GET /card?game=zzz&name=星见雅`：直接返回 `image/png` 卡片（支持外号、`&refresh=1`、`&sync=1`；省略 `game` 默认 `wuthering_waves`）

开启在线同步后，同一角色的不同叫法共用 `--sync-cooldown`（默认 30 秒）。重复请求需要在线同步时可能返回 HTTP 429 和 `Retry-After`，读取现成图片不占用同步次数。服务进程按数据目录、游戏和代理合并并发探测，目录命中可复用 10 分钟，未命中可在目录获取满 60 秒后再次探测。后台巡检独立读取最新目录。异环角色因改期暂缓时查卡返回 HTTP 409，卡片事务暂时无法安全恢复时相关请求返回 HTTP 503。

启用鉴权后，建议用 `Authorization: Bearer <TOKEN>` 或 `X-API-Token` 请求头传递令牌，避免令牌出现在 URL 中。下面是本机未启用鉴权时的请求。

```bash
curl -o miyabi.png "http://127.0.0.1:8765/card?game=zzz&name=星见雅"
```

---

## 开源协议

- 本项目源代码与模板基于 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源。
- 仓库内附带的少量游戏衍生图标、预览图及运行期抓取的角色数据与文案不适用上述代码协议，其版权归原权利方所有。

## 免责声明

- 本项目采集的公开免登录资料来源于以下站点（详见 [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md)）：
  - **《鸣潮》**：库街区《鸣潮》官方 WIKI（`wiki.kurobbs.com`）、鸣潮 BWIKI
  - **《绝区零》**：米游社观测枢（`baike.mihoyo.com`）、HoYoWiki（`wiki.hoyolab.com`）、BWIKI 绝区零、`Prydwen.gg`
  - **《明日方舟：终末地》** 采用 BWIKI、[CEP](https://end.canmoe.com/zh-CN/wiki/characters)、[基质工具箱](https://endfield.ooo.run/zh/operators/kay)、[wiki.gg](https://endfield.wiki.gg/) 及 Prydwen。
  - **《异环》** 采用[国服公告](https://yh.wanmei.com/news/gamebroad/index.html)、[异环信息站](https://www.ntestation.com/妮夏)、[NTE DB](https://nte-db.pages.dev/zh-CN/characters/1036/)、[Everness](https://everness.info/zh-Hans/espers/1078)、BWIKI、GameKee 和 Prydwen。国服攻略引用的社区作者、视频与模拟工具见[来源说明](docs/DATA_SOURCES.md#57-国服攻略补充)及对应角色知识库。
- 相关游戏立绘、图标、角色名称及设定知识产权分别归 **库洛游戏（KURO GAMES）**、**米哈游（miHoYo / HoYoverse）**、**鹰角网络（Hypergryph）**、**完美世界 / Hotta Studio** 及各社区原作者所有。攻略数值与配队建议仅供参考，本项目仅限个人学习、技术研究与非商业交流使用，请勿用于高频恶意爬取或侵犯原版权方权益的用途，如有侵权请联系删除。
