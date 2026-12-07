<div align="center">
  <img src="logo.png" alt="astrbot_plugin_game_card Logo" width="128" />
  <h1>多游戏角色高清一图流 (astrbot_plugin_game_card)</h1>
  <p>支持 <b>《鸣潮》</b> · <b>《绝区零》</b> · <b>《明日方舟：终末地》</b> · <b>《异环》</b> 的插件化全角色高清一图流攻略工具</p>
  <p>三层零 LLM Token 混合管线 · 两阶段自动巡检 · 会话订阅就绪推送 · 暗色工业风 Help 卡片</p>
</div>

---

采用 **「零依赖核心层 (`core/`) + 可插拔游戏适配器 (`core/games/`) + 多入口 (`main.py` / `cli.py` / `api_server.py`)」** 架构：既可作为 **AstrBot** 插件一键安装、定时追更并向群聊自动推送新角色攻略，也可脱离 AstrBot 以 **独立 CLI** 或 **轻量 HTTP API** 运行，供 NoneBot、Koishi、脚本或 Web 服务直接调用。

---

## 支持游戏一览

| 游戏名称 | `game_id` | 常用触发别名 | 公开数据源（免登录 / 零 Token） | 卡片特色模块 |
| :--- | :--- | :--- | :--- | :--- |
| **鸣潮** | `wuthering_waves` | `鸣潮`、`mc`、`ww` | 库街区《鸣潮》官方 WIKI | 共鸣链 (6)、武器推荐、声骸套装 + COST (`43311`)、轮切配队 |
| **绝区零** | `zzz` | `绝区零`、`zzz`、`绝` | 米游社 OBC + HoYoWiki + BWIKI + Prydwen | 影画 (6)、音擎推荐、驱动盘 `4+2` & `4/5/6` 主词条、邦布协同 |
| **明日方舟：终末地** | `endfield` | `终末地`、`zmd`、`endfield` | BWIKI 终末地 + Prydwen Endfield | 干员潜能 (5)、武器与基质方向、装备 3 件套、4 人连携配队 |
| **异环** | `nte` | `异环`、`yh`、`nte`、`yihuan` | BWIKI 异环 + GameKee + Prydwen NTE | 自选觉醒 (6)、弧盘推荐、空幕卡带与驱动特化、4 人异能环合配队 |

> 新增游戏只需在 `core/games/<game_id>/` 下继承 `BaseGameAdapter` 实现适配器，系统会自动扫描发现并接入 `/card`、CLI 与 HTTP API。

---

## 功能特性

- **高清 2x 精密战术板长图**：统一 `900px` 逻辑宽度（`1800px` 导出），按角色属性自动切换主题强调色，完整呈现养成优先级、面板参考、装备套装、配队方案与材料清单。
- **三层零 LLM Token 混合管线**：
  - **Layer A（中文官方/社区图鉴）**：精准中文名、立绘、技能/材料/头像图标与自动双语词典构建；
  - **Layer B（结构化攻略）**：库街区专题 / Prydwen App Router RSC 载荷确定性词典映射（不调用任何付费大模型）；
  - **Layer C（本地手动覆盖 `overrides/`）**：支持仓库内置 `data/overrides/<game_id>/` 与运行期 `data_dir/overrides/<game_id>/` 热修正，优先级最高且永不被爬虫覆盖。
- **两阶段零 Token 自动巡检 & 就绪推送**：
  - **阶段一**：纯 HTTP 轻量探测各游戏目录，首次初始化静默建立基线（绝不向群聊补推历史老角色）；
  - **阶段二**：仅当发现新角色或已有角色更新时，按需调起单次 Playwright 抓取渲染；若新角色攻略尚未齐备则进入 `watching` 观察队列，待武器/套装/配队核心字段就绪后再向订阅会话节流推送。
- **暗色工业风 Help 帮助卡片**：`/card help` 动态读取 `metadata.yaml` 版本号，展示支持游戏矩阵、本地卡片统计、当前会话订阅状态与全量指令速查（支持缓存命中、`html_render` 降级与 `/card help text` 纯文本兜底）。
- **规范数据隔离与无损迁移**：所有持久化数据（`games/<game_id>/{chars,cards,kb_docs,assets}`、`subscriptions.json`、`push_state.json`、`config_state.json`、`help_cache/`、`overrides/`）统一存储于 `data/plugin_data/astrbot_plugin_game_card`，插件源码目录只保留代码与静态资源；支持从旧目录 `data/plugin_data/astrbot_plugin_ww_card` 及旧版鸣潮存量目录启动时自动无损迁移至新目录与 `games/wuthering_waves/`（亦可通过环境变量 `GAME_CARD_DATA_DIR` 自定义数据目录，兼容旧变量 `WW_CARD_DATA_DIR`）。

---

## 效果预览

> 实际渲染分辨率为 `1800px` 宽 2x 高清 PNG（下表为压缩预览图）：

