# 项目永久开发规范（AGENTS.md）

鸣潮全角色高清一图流插件 / 独立工具（数据源：库街区《鸣潮》WIKI）。**以下是本项目已定型的开发约定，改动前请先阅读。**

---

## 1. 目录结构与模块职责

| 路径 | 职责说明 |
| --- | --- |
| `core/paths.py` | 统一基于仓库根目录动态解析全部相对路径，严禁写死本机绝对路径 |
| `core/aliases.py` | `AliasResolver`：加载 `data/aliases.json`，处理外号/简称/漂泊者多属性归一化 |
| `core/renderer.py` | Jinja2 + Playwright Chromium 2x 渲染（`900px` -> `1800px`）与武器图标 Base64 内联 |
| `core/syncer.py` | 库街区 WIKI 爬取、攻略补漏（`--fix-missing`）、KB Markdown 导出与 `ensure_character_card()` |
| `main.py` | AstrBot v4 插件入口（`WwCardPlugin`，监听 `鸣潮 xx 一图流` 与管理员 `/更新鸣潮一图流`） |
| `cli.py` | 非 AstrBot 独立命令行入口（`python cli.py 今汐`、`python cli.py --sync`、`--list`） |
| `api_server.py` | 零三方 Web 依赖轻量 HTTP 服务（`/card?name=...`、`/characters`、`/health`） |
| `sync_wiki.py` | 兼容旧调用方式的入口脚本，内部直接转发至 `core.syncer.main()` |
| `templates/card.html` | 900px 深色工业风一图流 HTML/CSS 模板，按角色属性切换 `--accent` 主题色 |
| `assets/weapon_types/` | 5 种武器类型（长刃/迅刀/佩枪/臂铠/音感仪）透明单色图标原图 |
| `data/aliases.json` | 角色外号与多形态规范映射表 |
| `metadata.yaml` | AstrBot 插件元数据与版本号清单 |

---

## 2. 已定型的核心约束

1. **核心层严格解耦**：`core/`、`cli.py`、`api_server.py` 与 `sync_wiki.py` **严禁导入 `astrbot`**，必须独立可运行；路径统一走 `core.paths`。
2. **顶部徽章与视觉规范**：
   - 顶部徽章区仅保留：**星级 + 属性标签 + 武器类型标签**（不再放多余的 `damage_type` 伤害类型标签）。
   - **属性标签**：保留当前主题强调色（`--accent-rgb`），图标直接白色反色加微弱主题光晕，不套实心圆底。
   - **武器类型标签**：固定冷钛银中性风（底色 `rgba(255, 255, 255, 0.06)`、边框 `1px solid rgba(255, 255, 255, 0.16)`、文字 `#D1D5DB`），武器图标以 Base64 Data URI 配合 CSS `mask-image` 填充 `#E5E7EB`（不加彩色发光），尺寸 `16px×16px` 与属性图标等高对齐。
   - **共鸣链与技能图标**：保持深底径向渐变圆圈 + 亮显反色（保证在深色背景下清晰可见）。
3. **样式调整先离线样本预览**：修改 `templates/card.html` 或渲染逻辑时，优先用本地 JSON 离线重渲染 1~2 个样本角色验证效果（如 `cli.py 长离 --refresh` 或 `sync_wiki.py --render-only --char 长离 菲比`），**严禁无故全量重爬库街区网站**。
4. **控制单次读取量**：**严禁一次性批量读取 `data/chars/` 下的全部 JSON**；排查字段或数据问题时，最多抽查 1~2 个样本文件，或用单行 Python 统计脚本汇总结果。
5. **发布与推送检查**：每次功能更新准备 `git push` 到 GitHub 前，必须同步递增 `metadata.yaml` 中的 `version`（如 `v1.0.1`），并扫描确认无写死本机路径、Cookie、Token、API Key 或个人 ID 泄露。

---

## 3. 常用验证命令速查

```bash
# 1) 仅离线重渲染单个/样本角色预览（不爬网）
python cli.py 长离 --refresh
python cli.py --sync --render-only --char 长离 菲比

# 2) 全量离线按新模板刷新卡片（不爬网）
python cli.py --sync --render-only

# 3) 仅补抓策略页或字段缺失角色
python cli.py --sync --fix-missing
```

---

## 4. 本文件的维护约定

1. **按需补充**：仅在发生目录结构变更、长期视觉/交互规范变更，或解决了反复踩坑的外部数据源限制后，才补充 1~2 句精简规则；日常修复、单次同步以及代码本身已能体现的改动不写入。
2. **篇幅上限**：本文件全文不超过 100 行，超出时先精简合并旧条目再新增。
