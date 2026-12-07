# 多游戏角色一图流（astrbot_plugin_game_card）设计规范

更新：2026-12-08

## 方向

精密战术板（Tactical Slate）：以冷曜石三层无边框石板表面阶梯、分栏指挥头和全宽主次分层组织攻略信息，专为聊天软件手机端 `900px` 固定宽 2× 长图阅读优化（用户确认）。

## 品牌资产（不动）

- 固定 `900px` 逻辑画布（2× 导出 `1800px` PNG）与按角色属性动态切换主题强调色机制（用户确认）。
- 《鸣潮》顶部徽章区仅保留星级 + 属性（白反色图标加微光晕，不套实心圆底）+ 中性冷灰武器类型，不展示 `damage_type`（用户确认）。
- 《鸣潮》共鸣链与技能图标保持深底圆圈与亮显反色（用户确认）。
- 全部模板严格兼容现有 Jinja2 数据结构与变量名，不删减任何业务字段（用户确认）。

## 语义角色

变量全部定义在 `templates/base.html`（`:root` 与各游戏属性覆盖块）：

- **表面与分隔**：`--bg-canvas` 作最底层画布底，`--surface-1` 作一级区块面层，`--surface-2` 作二级卡片与条目面层，`--surface-inset` 作内嵌手法/词条条块底；`--divider` 与 `--divider-strong` 仅作发丝分隔线与头像外圈，不用四边重框包裹模块（Agent 推断）。
- **文字与强调**：`--text-main` 用于标题与核心数值，`--text-sub` 用于正文说明，`--text-muted` 用于注脚与短编码；`--accent`、`--accent-2`、`--accent-rgb` 只用于首选标、推荐节点、核心阈值与首屏光氛（Agent 推断）。
- **稀有度**：`--r5`（最高稀有度金色，终末地对应 `r6`）、`--r4`（紫色，终末地对应 `r5`）、`--r3`（蓝色，终末地对应 `r4`）、`--r2`（绿色基础材料）（Agent 推断）。
- **字体与形状**：`--font-sans` 用于中文正文（12–13.5px，行高 ≥ 1.48，禁止 `< 11px` 可见文字），`--font-display` 用于数值与英文副标，`--font-mono` 用于规格码与页脚；区块靠表面明暗阶梯分层，移除背景网格与四角装饰角标（用户确认）。

## 可用组件

以下共享组件样式均已沉淀在 `templates/base.html`：

- `.command-hero`：分栏指挥头，含左侧立绘视窗 `.portrait-pane`（带 `::after` 上下边缘暗角遮罩防浅底文字失真）与右侧档案面板 `.dossier-pane`（Agent 推断）。**立绘构图标准**：仅当角色拥有独立背景图时才渲染 `.hero-bg-splash`（单图或同源回退必须置 `show_bg_splash=false`）；透明全身立绘须先经 `core.dict_cache.trim_transparent_image` 裁去多余透明留白，前景统一采用 `bottom: 0`、`object-fit: contain; object-position: center bottom` 贴底渐隐，避免 1:1 透明画布在视窗内缩小悬空或暴露平切底边。
- `.chain-block` / `.chain-matrix`（鸣潮与绝区零 2×3 矩阵）与 `.chain-strip`（终末地全宽 5 列潜能解析带 `.pot-nodes`）（Agent 推断）。
- `.weapon-primary` + `.weapon-alts-grid`：首推武器全宽大卡配动态列数（`.cols-1` / `.cols-2` / `.cols-3`）替代网格（用户确认）。
- `.two-col`：左侧 `.skill-grid` 技能加点与手法，右侧 `.gauge-grid` 毕业参考面板（Agent 推断）。
- `.team-list` / `.team-card`（去内套盒 `.avatar-strip`）与 `.bag-grid`（7 列材料网格）（Agent 推断）。
- **分游戏图标滤镜约定**：《鸣潮》`.chain-node-icon` / `.skill-icon` 需 `invert(1)` 反色；《绝区零》、《终末地》与《异环》保持原生亮显滤镜，不加 `invert(1)`（Agent 推断）。

## 样板页面

- `templates/card_ww.html`：已按本规范完成（用户确认）。
- `templates/card_zzz.html`：已按本规范完成（Agent 推断）。
- `templates/card_endfield.html`：已按本规范完成（Agent 推断）。
- `templates/card_nte.html`：已按本规范完成（Agent 推断）。

## 用户取舍

- 2026-12-07：在三套方案对比中选定方案 03（精密战术板），保留暗黑冷石板机能气质，放弃 28px 坐标网格背景、区块四角 L 型装饰角标、多层嵌套边框及 `< 11px` 微型说明字（用户确认）。

## 不要做

- 禁止在改动模板时修改后端抓取逻辑、重命名模板变量或删减数据字段（用户确认）。
- 禁止在《鸣潮》顶部徽章区添加 `damage_type` 标签（用户确认）。
- 禁止在《绝区零》《终末地》《异环》彩色影画/技能/属性图标上误加 `invert(1)`（Agent 推断）。
- 禁止新增 `< 11px` 的可见正文或说明文字（用户确认）。
- 禁止用同一张透明立绘同时充当 `.hero-bg-splash` 与 `.hero-stand` 产生大号半透明重影，且禁止对 1:1 透明立绘使用顶对齐悬空构图（用户确认）。

## 待迁移

- `templates/help.html`：Help 帮助卡片暂沿用独立样式（Agent 推断）。
