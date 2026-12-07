# 公开免登录数据源规范 (`docs/DATA_SOURCES.md`)

> 本文档记录经过真实网络实测（2026-12-02）验证的各游戏**完全免登录、零 Cookie、零 LLM Token** 公开数据源端点、字段结构、请求头约定、防风控策略与已淘汰接口记录。  
> 所有阶段一目录探测接口均采用纯 HTTP 请求，严禁启动浏览器；阶段二仅在存在新增或变动角色时按需采集。

---

## 1. 通用网络请求与容错规范

### 1.1 标准请求头

```text
User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36
```

- 下载图片资产或访问官网/社区接口时，按各源要求附带对应 `Referer`（如 `https://wiki.kurobbs.com/`、`https://baike.mihoyo.com/`）。

### 1.2 代理与环境适配

- 插件支持在 `_conf_schema.json` 配置 `http_proxy`（默认空），为空时兼容读取标准环境变量代理（`HTTP_PROXY` / `HTTPS_PROXY` / 系统代理）。
- 访问海外结构化数据源（如 `www.prydwen.gg`、`cdn.prydwen.gg`）时，若国内主机直连超时，自动经由 `http_proxy` 转发或安全回退至国内数据源（米游社 / BWIKI）。

### 1.3 单源异常隔离与覆盖兜底

- **单源故障不中断**：同一款游戏的 Layer A（图鉴）与 Layer B（攻略）若某一个辅助源超时或结构变动，仅记录告警并保留已抓取的可用字段，不得阻断其他源或其他游戏的巡检。
- **全源均失败才报异常**：仅当该角色所有可用图鉴源均失败时，才将该角色记入 `failed` 队列等待下轮重试。
- **Layer C 手动覆盖最高优先级**：`data_dir/overrides/<game_id>/<char>.json`（运行期）与 `data/overrides/<game_id>/<char>.json`（仓库内置）永不被自动爬虫覆盖，用于第一时间补齐或修正特殊新角色。
- **瞬态异常与空载荷退避重试**：Prydwen（ZZZ/终末地/异环）与 HoYoWiki 详情请求须经 `core.dict_cache.is_retryable_http_error` 对 `408`/`429`/`5xx`/超时/网络异常及空 RSC 或空 `page` 载荷做指数退避重试（`404` 等非瞬态错误直接快速失败）。

---

## 2. 《鸣潮》(`wuthering_waves`)

### 2.1 阶段一：纯 HTTP 轻量目录探测（已验证 `200 OK`）

- **端点**：`POST https://api.kurobbs.com/wiki/core/catalogue/item/getPage`
- **请求头**：
  - `wiki_type: 9`
  - `source: h5`
  - `content-type: application/x-www-form-urlencoded;charset=UTF-8`
  - `Referer: https://wiki.kurobbs.com/`
- **请求体**：
  - 共鸣者目录：`catalogueId=1105&page=1&limit=100`（实测返回 ~117KB JSON）
  - 武器目录：`catalogueId=1106&page=1&limit=100`
- **关键返回路径**：`data.results.records[]`
  - `entryId`（角色唯一 ID）
  - `name`（角色中文名）
  - `content.updateAt`（增量比对时间戳）
  - `content.star`（星级）
  - `content.skillAttr`（属性编码）
  - `content.contentUrl`（头像 CDN URL）

### 2.2 阶段二：详情与专题攻略页

- **方案**：沿用既有库街区 Playwright 页面请求拦截方案。
- **图鉴详情页**：`https://wiki.kurobbs.com/mc/item/{entryId}`（拦截 `getEntryDetail` JSON）。
- **攻略专题页**：从详情页模块或 `catalogue/config/getTree` 角色攻略树定位 `topic_id`，抓取武器推荐、声骸套装、COST 分配与配队循环轴。
- **免登录合规性**：完全免登录、零 Cookie、零 Token。

---

## 3. 《绝区零》(`zzz`)

