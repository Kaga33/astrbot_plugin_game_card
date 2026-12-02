# 多游戏高清一图流演进规划 (`PLAN.md`)

> 本文档整理自多游戏扩展可行性评估、已确认的边界细节，以及对参考项目 [`Kaga33/astrbot_plugin_game_radar`](https://github.com/Kaga33/astrbot_plugin_game_radar) 设计规范的对齐梳理；全部架构与视觉改动均遵循 [AGENTS.md](./AGENTS.md) 中的开发约束。

---

## 1. 目标概览与已确认决策

### 1.1 核心需求目标

1. **多游戏扩展地基**：从仅支持《鸣潮》演进为插件化多游戏一图流架构，优先落地 **《鸣潮》**、**《绝区零》**、**《明日方舟：终末地》** 三款游戏，后续新增游戏只需新增适配器目录即可自动接入。
2. **无官方专题页的攻略拼装**：针对《绝区零》《终末地》缺少“库街区式官方全能攻略专题页”的现状，采用 **三层零 LLM Token 混合管线** 完成高质量中文攻略采集与渲染。
3. **零 Token 自动巡检更新**：以「纯 HTTP 轻量目录探测 + 按需启动 Playwright 单角色抓取渲染」取代全量人工手动更新，实现几乎零算力开销的新角色自动发现与同步。
4. **二次元风格项目头像/图标**：为项目设计并生成二次元风格头像/Logo，先出 **人物版** 与 **徽章版** 两版候选对比定稿，同时内置额度不足时的多服务生图降级预案。
5. **游戏订阅与就绪自动推送**：支持按会话（群聊/私聊）订阅指定或全部游戏，当新角色上线且核心养成攻略就绪后，自动推送高清一图流长图。
6. **Help 帮助卡片**：新增 `/card help`（及中文别名），动态渲染与角色卡片一脉相承的暗色工业风 Help 长图，展示当前支持游戏状态、订阅状态与全量指令速查。
7. **生态对齐**：在 `game_id`、适配器注册、订阅模型、`_conf_schema.json` 配置结构与 Help 卡片工程规范上对齐 `astrbot_plugin_game_radar`。

### 1.2 已确认边界决策（A1–A5）

| 决策项 | 已确认方案 | 落地约束 |
| :--- | :--- | :--- |
| **A1. 插件包名与兼容** | 已于多游戏落地后平滑更名为 `astrbot_plugin_game_card` | 升级新包名 `astrbot_plugin_game_card` 与新数据目录；自动从旧目录 `astrbot_plugin_ww_card` 及旧 `chars/`/`cards/` 无损迁移，并保留 `鸣潮 xx 一图流` 与 `/更新鸣潮一图流` 兼容 |
| **A2. 攻略数据策略** | **零 Token 混合管线**：国内官方/社区图鉴（中文基础数据+立绘） + Prydwen/GameKee 结构化攻略（中英词典映射） + 本地 `overrides/` 手动精校 | 不强制依赖任何付费 LLM API；图鉴层自动生成中英映射词典；手工 `overrides` 优先级最高且不被爬虫覆盖 |
| **A3. 巡检与推送时机** | **攻略就绪后推送**：巡检到新角色先静默入库（`watching`），等武器/套装/配队核心字段齐全（`ready`）后再自动推送完整一图流 | 首次初始化某游戏时执行 **基线静默（Baseline Seed）**，绝不向群聊补推历史老角色 |
| **A4. 订阅指令权限** | 仅管理员（Bot 管理员 / 群管理员）可操作订阅与退订（私聊本人放行），查看订阅列表、支持游戏与帮助卡片所有人可用 | `/card sync` 仅 Bot 管理员可用；查图与帮助向全体成员开放 |
| **A5. 项目 Logo 方案** | 人物版（二次元机能风看板娘头像）与徽章版（二次元科技徽章/卡片组合图标）各生成 1 张 `1024×1024` 对比后再定稿 | 定稿后落盘根目录 `logo.png` 与 `assets/logo.png`，嵌入 `README.md` 与 Help 卡片 |

### 1.3 参考 `Kaga33/astrbot_plugin_game_radar` 的复用清单

| 复用维度 | `game_radar` 既有实践 | 本项目演进适配 |
| :--- | :--- | :--- |
| **统一游戏 ID 与别名** | `wuthering_waves` (`鸣潮`/`mc`/`ww`)、`zzz` (`绝区零`/`zzz`/`绝`)、`endfield` (`终末地`/`zmd`/`endfield`) | 完全复用同一套 `game_id` 与常用简称，避免多插件混用时口令冲突 |
| **声明式适配器注册** | `BaseGameAdapter` + `discover_adapters()` 自动发现目录内适配器 | 从 `src/adapters/` 思想移植到 `core/games/`，新游零入侵注册 |
| **批量订阅解析与存储** | `parse_subscription_targets()` 支持连写/批量（如 `鸣潮 绝区零 终末地`）+ `SubscriptionStore` | 从“游戏+区服”简化为“游戏维度订阅”，复用会话 `unified_msg_origin` 持久化与校验风格 |
| **AstrBot 配置面板** | 根目录 `_conf_schema.json` 暴露启用开关、轮询间隔、推送开关与默认列表 | 新增 `_conf_schema.json`，控制 `enabled_games`、巡检周期、自动推送、代理等 |
| **命令组设计** | `@filter.command_group("radar")` 聚合 `games` / `sub` / `unsub` / `subs` / `refresh` / `help` | 提供 `@filter.command_group("card")`（及 `/一图流` 别名），保持一致的操作心智 |
| **Help 卡片工程机制** | Base64 内联 Logo 与图标 + 缺图首字 SVG 徽章降级 + 读取 `metadata.yaml` 版本号 + CLI 导出 HTML 预览 + 渲染失败纯文本兜底 | 复用该内联与降级机制，视觉皮肤切换为与现有角色长图一致的**暗色工业机能风** |

---

## 2. 支持游戏规划与三层零 Token 数据源架构

### 2.1 支持游戏清单（一期共 3 款）

| 状态 | 游戏名称 | `game_id` | 触发前缀 / 常用别名 | 主题色系维度 | 特有养成模块 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 已有重构 | **鸣潮** | `wuthering_waves` | 鸣潮, mc, ww | 6 属性色（衍射/湮灭/热熔/冷凝/导电/气动） | 共鸣链 (6)、声骸套装 + COST 分配 (`43311`) |
| 一期新增 | **绝区零** | `zzz` | 绝区零, zzz, 绝 | 5 属性色（物理/火/冰/电/以太 + 烈霜/玄墨归类映射） | 影画 (6)、音擎推荐、驱动盘 `4+2` 与 `4/5/6` 号位主词条、邦布推荐 |
| 一期新增 | **明日方舟：终末地** | `endfield` | 终末地, zmd, endfield | 4 元素/损伤或职业强调色（实测后锁定最终枚举） | 潜能 (5/6)、武器推荐、装备套装/基质词条、4 人连携配队 |

### 2.2 三层零 LLM Token 混合数据管线

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ Layer A：中文官方 / 社区图鉴层（100% 精准中文 + 高清立绘/图标 + 词典构建） │
│  · 鸣潮：库街区 WIKI (wiki.kurobbs.com/mc)                                │
│  · 绝区零：米游社观测枢 OBC 静态 CDN API（绳网情报站） + BWIKI ZZZ       │
│  · 终末地：BWIKI 终末地 MediaWiki API（结构化 {{干员}} + 高清资产）      │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ 输出：标准中文档案 + 高清资产 + 中英对照词典
                                ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Layer B：零 Token 结构化攻略层（核心配装 / 词条 / 技能优先级 / 配队）     │
│  1) 优先解析国内结构化社区攻略（库街区专题 / GameKee / BWIKI 攻略模块）  │
│  2) 补全/交叉验证海外高度结构化数据源 Prydwen.gg（Next.js App Router）： │
│     - https://www.prydwen.gg/zenless/characters/<slug>                  │
│     - https://www.prydwen.gg/arknights-endfield/characters/<slug>       │
│     - 利用 Layer A 自动提取的 `id / en_name -> zh_name` + 静态术语表翻译  │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ 合并标准字段 + 检测攻略就绪度
                                ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Layer C：本地与仓库手动覆盖层 (`overrides/<game_id>/<char>.json`)      │
