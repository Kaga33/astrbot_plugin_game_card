# 更新日志

## v2.5.0 - 2026-12-20

**升级并重载插件后，照常查卡即可。** 例如发送 `/card 终末地 小刻` 或 `异环残虹一图流`。只为更新样式，无需执行全量 `/card sync`。

### 旧卡按需换版

- AstrBot、CLI 和 HTTP API 都会检查当前角色的卡片样式。本地资料和素材齐全时，第一次查询会离线重绘这张卡，后续查询复用新图。单纯换版不抓取资料，也不补推历史角色。
- 同一 AstrBot 实例内的并发查询会共用重绘结果。渲染暂时失败时继续提供可用旧图，5 分钟后再次查询可重试。只有 PNG 时保留原图。
- 开启自动巡检后，查询发现的资料缺项会随巡检分批补齐，沿用已有的静默更新限额。已确认角色错配的卡片暂停发送，避免把他人的技能或配装发给用户。

### 四款游戏的卡片

- **终末地**补充干员档案、属性与职业图标、技能图标、潜能阶标和养成材料。独立潜能插画与五档增益分开展示。[查看小刻](https://github.com/Kaga33/astrbot_plugin_game_card/blob/v2.5.0/docs/preview_endfield_kay.jpg)
- **异环**增加独立背景、觉醒、共鸣、技能和材料，区分团队与个人增益。修复残虹混入哈尼娅资料的问题。[查看残虹](https://github.com/Kaga33/astrbot_plugin_game_card/blob/v2.5.0/docs/preview_nte_zankou.jpg)
- **绝区零**补充影画名称与图标，校验双语角色身份，逐项补齐材料，减少未翻译词条。[查看知更鸟](https://github.com/Kaga33/astrbot_plugin_game_card/blob/v2.5.0/docs/preview_zzz_robin.jpg)
- **鸣潮**优化共鸣链长名称换行、立绘构图和材料排版。[查看莉莉](https://github.com/Kaga33/astrbot_plugin_game_card/blob/v2.5.0/docs/preview_ww_lily.jpg)

### 升级提示

1. 沿用现有配置和数据目录。手动安装可下载 `astrbot_plugin_game_card-v2.5.0.zip`，解压后保留 `astrbot_plugin_game_card` 这一层目录。
2. 部分图鉴图片使用 AVIF，本版将 Pillow 最低版本升至 `11.3.0`。若使用 `sync_python_path` 指定外部 Python，请在该环境执行 `python -m pip install -r requirements.txt` 并确认 Playwright 已安装 Chromium。
3. 离线重绘只能使用现有素材。关闭自动巡检的管理员需要补齐资料时，可按游戏执行修缺，例如 `/card sync nte fix`。

## v2.4.3 - 2026-12-08

统一四款游戏的透明立绘裁剪，避免背景与前景复用同一张立绘产生重影。

## v2.4.2 - 2026-12-07

改进 HoYoWiki 与 Prydwen 请求重试，区分绝区零新角色材料尚未录入和请求失败。

## v2.4.1 - 2026-12-07

升级时自动合入新增游戏，保留用户手动禁用的选择，完善未启用游戏的查询提示。

## v2.4.0 - 2026-12-07

新增《异环》角色卡、数据同步和查询支持。