### 3.1 Layer A 主力：米游社观测枢（绳网情报站）官方静态 CDN API

- **全量中文图鉴目录（已验证 `200 OK`, ~716KB）**：
  - `GET https://act-api-takumi-static.mihoyo.com/common/blackboard/zzz_wiki/v1/home/content/list?app_sn=zzz_wiki&channel_id=2`
  - **一次请求免登录直出全实体中文目录与图标**，同时服务于 **阶段一纯 HTTP 巡检** 与 **Layer B 中英字典自动构建**：
    - `ch:43` **代理人**（实测 67 名，含 `content_id`、`title`、`ext` 属性/特性/阵营、`icon` CDN URL、`summary` 版本与别名关键词）
    - `ch:45` **音擎**（实测 105 个）
    - `ch:44` **邦布**（实测 43 个）
    - `ch:46` **驱动盘**（实测 32 套）
    - `ch:47` **材料**（实测 168 个）
- **单代理人详情页（已验证 `200 OK`, ~48KB SSR 页）**：
  - `https://baike.mihoyo.com/zzz/wiki/content/{content_id}/detail`
- **HoYoWiki ZZZ 公开词典与中文详情 API（已验证 `200 OK`，完全免登录）**：
  - 双语词典列表：`POST https://sg-wiki-api.hoyolab.com/hoyowiki/zzz/wapi/get_entry_page_list`（请求头 `x-rpc-wiki_app: zzz`、`x-rpc-language: en-us | zh-cn`、`Referer: https://wiki.hoyolab.com/`；栏目 `menu_id`：`8`=代理人、`11`=音擎、`12`=驱动盘、`14`=材料、`15`=邦布）。通过相同 `entry_page_id` 精确配对 EN↔ZH，零 Token 自动生成全实体对照词典。
  - 代理人中文详情：`GET https://sg-wiki-api-static.hoyolab.com/hoyowiki/zzz/wapi/entry_page?entry_page_id={ep_id}`（`x-rpc-language: zh-cn`），直接输出高清立绘（`gallery_character`）、意象影画 1~6（`summaryList`）、技能图标与材料（`agent_talent`）及 1~60 级晋升面板/材料（`ascension`）。
  - **已知避坑规则**：HoYoWiki `zh-cn` 的 `agent_talent` 核心技材料偶发残留日文字符串（如 `ディニー`、`高次元データ：閃く雷光`），但其 `ep_id` 编号准确，解析时必须优先用 `menu_id=14` 材料字典按 `ep_id` 反查简体中文名称并过滤日文假名残留。此外详情接口需校验 `retcode` 与非空 `data.page` 并做退避重试；当 `zh-cn` 与 `en-us` 均返回有效详情页但均未录入养成材料（如部分新代理人）时，标记 `hoyowiki_materials_pending` 避免误报 `missing_materials`，同时保留 `--fix-missing` 自动补全标记与“禁无材料新版覆盖已有材料旧卡”保护。
- **已验证避坑记录**：
  - `api-takumi-static.mihoyo.com/.../content/info` 与 `act-api-takumi-static.mihoyo.com/.../content/info` 直接裸调返回 `retcode: -2010` / `-2005`，不可用于直接详情抓取；详情走 HoYoWiki 静态 API 或 BWIKI 备用。

### 3.2 Layer A 备用：BWIKI 绝区零 MediaWiki API（已验证 `200 OK`）

- **目录/条目查询**：
  - `GET https://wiki.biligame.com/zzz/api.php?action=query&list=allpages&aplimit=500&format=json`
  - `GET https://wiki.biligame.com/zzz/api.php?action=parse&page=<角色名>&prop=wikitext&format=json`
- **频控约束**：B 站 Wiki 连续无间隔请求会返回 `HTTP 567`，请求间须强制保持 **≥1.5s** 间隔并配置指数退避。

### 3.3 Layer B 结构化攻略主力：Prydwen ZZZ（已验证 `200 OK`）