│  · 仓库内置 `data/overrides/` 提供开箱即用精校补丁                        │
│  · 运行目录 `data_dir/overrides/` 供用户热修正，优先级最高，永不被爬虫覆盖│
└─────────────────────────────────────────────────────────────────────────┘
```

### 2.3 中英术语零 Token 映射设计（针对 Prydwen 等结构化源）

为杜绝机翻和 LLM Token 消耗，所有从 Prydwen App Router SSR / RSC 数据提取的攻略字段均走**确定性词典映射**：

1. **动态实体词典（自动生成，无需人工维护新角色）**：
   - 从 Layer A（米游社观测枢 / BWIKI）拉取的全量武器/音擎、驱动盘/装备套装、角色列表中，提取 `id` / `en_name` / `icon_hash` -> `官方中文名 + 本地图标`。
   - 新角色/新武器实装时，动态词典随目录探测同步自动扩充。
2. **静态游戏术语表（`core/games/<game_id>/i18n_terms.json`）**：
   - 仅包含有限固定的游戏枚举词汇（如属性名、职业/特性、技能槽位 `Basic Attack -> 普攻`、`CRIT Rate -> 暴击率`、`Anomaly Proficiency -> 异常精通`、`Energy Regen -> 能量自动回复` 等）。
   - 未命中字典的极少数长句备注可保留精简标签或交由 `overrides/` 覆盖，**不调用 LLM**。

### 2.4 数据源准入与实测规范（`docs/DATA_SOURCES.md`）

在编写 `zzz` 与 `endfield` 适配器代码前，须先完成公开免登录接口实测，并将以下内容固化至 `docs/DATA_SOURCES.md`：
- 列表探测 URL（用于 `probe_catalog()` 的轻量 HTTP JSON 接口，**禁止需账号 Cookie 才能拉取全量图鉴的接口**）。
- 单角色详情与图标/立绘 URL、所需 `Referer` / `User-Agent` 防盗链请求头。
- 目标网页 `__NEXT_DATA__` / MediaWiki JSON 关键路径与实测响应样本状态。
- 失败降级规则：单个数据源异常不得阻断其他源；仅当基础图鉴与所有攻略源均失败时才标记该角色同步失败。

---

## 3. 多游戏可扩展架构与目录规划

### 3.1 重构后目录树规划

```text
astrbot_plugin_game_card/
├── core/                         # 核心层（严格红线：严禁导入 astrbot）
│   ├── __init__.py
│   ├── paths.py                  # 动态路径解析（支持分游戏目录 + 旧版目录探测）
│   ├── models.py                 # 统一卡片数据模型 (UniversalCardModel / Meta / Readiness)
│   ├── aliases.py                # 多游戏作用域别名解析器（分游戏 aliases + 全局前缀识别）
│   ├── registry.py               # GameRegistry + discover_adapters() 自动发现
│   ├── renderer.py               # 通用 Jinja2 + Playwright 渲染器（字符卡 + Help 卡）
│   ├── help_card.py              # Help 卡片 HTML 构建与纯文本降级构建器
│   ├── subscriptions.py          # 订阅持久化、目标解析、推送状态机与基线种子
│   ├── scheduler.py              # 与 AstrBot 解耦的两阶段巡检协调器（CLI/Plugin 共用）
│   └── games/                    # 可插拔游戏适配器目录
│       ├── __init__.py
│       ├── base.py               # BaseGameAdapter 抽象基类
│       ├── wuthering_waves/      # 鸣潮适配器（从原 core/syncer.py 拆分迁移）
│       │   ├── __init__.py
│       │   ├── adapter.py        # WutheringWavesAdapter
│       │   ├── parser.py         # 库街区详情/专题页解析
│       │   └── aliases.json      # 鸣潮专属外号表（由原 data/aliases.json 迁入）
│       ├── zzz/                  # 绝区零适配器
│       │   ├── __init__.py
│       │   ├── adapter.py        # ZzzAdapter
│       │   ├── sources.py        # 米游社 OBC / BWIKI / Prydwen 采集与字典映射
│       │   ├── i18n_terms.json   # 绝区零固定术语对照表
│       │   └── aliases.json      # 绝区零外号表（雅/鲨鱼妹/星见雅等）
│       └── endfield/             # 明日方舟：终末地适配器
│           ├── __init__.py
│           ├── adapter.py        # EndfieldAdapter
│           ├── sources.py        # BWIKI / Prydwen 采集与字典映射
│           ├── i18n_terms.json   # 终末地固定术语对照表
│           └── aliases.json      # 终末地外号表（管理员/佩丽卡/莱万汀等）
├── templates/
│   ├── base.html                 # 共享暗色工业风 CSS 变量、边框角标、Hero 与材料底座
│   ├── card_ww.html              # 继承 base.html（严格保留 AGENTS.md 规定的鸣潮视觉规范）
│   ├── card_zzz.html             # 继承 base.html（音擎 + 驱动盘4+2/主词条 + 邦布 + 影画）
│   ├── card_endfield.html        # 继承 base.html（武器 + 装备套装/基质 + 潜能 + 4人连携）
│   ├── card.html                 # 兼容软桥接（转发至 card_ww.html，确保既有预览脚本不断）
│   └── help.html                 # 暗色工业风 Help 帮助卡片模板
├── assets/
│   ├── logo.png                  # 优化后的项目 Logo（供 Help 卡 Base64 内联）
│   ├── weapon_types/             # 鸣潮 5 种武器类型单色透明图标（保留）
│   └── game_icons/               # 各游戏小图标：{game_id}.png（缺图自动生成首字 SVG 徽章）
├── data/
│   ├── aliases.json              # 保留向后兼容索引或指向鸣潮默认别名
│   └── overrides/                # 仓库内置攻略精校覆盖目录
│       ├── wuthering_waves/
│       ├── zzz/
│       └── endfield/
├── docs/
│   └── DATA_SOURCES.md           # 各游戏实测公开接口清单与字段映射文档
├── tests/                        # 离线单元测试与回归验证（使用本地 fixtures，不撞网）
│   ├── test_registry_aliases.py
│   ├── test_subscriptions.py
│   ├── test_renderer_cards.py
│   └── test_adapters_offline.py
├── logo.png                      # 项目根目录 Logo（AstrBot 插件市场标准展示位置）
├── _conf_schema.json             # AstrBot WebUI 插件配置面板定义
├── main.py                       # AstrBot 插件入口（指令路由 + 定时后台巡检协程 + 推送）
├── cli.py                        # 独立 CLI 入口（新增 --game / --check-updates / --export-help-html）
├── api_server.py                 # 轻量 HTTP API（新增 /games、/card?game=zzz&name=星见雅）
├── sync_wiki.py                  # 兼容旧入口（默认转发至 wuthering_waves 同步）
├── metadata.yaml
├── requirements.txt
├── AGENTS.md
└── PLAN.md
```

### 3.2 `BaseGameAdapter` 核心接口契约

参考 `game_radar` 声明式属性 + 本项目同步渲染分离机制，在 `core/games/base.py` 定义：

```python
@dataclass(frozen=True)
class CatalogEntry:
    entry_id: str
    name: str
    update_at: str        # 版本/更新时间戳或内容指纹
    rarity: int = 5
    element: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