| 鸣潮 · 长离（热熔） | 鸣潮 · 菲比（衍射） | 绝区零 · 星见雅（烈霜） | 终末地 · 莱万汀（灼热） | 异环 · 娜娜莉（灵系） |
| :---: | :---: | :---: | :---: | :---: |
| <img src="docs/preview_changli.jpg" alt="长离一图流预览" width="180" /> | <img src="docs/preview_phoebe.jpg" alt="菲比一图流预览" width="180" /> | <img src="docs/preview_zzz_miyabi.jpg" alt="星见雅一图流预览" width="180" /> | <img src="docs/preview_endfield_laevatain.jpg" alt="莱万汀一图流预览" width="180" /> | <img src="docs/preview_nte_nanally.jpg" alt="娜娜莉一图流预览" width="180" /> |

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
│   ├── registry.py               # GameRegistry 与适配器自动发现
│   ├── renderer.py               # Jinja2 + Playwright Chromium 通用卡片渲染器
│   ├── help_card.py              # Help 帮助卡片构建、SVG 降级与缓存哈希
│   ├── subscriptions.py          # 会话订阅持久化、批量/连写解析与推送状态机
│   ├── scheduler.py              # 两阶段零 Token 巡检调度器
│   └── games/                    # 可插拔游戏适配器目录
│       ├── base.py               # BaseGameAdapter 抽象基类
│       ├── wuthering_waves/      # 鸣潮适配器与库街区解析器
│       ├── zzz/                  # 绝区零适配器与三层混合管线
│       ├── endfield/             # 明日方舟：终末地适配器与三层混合管线
│       └── nte/                  # 异环适配器与三层混合管线
├── templates/                    # 共享 base.html 与分游戏/Help 模板
├── assets/                       # 静态只读资产（logo.png、weapon_types/）
├── data/                         # 内置默认别名与 overrides 目录
├── docs/                         # 公开数据源实测规范与预览图
├── tests/                        # 离线单元测试与发布合规门禁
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
1. 在 AstrBot 后台 **插件市场 / 从 GitHub 安装** 填写仓库地址直接安装，或克隆至 `data/plugins/astrbot_plugin_game_card`。
2. 确保运行环境中已安装运行时依赖与 Chromium 浏览器：
   ```bash
   pip install -r requirements.txt
   playwright install chromium
   ```
   > **提示**：若 AstrBot 运行环境未内置 Chromium，可在插件配置项 `sync_python_path` 或环境变量 `GAME_CARD_PYTHON`（兼容旧变量 `WW_CARD_PYTHON`）中指定已就绪 Playwright Chromium 的 Python 解释器路径；如需自定义持久化数据目录，可设置环境变量 `GAME_CARD_DATA_DIR`（兼容旧变量 `WW_CARD_DATA_DIR`）。

### 2. 聊天指令速查（`/card` 与 `/一图流` 互通）

| 指令 / 口令 | 权限 | 说明 |
| :--- | :--- | :--- |
| `<游戏> <角色名> 一图流` | 所有人 | 自然语言查图，如 `鸣潮长离一图流`、`绝区零鲨鱼妹一图流`、`终末地42姐一图流`、`异环娜娜莉一图流` |
| `/card <游戏> <角色名>` | 所有人 | 按游戏精准查图（支持外号）；省略游戏前缀时仅全局唯一命中直出，重名时提示补充前缀 |
| `/card help [text]` | 所有人 | 发送暗色工业风 Help 帮助长图；传入 `text` 输出纯文本帮助 |
| `/card games` | 所有人 | 查看当前支持的所有游戏、`game_id`、触发别名与本地已缓存卡片数 |
| `/card subs` | 所有人 | 查看当前会话已订阅游戏、自动巡检状态与各游戏基线/观察队列进度 |
| `/card sub [游戏列表 / all]` | 群管 / Bot管 / 私聊 | 订阅指定、多个（支持空格/逗号/连写如 `鸣潮绝区零`）或全部游戏的新角色自动推送 |
| `/card unsub [游戏 / all]` | 群管 / Bot管 / 私聊 | 退订指定游戏或清空当前会话的自动推送订阅 |
| `/card sync [游戏 / all] [force]` | Bot 管理员 | 手动触发指定或全部游戏后台增量同步（`force` 为强制重刷） |
| `/一图流 <子指令或角色>` | 对应权限 | `/card` 指令组的中文别名，如 `/一图流 sub zzz`、`/一图流 终末地 佩丽卡` |
| `/更新鸣潮一图流 [force]` | Bot 管理员 | **向后兼容保留**：等价于 `/card sync wuthering_waves [force]` |

### 3. 插件配置项（`_conf_schema.json`）

| 配置键 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `enabled_games` | `list[string]` | `["wuthering_waves", "zzz", "endfield", "nte"]` | 全局启用的游戏 ID 列表（版本新增游戏时自动合入一次，手动禁用会保留） |
| `enable_auto_sync` | `bool` | `true` | 是否开启后台两阶段零 Token 自动巡检 |
| `sync_interval_minutes` | `int` | `240` | 自动巡检周期（分钟，最低限制 `30`） |
| `enable_push` | `bool` | `true` | 是否向已订阅会话自动推送新就绪角色一图流 |
| `default_games` | `list[string]` | `["wuthering_waves", "zzz", "endfield", "nte"]` | `/card sub` 不传参数时默认订阅的游戏列表（升级新增游戏自动对齐） |
| `push_readiness_required` | `bool` | `true` | 是否严格等待攻略核心字段齐备后再推送 |
| `http_proxy` | `string` | `""` | 可选代理地址（访问海外结构化源时使用） |
| `enable_on_demand_sync` | `bool` | `true` | 本地未缓存但官方图鉴存在时是否自动按需联网同步并生成卡片 |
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

请求示例：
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
  - **《明日方舟：终末地》**：BWIKI 终末地（`wiki.biligame.com/zmd`）、`Prydwen.gg`
  - **《异环》**：BWIKI 异环（`wiki.biligame.com/yh`）、GameKee 异环、`Prydwen.gg`
- 相关游戏立绘、图标、角色名称及设定知识产权分别归 **库洛游戏（KURO GAMES）**、**米哈游（miHoYo / HoYoverse）**、**鹰角网络（Hypergryph）**、**完美世界 / Hotta Studio** 及各社区原作者所有。攻略数值与配队建议仅供参考，本项目仅限个人学习、技术研究与非商业交流使用，请勿用于高频恶意爬取或侵犯原版权方权益的用途，如有侵权请联系删除。