- **目录页**：`GET https://www.prydwen.gg/zenless/characters/`（实测 `200 OK`, ~189KB，含 66 名代理人 `slug`，如 `miyabi`、`astra-yao`）
- **详情页**：`GET https://www.prydwen.gg/zenless/characters/<slug>`（实测 `200 OK`, ~701KB Next.js App Router SSR/RSC HTML）
  - 实测页面包含：`Kit`、`Review`、`Build`（音擎推荐、驱动盘 4+2 套装、4/5/6 号位主词条与副词条优先级 `substats`）、`SD/DA Analytics`、`Teams & Synergy`（配队与 `bangboo` 推荐）、`mindscapes`、`Calculations`，图像来自 `cdn.prydwen.gg`。
- **已验证迁移说明**：Prydwen 已从旧 Gatsby 架构迁移为 Next.js App Router，旧 `/page-data/zenless/characters/page-data.json` 返回 `410 Gone`；解析器须直接解析 SSR HTML DOM / `self.__next_f` RSC 载荷，不再依赖 `page-data.json` 或 `__NEXT_DATA__`。

### 3.4 已淘汰不可用源记录

- `https://api.hakush.in/zzz/data/*.json`（`character.json`、`weapon.json`、`equipment.json`、`bangboo.json`）：2026-12-02 实测 TLS 握手失败（`SSL: UNEXPECTED_EOF_WHILE_READING`），已移出主链路。

---

## 4. 《明日方舟：终末地》(`endfield`)

### 4.1 Layer A 主力：BWIKI 终末地 MediaWiki API（已验证 `200 OK`）

- **目录探测（阶段一）**：
  - `GET https://wiki.biligame.com/zmd/api.php?action=query&generator=categorymembers&gcmtitle=Category:干员&gcmlimit=100&prop=revisions&rvprop=ids|timestamp&format=json`（一次直出全量干员 `pageid`、`revid` 与 `timestamp`，合成 `revid:timestamp` 作为 `update_at` 指纹）。
  - `GET https://wiki.biligame.com/zmd/api.php?action=parse&page=干员图鉴&prop=text&format=json`（提取 `<div class="zmd-icon divsort">` 属性、职业、星级、武器类型与头像 URL）。
- **武器与装备词典索引（已验证 `200 OK`）**：
  - `action=parse&page=武器图鉴&prop=text&format=json`（匹配 `<tr[^>]*data-param1=[^>]*>.*?</tr>`，提取全量武器中文名、星级、类型、双词条、基质词条与图标）。
  - `action=parse&page=装备图鉴&prop=text&format=json`（提取全量装备套装 3 件套中文效果与护甲/护手/配件散件字典）。
- **单干员结构化模板与图片资产（单次合并请求，已验证 `200 OK`）**：
  - `GET https://wiki.biligame.com/zmd/api.php?action=parse&page=<干员名>&prop=wikitext|text&format=json`
  - 单次请求同时提取 `{{干员|...}}` 模板（跨行字段按行首 `|键=` 切分）及渲染 HTML 中的立绘、属性/职业/技能图标与 `物品 <材料名>.png` 直链，避免逐个查询 `imageinfo` 触发频控。
- **频控红线（必遵）**：
  - 实测连续无延时请求 `wiki.biligame.com/zmd/api.php` 会触发 `HTTP 567` 风控。
  - **强制约束**：单次请求间隔 **≥1.5s**（代码强制 ≥1.6s），遇到 `567`/`429` 时退避重试（`3s -> 6s -> 12s`）。

### 4.2 Layer B 结构化攻略主力：Prydwen Endfield（已验证 `200 OK`）