class BaseGameAdapter(ABC):
    game_id: ClassVar[str]                # e.g. "wuthering_waves" / "zzz" / "endfield"
    display_name: ClassVar[str]           # e.g. "鸣潮" / "绝区零" / "明日方舟：终末地"
    aliases: ClassVar[tuple[str, ...]]    # e.g. ("鸣潮", "mc", "ww")
    template_name: ClassVar[str]          # e.g. "card_ww.html"
    icon_filename: ClassVar[str]          # e.g. "wuthering_waves.png"
    default_theme_rgb: ClassVar[str]      # Help 卡片/列表默认游戏主题色

    @abstractmethod
    def probe_catalog(self, http_client, *, proxy: str | None = None) -> list[CatalogEntry]:
        """阶段一：纯 HTTP 轻量探测角色清单（严禁启动 Playwright，零 Token）。"""

    @abstractmethod
    def sync_character(
        self,
        entry: CatalogEntry,
        *,
        runtime_paths: GameRuntimePaths,
        playwright_context=None,
        playwright_page=None,
    ) -> tuple[dict[str, Any], str]:
        """阶段二：抓取/拼装单个角色的标准化 JSON 与 KB Markdown，并落盘所需局部资产。"""

    @abstractmethod
    def check_guide_readiness(self, char_json: dict[str, Any]) -> tuple[bool, list[str]]:
        """攻略就绪门控：返回 (是否就绪可推送, 缺失的核心字段列表)。"""
