# 项目开发规范（AGENTS.md）

鸣潮全角色高清一图流插件 / 独立工具（数据源：库街区《鸣潮》WIKI）。**改动代码或模板前请遵守以下约束。**

## 1. 核心约束

1. **核心层严格解耦与数据持久化规范**：`core/`、`cli.py`、`api_server.py` 与 `sync_wiki.py` **严禁导入 `astrbot`**，必须保持独立可运行；全部路径统一通过 `core.paths` 动态解析，严禁写死本机绝对路径。运行时持久化数据（`chars/`、`cards/`、`kb_docs/`、下载的 `assets/` 与 `output/`）必须存储在 `data/plugin_data/astrbot_plugin_ww_card`（插件入口通过 `StarTools.get_data_dir()` 获取），不得写入插件源码目录。
2. **卡片视觉原则**（具体色值与尺寸以 `templates/card.html` 为准）：
   - 顶部徽章区仅保留 **星级 + 属性 + 武器类型** 三项，不添加 `damage_type` 伤害类型标签。
   - **属性标签**沿用角色属性主题强调色（图标反色白加微光晕，不套实心圆底）；**武器类型标签**固定为中性冷灰风格，不跟随属性高亮。
   - **共鸣链与技能图标**保持深底圆圈与亮显反色，确保深色背景下清晰可辨。
3. **样式调整先离线预览**：修改 `templates/card.html` 或渲染逻辑时，优先用本地 JSON 离线重渲染 1~2 个样本角色验证效果，**严禁无故全量重爬库街区网站**。
4. **控制单次读取量**：**严禁一次性批量读取 `chars/` 下的全部角色 JSON**；排查数据问题最多抽查 1~2 个样本，或用单行 Python 统计脚本汇总。
5. **发布前检查**：每次功能更新准备 `git push` 前，须同步递增 `metadata.yaml` 中的 `version`，并排查确认无写死本机路径、Cookie、Token、API Key 或个人 ID 泄露。

## 2. 常用验证命令

```bash
# 仅离线重渲染单个/样本角色预览（不爬网）
python cli.py 长离 --refresh
python cli.py --sync --render-only --char 长离 菲比

# 全量离线刷新卡片 / 仅补抓缺失攻略页
python cli.py --sync --render-only
python cli.py --sync --fix-missing
```

## 3. 维护约定

仅在架构红线、长期视觉原则或外部数据源踩坑规避方式变化时按需补充；全文保持精简（不超过 60 行），避免与 `README.md` 或代码细节重复。