- **真实路径注意**：实测路径前缀为 **`/arknights-endfield/`**（旧假设 `/endfield/` 返回 `404 Not Found`）。
- **目录页**：`GET https://www.prydwen.gg/arknights-endfield/characters`（实测 `200 OK`, 36 名干员 slug，如 `perlica`、`ember`、`endministrator`、`chen-qianyu`、`arclight`）
- **详情页**：`GET https://www.prydwen.gg/arknights-endfield/characters/<slug>`（实测 `200 OK`, ~275KB Next.js App Router SSR/RSC HTML）
  - 实测页面包含：`Kit`、`Review`、`Build`、`Best Weapons`、`Gear`、`Best Teams`、`Attributes (level 90)`、`Skills`、`Talents`、`Potential (dupes)`，资源来自 `cdn.prydwen.gg`。
- **中英映射**：通过 Layer A（BWIKI 干员/武器/装备/材料中文条目）+ `core/games/endfield/i18n_terms.json` 确定性翻译映射回精准中文，零 LLM Token 消耗。

### 4.3 已验证受限源记录（暂不接入主链路）

- **森空岛 (`zonai.skland.com`)**：`https://zonai.skland.com/web/v1/wiki/item/catalog` 直接免登录访问返回 `401 Unauthorized`（`https://wiki.skland.com/endfield` 为需要鉴权参数的 SPA），违反“公开免登录”原则，阶段一不依赖森空岛。
- **灰机 Wiki (`endfield.huijiwiki.com/api.php`)**：直接 API 请求返回 `403 Forbidden`，暂不接入。

---

## 5. 《异环》(`nte`)

### 5.1 Layer A 主力：BWIKI 异环 MediaWiki API（已验证 `200 OK`）

- **目录探测（阶段一）**：
  - `GET https://wiki.biligame.com/yh/api.php?action=query&generator=categorymembers&gcmtitle=Category:角色&gcmlimit=100&prop=revisions&rvprop=ids|timestamp&format=json`（需过滤 `ns != 0` 及标题包含 `:` 或以 `创建`/`测试`/`模板`/`预设` 开头的非角色维护页）。
  - `GET https://wiki.biligame.com/yh/api.php?action=parse&page=角色图鉴&prop=text&format=json`（解析 `<tr class="divsort" data-param1=...>`，提取稀有度 `S/A`、定位、异能属性、战斗类型标签与头像）。
- **弧盘与卡带词典索引（已验证 `200 OK`）**：
  - `action=parse&page=弧盘图鉴&prop=text&format=json`（提取 47 把中文弧盘，`S/A/B`、适配类型、效果简述，清洗 `文件:*.png ` 脏前缀）。
  - `action=parse&page=卡带图鉴&prop=text&format=json` + 单次 `action=query&titles=<卡带1>|<卡带2>|...&prop=revisions&rvprop=content&format=json`（提取全量卡带 `|TAG=` 英文名与 2/4 件套中文描述，将残留 `Nova`/`Stain`/`Remora` 映射为 `黯星`/`侵染`/`延滞`）。
- **单角色详情（单次合并请求）**：
  - `GET https://wiki.biligame.com/yh/api.php?action=parse&page=<角色名>&prop=wikitext|text&format=json`（提取 `{{角色图鉴|...}}` 档案、技能、最高四维与立绘/小图标直链）。
- **频控约束**：共享 `core.bwiki.wait_bwiki_slot`（间隔 **≥1.6s**）与 `567`/`429` 退避。

### 5.2 Layer A 增强：GameKee 异环 WIKI JSON API（已验证 `200 OK`）

- **目录树**：`GET https://www.gamekee.com/v1/wiki/entry`（Header `game-alias: yh`、`game-id: 50442`、`Referer: https://www.gamekee.com/yh/`），映射自机角色与卡带 `content_id`（`零（女主）`/`零（男主）` 归并至 `异能者·零`）。
- **详情文本**：`GET https://www.gamekee.com/v1/content/detail/{content_id}`，解析 `content_json` 中的 `skill-info`（`常规技能`中文名、`觉醒效果` 1~6 觉中文标题与描述、`共鸣效果` 3/6 觉加成），并补齐 BWIKI 缺失的 `迪亚波罗斯` 卡带效果。
- **已知避坑**：`cdnimg-v2.gamekee.com` 图片直链对非浏览器请求返回 `HTTP 567`，故仅消费 GameKee JSON 文本字段，图片资产统一从 `cdn.prydwen.gg` 与 `patchwiki.biligame.com` 本地化。