```

### 3.3 跨游戏卡片数据模型与模板差异映射

通用顶层结构保持一致（`meta`、`character`、`skills`、`graduation_stats`、`teams`、`materials`、`custom_sections`），差异化系统通过明确语义区块渲染，**绝不强行把音擎叫成武器、把驱动盘硬套成声骸**：

| 区块 | 鸣潮 (`card_ww.html`) | 绝区零 (`card_zzz.html`) | 终末地 (`card_endfield.html`) |
| :--- | :--- | :--- | :--- |
| **Hero 徽章区** | **严格保留**：星级 + 属性 + 武器类型（无 `damage_type`） | 星级 (`S`/`A`) + 属性（电/火/冰/以太/物理） + 特性（强攻/击破/异常/支援/防护） | 星级 (`6★`/`5★`/`4★`) + 属性/伤害类型 + 职业/武器类型 |
| **命座/突破模块** | 共鸣链 1~6（深底圆圈亮显反色） | 影画 1~6（关键推荐影画高亮） | 潜能 1~5（关键潜能高亮） |
| **核心装备模块** | 首推武器 + 替代武器 (Lv.90 面板) | 推荐音擎（S 级专武 + A 级替代 + 副属性） | 推荐武器（星级 + 主副词条 + 适配说明） |
| **圣遗物/套装模块** | 声骸套装 + COST 分配 (`43311`) + 主声骸 | 驱动盘 **4 件套 + 2 件套**搭配 + `4/5/6` 号位主词条 + 副词条 | 装备套装（穿戴位/套装效果） + 毕业词条/基质方向 |
| **特色协同模块** | —（保留现有紧凑布局） | **推荐邦布**（S/A 级邦布图标 + 触发阵营/属性条件） | **连携/战术要点**（连携技触发条件与核心输出轴） |
| **配队方案** | 3 人编队 + 轮切循环轴 | 3 人配队（主C + 击破/异常 + 支援）+ 邦布标注 | 4 人小队配队 + 技能连携顺序 |

> **鸣潮视觉零回退保证**：`templates/base.html` 抽离通用网格背景、角标框与材料列表，而 `card_ww.html` 中的 Hero 徽章规则、属性无实心圆底微光晕样式、武器标签冷灰样式与共鸣链/技能图标反色处理保持 100% 与当前 `templates/card.html` 一致，拆分前先用 `长离`、`菲比` 做像素/结构回归对比。

### 3.4 分游戏持久化路径与旧数据无损迁移 (`core/paths.py`)

为满足 `AGENTS.md` 数据目录隔离要求，并兼容现有用户的本地存量数据：

1. **新持久化目录结构**（全部位于 `StarTools.get_data_dir("astrbot_plugin_game_card")` 下，启动时自动无损迁移旧目录 `astrbot_plugin_ww_card`）：
   ```text
   data/plugin_data/astrbot_plugin_game_card/
   ├── subscriptions.json             # 全局会话订阅配置
   ├── push_state.json                # 巡检基线、watching 队列与已推送防重记录
   ├── catalog_cache.json             # 轻量探测摘要缓存
   ├── overrides/                     # 用户自定义攻略覆盖 JSON（<game_id>/<char>.json）
   ├── help_cache/                    # 按状态哈希缓存的 help 卡片 PNG
   ├── output/                        # 临时渲染HTML过渡目录
   └── games/
       ├── wuthering_waves/{chars,cards,kb_docs,assets}/
       ├── zzz/{chars,cards,kb_docs,assets}/
       └── endfield/{chars,cards,kb_docs,assets}/
   ```
2. **旧版数据自动无损迁移**：
   - 插件或 CLI 启动解析路径时，若检测到根目录存在旧版 `chars/`、`cards/`、`kb_docs/`、`assets/` 而 `games/wuthering_waves/` 尚不存在，自动执行一次性幂等迁移（`shutil.move` 或安全复制校验后切换，并写入 `.migrated_v2` 标记）。
   - 同时保留 `chars/<name>.json` 中已有 `assets/chars/...` 相对路径的兼容解析（`rewrite_paths_for_render()` 同时回退检查 `game_paths.data_dir` 与根 `data_dir`），确保迁移后旧 JSON 无需重爬即可直接离线重渲染。

---

## 4. 零 Token 自动巡检、订阅管理与就绪推送设计

### 4.1 两阶段零 Token 巡检与就绪推送状态机

```text
[定时触发 (每 N 小时) / 管理员指令]
        │
        ▼
