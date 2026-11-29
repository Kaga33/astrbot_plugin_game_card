# 鸣潮角色一图流 (astrbot_plugin_ww_card)

基于 **库街区《鸣潮》官方 WIKI** 自动抓取与本地预渲染的全角色高清攻略一图流工具。  
采用 **「核心层 (`core/`) + 多入口 (`main.py` / `cli.py` / `api_server.py`)」** 架构，既可作为 **AstrBot** 插件一键安装使用，也支持 **独立命令行** 与 **轻量 HTTP API**（方便 NoneBot、Koishi、脚本或 Web 服务直接接入）。

---

## 功能特性

- **高清 2x 工业风长图**：固定 `900px` 逻辑宽度（`1800px` 导出），根据角色属性（热熔/衍射/湮灭/冷凝/导电/气动）自动切换主题强调色，包含关键共鸣链、武器推荐、技能加点、毕业面板、声骸配置、配队方案与养成材料。
- **全角色外号/多形态映射**：内置 `data/aliases.json`，支持常见简称与漂泊者多属性区分（如 `光主`、`暗主`、`风主`、`雷主` 等）。
- **增量同步与知识库导出**：支持从库街区 WIKI 自动发现全角色、增量跳过未更新词条，并同步清洗导出可供知识库使用的单角色 Markdown 文档（位于插件数据目录 `data/plugin_data/astrbot_plugin_ww_card/kb_docs/{角色名}.md`）。
- **零侵入多生态接入**：`core/` 核心层零 `astrbot` 依赖，AstrBot、CLI 与 HTTP 服务共享同一套抓取、映射与渲染逻辑。
- **规范数据目录隔离**：所有运行时生成数据（`chars/`、`cards/`、`kb_docs/`、`assets/`、`output/`）统一持久化至 `data/plugin_data/astrbot_plugin_ww_card`（AstrBot 插件模式通过 `StarTools.get_data_dir()` 获取；独立模式支持环境变量 `WW_CARD_DATA_DIR` 或 `--data-dir` 参数覆盖），插件源码目录仅保留只读代码、模板、武器图标与 `data/aliases.json`。

---

## 效果预览

> 实际生成效果示例（按角色属性自动切换主题强调色，完整输出分辨率为 `1800px` 宽 2x 高清 PNG）：

| 长离（热熔 · 迅刀） | 菲比（衍射 · 音感仪） |
| :---: | :---: |
| <img src="docs/preview_changli.jpg" alt="长离一图流预览" width="420" /> | <img src="docs/preview_phoebe.jpg" alt="菲比一图流预览" width="420" /> |

---

## 项目结构

```text
astrbot_plugin_ww_card/
├── core/                  # 核心层（零 AstrBot 依赖）
│   ├── paths.py           # 统一相对路径管理
│   ├── aliases.py         # 角色外号/形态归一化解析
│   ├── renderer.py        # Jinja2 + Playwright 高清卡片渲染
│   └── syncer.py          # 库街区 WIKI 爬取、数据清洗与同步逻辑
├── templates/
│   └── card.html          # 工业风一图流 HTML/CSS 模板
├── assets/
│   └── weapon_types/      # 5 种武器类型单色透明图标
├── data/
│   └── aliases.json       # 角色外号与多形态映射表
├── main.py                # AstrBot 插件入口
├── cli.py                 # 独立命令行入口（非 AstrBot 用户）
├── api_server.py          # 轻量 HTTP 服务入口（NoneBot / Koishi 等接入）
├── sync_wiki.py           # 同步脚本兼容入口（转发至 core.syncer）
├── metadata.yaml          # AstrBot 插件元数据
└── requirements.txt       # 纯净运行时依赖
```

---

## 方式一：AstrBot 用户安装与使用