### 5.3 Layer B 结构化攻略主力：Prydwen NTE（已验证 `200 OK`）

- **目录页**：`GET https://www.prydwen.gg/neverness-to-everness/tier-list`（回退 `/characters`，解析 RSC 角色数组并过滤 `is_upcoming=True` 未实装角色）。
- **弧盘目录**：`GET https://www.prydwen.gg/neverness-to-everness/arcs`（提取全量 53 把弧盘攻击力、副词条数值与 `id`）。
- **角色详情页**：`GET https://www.prydwen.gg/neverness-to-everness/characters/<slug>`（App Router RSC 载荷，含 `arcRecs`、`setRecs`、`statsRecs`、`skillPriority`、`dupeCalcs`、`teams`、`synergies`、`endgame_stats` 与 `console` 驱动特化），资源来自 `cdn.prydwen.gg/images/nte/`。

---

## 6. 实测验证汇总表（2026-12-07）

| 游戏 | 数据源 | 角色/层级 | HTTP 状态 | 关键限制 / 备注 |
| :--- | :--- | :--- | :--- | :--- |
| `wuthering_waves` | `api.kurobbs.com/.../getPage` | Layer A 目录 | `200 OK` | 免登录，~117KB JSON |
| `wuthering_waves` | `wiki.kurobbs.com/mc/item/{id}` | Layer A+B 详情 | `200 OK` | Playwright 拦截 `getEntryDetail` |
| `zzz` | `act-api-takumi-static.mihoyo.com/.../home/content/list` | Layer A 目录+字典 | `200 OK` | 免登录，~716KB 一次拉全角色/音擎/邦布/驱动盘 |
| `zzz` | `baike.mihoyo.com/zzz/wiki/content/{id}/detail` | Layer A 详情 | `200 OK` | Playwright 解析详情与立绘 |
| `zzz` | `wiki.biligame.com/zzz/api.php` | Layer A 备用 | `200 OK` | 需 ≥1.5s 间隔防 `HTTP 567` |
| `zzz` | `www.prydwen.gg/zenless/characters/<slug>` | Layer B 攻略 | `200 OK` | App Router SSR HTML（`page-data.json` 已 `410`） |
| `zzz` | `api.hakush.in/zzz/data/*.json` | 已淘汰 | TLS EOF | 握手失败，不接入 |
| `endfield` | `wiki.biligame.com/zmd/api.php` | Layer A 主力 | `200 OK` | `{{干员}}` Wikitext 极其规整，需 ≥1.5s 防 `567` |
| `endfield` | `www.prydwen.gg/arknights-endfield/characters/<slug>` | Layer B 攻略 | `200 OK` | 注意路径为 `/arknights-endfield/`，App Router SSR |
| `endfield` | `zonai.skland.com/.../catalog` | 已淘汰 | `401` | 需鉴权，不符合免登录原则 |
| `endfield` | `endfield.huijiwiki.com/api.php` | 已淘汰 | `403` | 被屏蔽，暂不接入 |
| `nte` | `wiki.biligame.com/yh/api.php` | Layer A 主力 | `200 OK` | `{{角色图鉴}}` 模板 + 弧盘/卡带词典，需 ≥1.6s 防 `567` |
| `nte` | `www.gamekee.com/v1/wiki/entry` & `/v1/content/detail/{id}` | Layer A 增强 | `200 OK` | 消费 `content_json` 1~6 觉中文与卡带文案（不直拉其图床 CDN） |
| `nte` | `www.prydwen.gg/neverness-to-everness/characters/<slug>` | Layer B 攻略 | `200 OK` | App Router RSC 载荷，过滤 `is_upcoming` 未实装角色 |