[阶段 1：纯 HTTP 目录探测]  ←── 零 Playwright、零 LLM Token
  for game in enabled_games:
      entries = adapter.probe_catalog()
      diff = compare(entries, push_state[game])
        │
        ├─ 首次运行该游戏 (未初始化基线)：
        │     将当前全部目录条目写入 baseline_seeded（已有角色标记 seeded，不推送）
        │
        ├─ 无新增 & 无 watching 条目 & 无 update_at 变动：
        │     直接结束本轮（耗时 < 2s，内存零增长）
        │
        └─ 发现「新角色」或「处于 watching 状态待复检」或「update_at 变更」：
              ▼
       [阶段 2：按需启动 Playwright]（仅处理增量目标列表）
         sync_character() -> 生成 JSON + KB Markdown + 应用 overrides
              │
              ▼
         check_guide_readiness(char_json)
              ├─ False（例如新角色刚建词条，缺武器/套装/配队）:
              │     状态设为 watching（下次巡检自动复检，最多观察 14 天；不推送残缺卡）
              │
              └─ True（核心养成字段就绪）:
                    渲染高清 PNG -> 状态流转至 ready ->
                    向所有订阅了该 game_id 的 umo 发送「新角色一图流 + 简报」->
                    记录至 pushed_ids，防止重复发送
```

### 4.2 攻略就绪门控规则 (`check_guide_readiness`)

- **鸣潮 (`wuthering_waves`)**：`weapons.items` 非空 **且** `echoes.sets` 或 `echoes.main_echo.name` 非空 **且** (`teams.items` 非空 或 `teams.general_note` 非空)。
- **绝区零 (`zzz`)**：推荐音擎至少 1 件 **且** 驱动盘 `4件套/主词条` 非空 **且** 至少 1 套配队方案。
- **终末地 (`endfield`)**：推荐武器至少 1 件 **且** 装备套装/词条非空 **且** 至少 1 套配队方案。
- **边界保护**：若用户手动通过查询指令查一个处于 `watching` 状态的新角色，仍允许展示「基础档案版卡片（标明攻略收集中）」；但**自动群推送严格等待 `ready`**（可通过配置 `push_readiness_required` 开关调整）。

### 4.3 订阅持久化与权限控制

1. **存储结构 (`subscriptions.json`)**：
   ```json
   {
     "version": 1,
     "sessions": {
       "aiocqhttp:GroupMessage:123456789": {
         "games": ["wuthering_waves", "zzz"],
         "updated_at": "2026-12-02T17:30:00+08:00",
         "updated_by": "10001"
       }
     }
   }
   ```
2. **权限矩阵（对齐决策 A4）**：

| 操作 / 指令 | 私聊（本人） | 群聊（普通成员） | 群聊（群管理员 / 群主） | Bot 管理员 |
| :--- | :---: | :---: | :---: | :---: |
| 查一图流（自然语言 / `/card <游戏> <角色>`） | 允许 | 允许 | 允许 | 允许 |
| `/card help`、`/card games`、`/card subs` | 允许 | 允许 | 允许 | 允许 |
| `/card sub`、`/card unsub` | 允许 | **拒绝**（提示需群管或 Bot 管理员） | **允许** | **允许** |
| `/card sync`、`/更新鸣潮一图流` | 拒绝（非 Bot 管理） | 拒绝 | 拒绝 | **允许** |

> 实现细节：AstrBot 中可检测 `event.is_admin()`（Bot 管理员）与群事件发送者角色（`sender` role 为 `admin`/`owner`，或私聊场景 `event.is_private_chat()`），非管理员在群聊执行 `sub`/`unsub` 时给出清晰提示。

3. **推送防炸群与发送节流**：
   - 单轮单游戏单会话若同时有 2 个以上新角色就绪（如大版本双 UP），合并或按 1.5s 间隔发送图片，避免触发平台风控。
   - 推送失败（如机器人已退群、会话失效）仅记录警告，不中断后续会话推送。

### 4.4 插件配置面板 (`_conf_schema.json`)

| 配置键 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `enabled_games` | `list[string]` | `["wuthering_waves", "zzz", "endfield"]` | 全局启用的游戏 ID 列表 |
| `enable_auto_sync` | `bool` | `true` | 是否开启后台零 Token 自动巡检 |
| `sync_interval_minutes` | `int` | `240` | 自动巡检间隔（分钟，最低限制 `30`） |
| `enable_push` | `bool` | `true` | 是否向已订阅会话自动推送新就绪角色的一图流 |
| `default_games` | `list[string]` | `["wuthering_waves", "zzz", "endfield"]` | `/card sub` 不传参数时默认订阅的游戏列表 |
| `push_readiness_required` | `bool` | `true` | 是否严格要求攻略就绪后再自动推送（建议保持 `true`） |
| `http_proxy` | `string` | `""` | 可选代理地址（访问海外数据源如 Prydwen / Hakush 时使用） |
| `sync_python_path` | `string` | `""` | 可选：覆盖外部 Playwright Python 路径（等价于 `GAME_CARD_PYTHON`，兼容 `WW_CARD_PYTHON`） |

---

## 5. 交互指令、Help 帮助卡片与多入口兼容

### 5.1 聊天指令体系（AstrBot）

1. **自然语言查图（保留原有顺手口令 + 多游戏自然扩展）**：
   - 正则匹配：`^(?:鸣潮|mc|ww|绝区零|zzz|终末地|zmd)\s*的?\s*<角色名或外号>\s*的?\s*一图流$`（兼容句中触发并沿用 `CHAT_NOISE_WORDS` 防误触过滤）。
   - 示例：`鸣潮长离一图流`、`绝区零星见雅一图流`、`zzz雅一图流`、`终末地莱万汀一图流`。
   - 命中全局唯一别名时，支持可选简写如 `/card <角色名>`（若多游戏重名如「管理员」等，优先提示区分游戏前缀或按所属游戏匹配）。

2. **统一指令组 `@filter.command_group("card")`（同步支持中文别名 `/一图流`）**：

| 指令 | 权限 | 功能说明 |
| :--- | :--- | :--- |
| `/card <游戏> <角色名>` | 所有人 | 按指定游戏查询角色一图流（支持外号） |
| `/card help [text]` | 所有人 | 渲染并发送 Help 图文卡片；传入 `text` 输出纯文本帮助 |
| `/card games` | 所有人 | 查看当前支持的所有游戏、别名及本地缓存角色统计 |
| `/card subs` | 所有人 | 查看当前会话已订阅的游戏及自动巡检/推送状态 |
| `/card sub [游戏1 游戏2 / all]` | 群管 / Bot 管 / 私聊 | 订阅一个、多个或全部支持游戏的新角色自动推送 |
| `/card unsub [游戏1 游戏2 / all]` | 群管 / Bot 管 / 私聊 | 退订指定游戏或清空当前会话订阅 |
| `/card sync [游戏 / all] [force]` | Bot 管理员 | 手动触发后台增量同步或强制全量重刷（不阻塞聊天） |
| `/更新鸣潮一图流 [force]` | Bot 管理员 | **向后兼容保留**：等价于 `/card sync wuthering_waves [force]` |

### 5.2 Help 帮助卡片设计 (`templates/help.html` + `core/help_card.py`)

沿用项目既有**暗色工业机能风**视觉语言（`#090b10` 深邃底色、网格纹理、科技角标边框、高对比度微光强调条），宽度固定 `900px`（`2x` 导出，`1800px` 高清）：