### 1. 安装插件与依赖
1. 在 AstrBot 后台 **插件市场 / 从 GitHub 安装** 填写本仓库地址直接安装，或将仓库克隆至 `data/plugins/astrbot_plugin_ww_card`。
2. 确保运行环境中已安装依赖与 Chromium 浏览器（在插件目录下执行）：
   ```bash
   pip install -r requirements.txt
   playwright install chromium
   ```
   > **提示**：若 AstrBot 运行虚拟环境中未安装 Chromium，可设置环境变量 `WW_CARD_PYTHON=/path/to/python` 指向已就绪 Playwright Chromium 的 Python 解释器。

### 2. 日常使用指令
- **查询角色一图流**（普通用户）：发送包含 `鸣潮 <角色名或外号> 一图流` 的消息，例如：
  - `鸣潮今汐一图流`
  - `鸣潮光主一图流`
  - `鸣潮长离一图流`
- **后台增量同步**（管理员）：
  - `/更新鸣潮一图流`：后台异步执行增量同步，仅更新有变动或缺失的角色，不阻塞正常聊天。
  - `/更新鸣潮一图流 force`：强制全量重刷全部角色数据与卡片。

---

## 方式二：非 AstrBot 用户独立使用

### 1. 环境准备
```bash
git clone https://github.com/Kaga33/astrbot_plugin_ww_card.git astrbot_plugin_ww_card
cd astrbot_plugin_ww_card
pip install -r requirements.txt
playwright install chromium
```

### 2. 命令行使用 (`cli.py`)
```bash
# 1) 全量或测试同步角色数据与卡片
python cli.py --sync --limit 3        # 先试跑前 3 个角色
python cli.py --sync                  # 增量同步全部角色
python cli.py --sync --fix-missing    # 仅补抓策略页缺失的角色
python cli.py --sync --render-only    # 仅用本地 JSON 离线重渲染全部卡片

# 2) 单角色查图 / 按需生成（支持外号）
python cli.py 今汐                    # 若本地已有则直接返回路径；缺失时按需抓取渲染
python cli.py 光主 --refresh          # 基于本地 JSON 强制重新渲染卡片
python cli.py 长离 --offline          # 纯离线模式，仅使用本地已有数据

# 3) 查看本地已缓存的角色与卡片列表
python cli.py --list
```

### 3. 轻量 HTTP 接口 (`api_server.py`)
无需额外安装 FastAPI/Flask，基于 Python 标准库启动即可供 **NoneBot、Koishi、QQ/Discord 机器人或脚本** 调用：

```bash
# 默认仅读取/离线渲染本地数据，监听 127.0.0.1:8765
python api_server.py --host 127.0.0.1 --port 8765

# 如需在本地无缓存时自动联网抓取并渲染，可加上 --allow-online-sync
python api_server.py --host 0.0.0.0 --port 8765 --allow-online-sync
```

接口列表：
- `GET /card?name=今汐`：直接返回 `image/png` 角色一图流图片（支持外号；可选 `&refresh=1` 强制重渲染）
- `GET /characters`：返回 JSON 格式的本地已同步角色名、卡片列表与别名总数
- `GET /health`：返回服务状态与缓存统计

请求示例：
```bash
curl -o jinxi.png "http://127.0.0.1:8765/card?name=今汐"
```

---

## 开源协议

- 本项目源代码与模板基于 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源。
- 仓库内附带的少量游戏衍生图标、预览图及运行期抓取的角色数据与文案不适用上述代码协议，其版权归原权利方所有。

## 免责声明

- 本项目获取的角色档案、技能、武器、声骸、配队与攻略文案均来源于 **库街区《鸣潮》官方 WIKI**（`wiki.kurobbs.com`），武器类型图标来源于 **鸣潮 BWIKI**。
- 游戏相关立绘、图标、名称等知识产权归 **库洛游戏（KURO GAMES）** 及原作者所有，攻略内容仅供参考；相关游戏素材与数据仅限个人学习、技术研究与非商业交流使用，请勿用于高频恶意爬取或侵犯原版权方权益的用途，如有侵权请联系删除。