1. **Header 头部区**：
   - 左侧展示 Base64 内联的项目二次元 Logo (`assets/logo.png`)。
   - 标题 + 动态读取 `metadata.yaml` 版本号徽章（如 `v2.0.0`）+ 核心定位标语（“多游戏角色高清攻略一图流 & 新角色自动追更”）。
2. **Games 支持游戏矩阵区**：
   - 为每款游戏渲染独立卡片块：游戏小图标（`assets/game_icons/{game_id}.png`，缺失时自动生成首字渐变 SVG 徽章）、游戏名 + `game_id`、常用触发别名胶囊标签、本地已缓存角色数、**当前会话是否已订阅**的高亮状态徽章（`已订阅推送` / `未订阅`）。
3. **Commands 指令速查区**：
   - 分三栏分组展示：`查图指令`、`订阅与状态`、`管理与同步`，含典型用法示例与权限标注。
4. **Footer 底部信息区**：
   - 声明数据源（库街区 / Hakush / 森空岛 / BWIKI / Prydwen）、零 Token 自动巡检状态与仓库地址 `Kaga33/astrbot_plugin_game_card`。
5. **三层渲染与缓存策略**：
   - **缓存命中**：依据 `(version, sorted(game_stats), sorted(session_subs), help_template_hash)` 生成缓存键存放于 `data_dir/help_cache/`，同一状态重复调用 `/card help` 毫秒级直出。
   - **渲染降级链**：优先使用内置 Playwright Chromium 渲染（与 `core/renderer.py` 共用流程，独立环境亦可用） -> 若失败尝试 AstrBot `self.html_render` -> 最终兜底输出 `build_help_text()` 纯文本，确保绝不报错静默。

### 5.3 独立 CLI 与 HTTP API 同步扩展

- **`cli.py`**：
  - `python cli.py 星见雅 --game zzz` / `python cli.py --game zzz --sync --limit 3`
  - `python cli.py --game all --probe`（仅跑阶段一 HTTP 探测，查看新角色与待同步队列）
  - `python cli.py --export-help-html help_preview.html`（离线导出 Help HTML 供浏览器直览调试）
- **`api_server.py`**：
  - `GET /games`：返回已注册游戏、别名与本地缓存数
  - `GET /card?game=zzz&name=星见雅`（省略 `game` 时默认 `wuthering_waves` 以保证既有外部调用方完全兼容）
  - `GET /characters?game=zzz`、`GET /health`

---

## 6. 品牌视觉资产规划（二次元头像/图标）

### 6.1 双方案候选设计规范（已确认先对比再定稿）

| 方案 | 视觉定位与构图要求 | 规格与存放路径 |
| :--- | :--- | :--- |
| **方案 A：人物版（二次元机能风看板娘头像）** | 1:1 居中半身像，暗夜机能风二次元少女（银灰/深蓝短发或挑染、科技感战术耳机与数据目镜），身旁悬浮半透明全息角色攻略卡片投影（金色/青色微光数据流），暗黑深蓝网格底色，高饱和强调光效，无文字水印 | `1024×1024` PNG 候选图（确认后转存根目录 `logo.png` + `assets/logo.png`） |
| **方案 B：徽章版（二次元科技卡片组合图标）** | 1:1 扁平略带微立体质感的游戏徽章 Logo，深邃暗夜蓝六边形/圆角矩形底座，中心为三层交错发光的全息攻略卡片与星辉准星符号，融合金属斜切角与青金科技霓虹描边，无人物、无文字 | `1024×1024` PNG 候选图（对比后择一或复用为备用图） |

### 6.2 生图执行与降级备选方案

1. **首选方案**：使用当前工作区内置的 `image-generator` 工具分别生成方案 A 与方案 B 候选图，放置于临时预览位置供对比挑选（避免未定稿文件污染源码）。
2. **额度不足降级方案（备选链路）**：
   - **备选 1（国内免费额度 API）**：SiliconFlow 免费开源模型（如 `black-forest-labs/FLUX.1-schnell` / `Kwai-Kolors/Kolors`）或魔搭社区 ModelScope API；
   - **备选 2（免 Key 轻量生图）**：Pollinations.ai HTTP 生图端点（带固定 Seed 与 anime prompt）；
   - **备选 3（代码程序化兜底）**：基于 HTML/SVG + Playwright 2x 渲染高精矢量徽章（保障无外网生图额度时方案 B 仍可 100% 离线高质量产出）。
3. **游戏小图标 (`assets/game_icons/`)**：
   - 为 `wuthering_waves.png`、`zzz.png`、`endfield.png` 统一裁切压缩至 `128×128` 轻量化 PNG；若未来新增游戏暂未放入图标文件，`core/help_card.py` 自动根据 `game_id` 哈希色板生成高颜值矢量首字 SVG 徽章，保证零破图。

---

## 7. 分阶段实施路线图（Phase 0 ~ Phase 6）

### Phase 0：数据源实测与品牌 Logo 选型
- [x] 使用 `image-generator`（或备选生图链）生成 **人物版** 与 **徽章版** 两版二次元 Logo 候选图，用户确认后正式落盘 `logo.png`、`assets/logo.png` 并补充 3 款游戏小图标 `assets/game_icons/*.png`（已选定方案 B 并落盘 `logo.png` 与 `assets/logo.png`；各游戏小图标随 Phase 2/3/5 补齐）。
- [x] 实测《绝区零》（米游社观测枢 OBC / BWIKI / Prydwen SSR）与《明日方舟：终末地》（BWIKI MediaWiki / Prydwen `/arknights-endfield/`）免登录接口连通性与数据结构（已记录 `Hakush` TLS EOF 与 `skland` 401 淘汰项）。
- [x] 编写数据源文档 `docs/DATA_SOURCES.md`，锁定可用端点、请求头与字段映射表。
- **验收标准**：Logo 选型定稿；实测脚本可零 Token 获取 ZZZ 与终末地各 1 名样本角色的 JSON 原始数据。

### Phase 1：多游戏地基、路径隔离与鸣潮零回退迁移
- [x] 新建 `core/models.py`、`core/games/base.py`、`core/registry.py`（实现 `discover_adapters()`）。
- [x] 升级 `core/paths.py` 支持 `games/<game_id>/` 分游戏目录与老版本 `chars/`/`cards/` 自动无损迁移。
- [x] 升级 `core/aliases.py` 支持分游戏作用域外号表加载与跨游戏模糊匹配。
- [x] 将原 `core/syncer.py` 拆迁至 `core/games/wuthering_waves/`，实现 `WutheringWavesAdapter`（含 `probe_catalog` 与 `check_guide_readiness`）。
- [x] 将 `templates/card.html` 通用底座抽离至 `templates/base.html` 与 `templates/card_ww.html`，保留 `card.html` 兼容层。
- [x] 扩展 `core/renderer.py` 支持动态按 `adapter.template_name` 渲染。
- **验收标准**：
  - `python cli.py 长离 --refresh` 与 `python cli.py --sync --render-only --char 长离 菲比` 产出卡片与现网版本视觉、徽章、配色完全一致；
  - 确认 `core/`、`cli.py`、`api_server.py`、`sync_wiki.py` 全文无 `astrbot` 导入。

### Phase 2：接入《绝区零》(`zzz`) 与零 Token 混合管线
- [x] 构建 `core/games/zzz/i18n_terms.json` 与 `aliases.json`。
- [x] 实现 `core/games/zzz/sources.py`（Layer A 中文档案/立绘/音擎/驱动盘字典构建 + Layer B Prydwen/BWIKI 结构化配装拼装 + Layer C `overrides/zzz/` 合并）。
- [x] 实现 `ZzzAdapter`（`probe_catalog`、`sync_character`、`check_guide_readiness`）。
- [x] 新增 `templates/card_zzz.html`（含影画 1~6、音擎、驱动盘 4+2 与 4/5/6 号位主词条、邦布推荐）。
- **验收标准**：
  - 离线 fixtures 单元测试通过；
  - 实测 `python cli.py --game zzz --sync --limit 2` 成功输出高画质 `1800px` 宽绝区零一图流 PNG 与 `kb_docs/*.md`。

### Phase 3：接入《明日方舟：终末地》(`endfield`)
- [x] 构建 `core/games/endfield/i18n_terms.json` 与 `aliases.json`。
- [x] 实现 `core/games/endfield/sources.py`（Layer A 森空岛/BWIKI 干员基础资料与立绘 + Layer B Prydwen/BWIKI 结构化武器/装备/连携配队 + Layer C `overrides/endfield/`）。
- [x] 实现 `EndfieldAdapter`（含新游早期字段容错与就绪门控）。
- [x] 新增 `templates/card_endfield.html`（潜能、武器、装备套装/基质词条、4 人连携配队）。
- **验收标准**：
  - 离线 fixtures 单元测试通过；
  - 实测 `python cli.py --game endfield --sync --limit 2` 成功渲染终末地干员一图流 PNG 与 `kb_docs/*.md`。

### Phase 4：零 Token 自动巡检、订阅系统与就绪推送
- [x] 实现 `core/subscriptions.py`（`SubscriptionStore`、`parse_subscription_targets()`、`PushStateStore` 的 `baseline_seeded` / `watching` / `ready` / `pushed` 状态流转）。
- [x] 实现 `core/scheduler.py`（阶段一纯 HTTP 巡检 + 阶段二按需 Playwright 增量同步 + 就绪检查）。
- [x] 新增 `_conf_schema.json`，在 `main.py` 集成后台异步巡检协程、群管/Bot 管权限校验与新角色一图流自动推送。
- **验收标准**：
  - 单测全覆盖：首次基线静默不刷屏、`watching` 未就绪不推送、补全就绪后触发推送且不重复推送、非管理员群内 `sub`/`unsub` 被拦截。

### Phase 5：Help 帮助卡片、统一指令组与 CLI/API 扩展
- [x] 实现 `templates/help.html` 与 `core/help_card.py`（暗色工业风卡片、Base64 内联 Logo 与游戏图标、缺图 SVG 降级、纯文本兜底、缓存哈希机制）。
- [x] 在 `main.py` 落地 `@filter.command_group("card")`（含 `/一图流` 别名与旧指令兼容）及自然语言多游戏正则查图。
- [x] 扩展 `cli.py`（`--game`、`--probe`、`--export-help-html`）与 `api_server.py`（`/games`、`?game=`）。
- **验收标准**：
  - `python cli.py --export-help-html output/help_preview.html` 浏览器视觉检查排版无遮挡、字号清晰、图标完整；
  - AstrBot 沙盒实测 `/card help` 发送图片正常，`/card help text` 返回文本正常。

### Phase 6：全量测试、文档更新与发布准备
- [x] 完善 `tests/` 下全部离线单元测试并执行全量通过。
- [x] 更新 `README.md`（展示新 Logo、多游戏效果预览、新指令文档、CLI/HTTP 多游戏用法与免责声明扩展）。
- [x] 发布前按 `AGENTS.md` 清单自查：
  - 递增 `metadata.yaml` 版本号（如 `v2.0.0`）并更新描述与标签；
  - 排查全库无写死本机绝对路径、Cookie、Token、API Key 或个人 ID 泄露；
  - `requirements.txt` 不包含 `astrbot`。

---

## 8. 风险、边界条件与应对清单

| 风险项 | 潜在影响 | 应对与兜底策略 |
| :--- | :--- | :--- |
| **海外源（Hakush / Prydwen）国内服务器直连不稳定** | `probe_catalog` 或详情抓取超时 | 支持 `_conf_schema.json` 配置 `http_proxy`；优先并行/回退国内镜像源（米游社 / BWIKI / 森空岛），单源失败不阻断整体流程。 |
| **新角色刚上线时各站攻略尚未产出** | 自动推送空白或残缺卡片影响群聊体验 | 强制启用 `check_guide_readiness` 门控：未齐备前保持 `watching` 不推送，待攻略就绪后再推；并可随时用 `overrides/` 热补丁秒推。 |
| **不同游戏角色重名（如《终末地》与其它作品的常见代号）** | 未指定游戏前缀时查图错乱 | 别名解析严格分游戏作用域隔离；带游戏前缀口令精确路由至对应 `game_id`；不带前缀仅在全局唯一命中时直出，重名则提示补充游戏名。 |
| **多游戏后台同步导致 Playwright 内存暴涨** | 影响宿主 AstrBot 稳定性 | 严格两阶段架构：阶段一全走轻量 HTTP（`urllib`/`httpx`），仅在存在待处理角色时按需启动单实例 Playwright，完成后立即 `close()` 并通过 `asyncio.Lock` 防止并发冲突。 |
| **旧版鸣潮用户升级插件后本地数据丢失或需全量重爬** | 几小时重爬耗时、原卡片不可用 | 实现幂等启动迁移 + `rewrite_paths_for_render()` 双路径回退；现有 `chars/` 与 `cards/` 直接复用，无需重新联网抓取。 |
| **核心层误引入 `astrbot` 依赖** | `cli.py` / `api_server.py` / 单测崩溃 | `core/` 严禁 `import astrbot`，通过独立无 `astrbot` 环境的单元测试和 CI 检查作为硬性门禁。 |
