# 公开免登录数据源规范 (`docs/DATA_SOURCES.md`)

> 接口初测于 2026-12-02。2026-12-28 复核原有四款游戏目录及异环妮夏。2026-12-30 增加原神和星铁国服目录，实测雷电将军、纳西妲、黄泉、流萤。公开页面的字段和可用性可能随版本变化。以下资料免登录，不需要 Cookie 或付费模型。
> 阶段一仅用 HTTP 探测目录。阶段二在有新角色、资料更新或确认缺项时按需采集。样式变化只读本地资料。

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
- **必要词典与补充来源**分别处理。关键中文映射在线和缓存均缺时中止，不能猜译。补充来源失败时仍可保留其他已核实资料。所有图鉴均失败、身份冲突无法排除、渲染失败或将覆盖更完整的旧卡时，该项计入 `failed`。
- **Layer C 手动覆盖最高优先级**：`data_dir/overrides/<game_id>/<char>.json`（运行期）与 `data/overrides/<game_id>/<char>.json`（可选随包修正）永不被自动爬虫覆盖，用于第一时间补齐或修正特殊新角色。
- **瞬态异常与空载荷退避重试**：Prydwen（ZZZ/终末地/异环）与 HoYoWiki 详情请求须经 `core.dict_cache.is_retryable_http_error` 对 `408`/`429`/`5xx`/超时/网络异常及空 RSC 或空 `page` 载荷做指数退避重试（`404` 等非瞬态错误直接快速失败）。

---

### 1.4 新游戏资料核验

- 比较新旧资料时，逐类检查质量问题、技能排序、节点正文和图标、各组消耗及材料图标。新资料即使解决了另一项缺陷，也不能用新缺陷替换旧缺陷。手工覆盖完成后重新计算降级状态。
- BWIKI 分类查询按 `gcmcontinue` 取后续页。终末地和异环使用备用图时，记录实际下载成功的地址指纹，保留以后重试主图的机会。
- **旧图来源复核**。终末地 BWIKI 原图以及异环立绘、头像、属性、弧盘和卡带图标曾有备用图误记主图地址的情况。仅在该角色进入联网采集后复核。清单保留原路径键，另以 `@verified/<相对路径>` 记录实际下载成功的 URL 指纹。无记录或只有旧主图指纹时尝试重取，失败保留可解码旧图和原记录，损坏图继续尝试其他来源。已有可用备用图且指纹匹配时可直接回退。离线重绘不作来源确认。
- 先建一份样本记录，列出角色 ID、简中名、不同形态、数据版本，以及立绘、头像、独立背景、属性、职业、武器、技能、节点和材料分别由哪个字段提供。分清有图未采集、通用标识、仅部分阶有插画、尚无可靠资料。社区资料缺图不能证明游戏客户端没有该图。
- 目录、详情和图片必须能归到同一角色。英文短词、数字、前缀、同星同类、网页中第一张带“立绘”的图均不足以单独认定身份。目录无星级时保留未知值。备用图成功后记录实际 URL 的指纹，后续可以重试主图。
- 相同技能按槽位合并，节点按实际序号合并，保留并列优先级。每组测算统一角色配置、增益基准及团队或个人口径。没有实测来源时不补推测性数值、默认目标等级或推荐位。
- 终末地与异环在绑定队员头像前核对成员表。成员须含本人，姓名归一化后互异，允许有出处的双人协同。异环国服先行攻略须有完整四人队，替补排除已选成员。旧卡仅写队名时不推断成员。
- 终末地旧结构 v3 与异环旧结构 v1 可能带有自动填入的技能顺序、目标等级及节点收益。没有手工覆盖标记时，离线重绘保留技能原名与可核实正文，隐藏可疑推荐并等待联网复核。仅当旧顺序、排名和等级完全符合当时的默认值，且新版四项技能名称完整、攻略无降级时，才可移除旧默认排序。
- 模板摘要与数据修缺分开。`meta.template_hash` 覆盖共享底板、游戏模板、静态引用及布局版本。`needs_profile_update` 只判断资料缺口。旧 JSON 在新模板上安全重绘不代表新字段已经采集完成。
- 新增或升级游戏时保留旧结构小样本。分别验证旧模板缺项、模板已更新仍缺项、完整资料仅换版。普通查卡和增量跳过都要识别真实缺项。查卡联网前须命中同游戏同名目录项，结束后复核实际文件。只有成功提交的在线采集才可记录 `profile_checked_at`，离线重绘不得延长补查间隔。
- 姓名、别名、编号和空列表只能用于定位角色。有旧图时复用，缺图须经同名目录核实后联网补档，强制离线重绘也不得写出空卡。增量跳过要求同一目录 ID、修订、结构版本和模板摘要，且 JSON、PNG、知识库均存在且非空。目录修订都为空时仍要识别 ID 切换。
- 目录与攻略来源可能存在区服时差。预告状态只约束对应来源，按目标区服的开放证据决定是否收录。档案待补时设置 `meta.guide_pending`，就绪检查须返回未就绪。分别验证首次建档、资料逐项补齐、宽松推送、重启恢复、同名 ID 变更和完整攻略防降级。
- RSC 中的 `$undefined` 等占位值不能进入图片下载器和指纹表。不同来源的列表、说明段落和数值按层级分别解析。同步拒绝覆盖时报告实际损失项，新增一类资料不能抵消另一类丢失。

### 1.5 预告与自动推送

- 鸣潮与绝区零按游戏在 `games/<game_id>/cache/preview_holds.json` 保存未解除的限制，按归一化全名匹配。首次使用时只读继承旧巡检中已确认的预告。手动查卡、在线图鉴和 `--probe` 都可复核，但不会建立推送基线或改动会话记录。目录缺页、状态未知或同名换 ID 不会自行解除预告。网络请求期间不持文件锁，写回前比较文件版本，冲突时只合并新限制。文件损坏时暂停出卡，重新探测后先备份再恢复，逐人记录核实结果。
- `CatalogEntry.is_preview` 区分目标区服明确预告、明确解除和状态未知。已确认预告不能由一次缺字段解除。若能从同一角色的国服公告取得含时区的实际开放时间，单独记录 `released_at`，不得改写目录修订指纹。开放时间晚于首次收录时，可让已入基线的对应角色进入攻略复查。终末地暂无可靠的首轮预告标记，不能从低星级、立绘缺失或建页顺序推断。
- 计划时间单独记为 `review_after`，只限制最早复查时间。每轮核对含待发、重试在内的未完成记录，已核实的限制随同名换 ID 保留。即使辅助请求失败也不能提前推送。跨过计划时间后，仍需检查预告状态和同角色攻略。升级时，排期只允许恢复计划开始前已收录、开始后不超过 90 天的旧基线，保留熔断和已结束记录。
- 目录修订与攻略补齐可不同步。验证预告跨越密集观察期、同修订补齐、辅助来源故障、旧基线升级与低频轮查。重启或部分会话重试时再核对目录 ID、姓名、非空修订和磁盘卡片。修订不符时先补查，仍需逐角色验证 JSON 与 PNG。
- 分发时按本次订阅编号保存结果。部分成功后只向仍在订阅的失败会话重试，消息返回 `False` 或抛异常均计失败。按 [AstrBot 的发送接口](https://github.com/AstrBotDevs/AstrBot/blob/master/astrbot/core/star/context.py#L660) 区分接口结果与客户端回执。离线验收至少覆盖发送中断、订阅变动、目录换 ID、失败上限与旧状态无分群记录。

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

首次建基线、旧状态升级及未完成角色复查时，按北京时间的 `teaserDateRange`、`showTeaserIcon=true` 和角标类型 1 或 2 筛选。角标类型不表示角色数量。核对名称、条目 ID 和链接目标，每轮最多向 `/wiki/core/catalogue/config/getTree` 发送一次 POST。正式攻略目录有同名专题的候选可以解除预告。已确认预告后来缺少角标时，仍需身份一致和正式专题证据。

2026-12-28 的 67 条公开目录里，18 个旧角色的 `teaserDateRange` 为 `["", ""]` 且没有 `showTeaserIcon`，按无角标处理。露西、丽贝卡、赞妮均有正式同名专题，使用的类型 3 不单独建立待查记录。已经确认预告的角色若改为类型 3 或移除角标，仍须核对同一条目身份和同名正式专题。

每轮最多用 `/wiki/core/catalogue/item/getEntryDetail` 和 `id=<条目号>` 核对两份没有同名专题的前瞻详情。核实为「共鸣者前瞻」且无攻略链接时确认预告。已知预告不能仅凭前瞻中的链接解除，须核实同名专题或对应角色的正式「共鸣者」详情。阶段二复用当前专题树，仅对所选目标额外核实最多两份详情，正式详情可供后续解析复用。预算未轮到或辅助请求失败时逐人保留未知状态，`pending_previews` 持久记录下轮顺序，优先检查未轮到的候选。明确排期另行限制最早复查时间。图标、栏目或时间区间均不能单独证明角色实装，阶段一不启动浏览器。

图标也可能提前失效。维护者在[鸣潮适配器](../core/games/wuthering_waves/adapter.py)的 `review_schedule` 记录国服官方首期唤取计划，附出处、目录条目 ID、中文全名和带时区的开始时间。只匹配同 ID、同名的条目。遇到升级和换 ID 同时发生，迁移前先核对原 ID 和全名。复刻不录入，改期时复核原公告并修订。此表随插件更新，运行时不会从宣传图自动抽取日期。

### 2.2 阶段二：详情与专题攻略页

- **方案**：沿用既有库街区 Playwright 页面请求拦截方案。
- **图鉴详情页**：`https://wiki.kurobbs.com/mc/item/{entryId}`（拦截 `getEntryDetail` JSON）。
- **攻略专题页**：从详情页模块或 `catalogue/config/getTree` 角色攻略树定位 `topic_id`，抓取武器推荐、声骸套装、COST 分配与配队循环轴。
- **身份与分页**。按页核对目录 ID、重复记录和总数。武器目录中 `entryId` 为空的站内跳转项，只接受标题一致、两处 `linkType=2` 和地址一致的库街区条目链接，再核验武器详情。角色详情和攻略专题分别核对条目编号、名称及角色标题，失败结果不入缓存。
- **推荐依据**。新版标注 `meta.ww_source_revision`。核对六阶共鸣链、技能、武器、声骸、配队、突破和技能材料。缺少原文时不补固定加点、等级、星级、零链评价或毕业面板。旧版可识别的固定推荐在离线重绘时隐藏，保留原始资料与手工覆盖。
- **主声骸归属**。专题总览中的同名行与套装分页共同列出候选。核对合鸣条目的全名和 ID，再确认声骸详情的「合鸣效果」链接指回该 ID。按套装保留可选项及出处顺序，不把第一只声骸复制到其他套装。已给链接但缺详情或归属冲突时待补。未提供链接时不猜测。旧多套卡换模板后仍须复核，保留全局主声骸字段兼容手工覆盖。
- **复检时机**。专题可在目录修订时间不变时补全，预告图标也可能继续显示。判断攻略就绪时复查真实字段，角色开放时间另核对对应区服的唤取公告。
- **免登录合规性**。无需用户登录或提供凭据。

---

## 3. 《绝区零》(`zzz`)

### 3.1 Layer A 主力：米游社观测枢（绳网情报站）官方静态 CDN API

- **全量中文图鉴目录（已验证 `200 OK`, ~716KB）**：
  - `GET https://act-api-takumi-static.mihoyo.com/common/blackboard/zzz_wiki/v1/home/content/list?app_sn=zzz_wiki&channel_id=2`
  - 仅对 `502`、`503`、`504` 在原超时预算内重试一次。无 `Retry-After` 时等 0.5 秒，有该字段时只接受 0、1 或 2 秒。等待时间过长、剩余时间不足、再次请求失败或 `retcode` 非零均停止本轮复核，保留已有预告记录。
  - **一次请求免登录直出全实体中文目录与图标**，同时服务于 **阶段一纯 HTTP 巡检** 与 **Layer B 中英字典自动构建**：
    - `ch:43` **代理人**（实测 67 名，含 `content_id`、`title`、`ext` 属性/特性/阵营、`icon` CDN URL、`summary` 版本与别名关键词）
    - `ch:45` **音擎**（实测 105 个）
    - `ch:44` **邦布**（实测 43 个）
    - `ch:46` **驱动盘**（实测 32 套）
    - `ch:47` **材料**（实测 168 个）
- 国服代理人行的 `corner_mark` 为 `Pre`、`Forward` 时保留预告资格，明确的字符串 `None` 才解除该标记。空值和未知枚举不作解除依据。标记独立于修订指纹，解除后仍需核对攻略完整性。国际服资料站的预告仅限制该来源的推荐。
- **单代理人详情页（已验证 `200 OK`, ~48KB SSR 页）**：
  - `https://baike.mihoyo.com/zzz/wiki/content/{content_id}/detail`
- **HoYoWiki ZZZ 公开词典与中文详情 API（已验证 `200 OK`，完全免登录）**：
  - 双语词典列表：`POST https://sg-wiki-api.hoyolab.com/hoyowiki/zzz/wapi/get_entry_page_list`（请求头 `x-rpc-wiki_app: zzz`、`x-rpc-language: en-us | zh-cn`、`Referer: https://wiki.hoyolab.com/`；栏目 `menu_id`：`8`=代理人、`11`=音擎、`12`=驱动盘、`14`=材料、`15`=邦布）。通过相同 `entry_page_id` 精确配对 EN↔ZH，零 Token 自动生成全实体对照词典。
  - 代理人中文详情：`GET https://sg-wiki-api-static.hoyolab.com/hoyowiki/zzz/wapi/entry_page?entry_page_id={ep_id}`（`x-rpc-language: zh-cn`），直接输出高清立绘（`gallery_character`）、意象影画 1~6（`summaryList`）、技能图标与材料（`agent_talent`）及 1~60 级晋升面板/材料（`ascension`）。
  - **词典分页**。逐页核验 `retcode`、列表、唯一条目和来源声明的总量。中途报错时退避重试，仍不完整则回退该栏目、该语言的缓存，保留其他栏目正常的更新。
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

新版 `meta.zzz_guide_version` 标识推荐来源校验规则。只使用当前代理人的 `skillOrder` 排序，缺失时保留已核实的技能和图标，隐藏加点并标记待补。协同角色须核对英文名、数字和形态，组队须含本人且三名成员互异。旧版已标记手工覆盖的卡片保留维护者的选择。

### 3.4 双语角色与材料核对

中文目录优先。英文补查要保留姓名数字、核对角色页类别和 ID，已有中文名时与当前角色全名或已核实简称交叉检查。例如“11 号”与“零号·安比”不能凭共同英文单词合并。英文资料只能提供同一角色的素材和可反查简中的物品。

晋升、核心技与主动技能按组逐项补缺，已有物品不重复加算。同组解析不全时用 `meta.hoyowiki_materials_partial` 标记受影响的显示组，并纳入修缺。双语均返回合格页面且尚无资料时才能使用 `hoyowiki_materials_pending`。不能以缺项版本覆盖完整清单。

- `Core Skill Enhancement` 和 `Core Skill` 都属于核心技，仅计一份。简中和英文页有主动技但无核心技材料时，可补查同一 HoYoWiki 条目的繁中页。校验 ID、代理人类别、全名或随包别名、六阶消耗及全部 `ep_id`，名称与图标取简中物品词典。任何一步不符就保留部分标记。
- 旧结构 v2 无分组完整性标记。迁移到 v3 时，仅当同组物品的名称、数量和图标可用性逐项相同，才允许新增部分标记。已确认完整的 v3 清单继续受保护。
- 影画不完整时可补查米游社 `/hoyowiki/zzz/wapi/entry_page`，与攻略站是否已建档无关。使用国服 `content_id` 和 `x-rpc-wiki_app: zzz`，再次核对页面编号和全名。缺少游戏请求头可能命中其他游戏的同号页。
- HoYoWiki 的 `summaryList` 只有顺序，少一行时不能直接按下标编号。以完整六阶资料为准，短表图标仅按两端唯一的真实名称合并。缺项未核实时保留待补标记。逐阶保护已有名称、正文及图标，缓存来源不明或不符时隔离新图。纠正旧卡错位须确认同一条目、无手工覆盖、末尾为空占位且真名依次对应新版完整六阶。
- `$undefined` 等 RSC 占位值不能作为下载地址。缺少大图时可沿用同一角色、同一目录 ID 的旧立绘，或使用该角色头像。属性和特性图标按游戏、类别、同名标签及已有来源指纹匹配。仅有预告档案时使用 `meta.guide_pending`，禁止自动推送。

### 3.5 已淘汰不可用源记录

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

### 4.3 干员档案、图标和材料

- [管理员](https://end.canmoe.com/zh-CN/wiki/characters/chr_9000_endmin)共用目录 ID，立绘区分男女后缀，潜能插画按对应形象编号选择。仅当该角色的 CEP 第五潜能标题和说明均明确为「？？？」且前四阶完整时，记录待补状态，后续仍可修缺。BWIKI 的问号占位不能替换 CEP 正文或取消待补，获得有效的第五阶资料后才清除标记。其他干员继续核对五阶。米米诺的武器译名见 [Star of Tomorrow 的简中名称](https://endfield.wiki.gg/wiki/Star_of_Tomorrow)。

- [CEP 简中干员目录](https://end.canmoe.com/zh-CN/wiki/characters) 提供中文名与干员 ID 的对应关系。详情核对标题及立绘 ID 后，补充技能、潜能、图标与材料。部分图像使用 AVIF，渲染环境需具备对应的 Pillow 解码支持。BWIKI 缺人事档案时，可按代号核对[基质工具箱人事页](https://endfield.ooo.run/zh/operators/kay)。
- [小刻的中文图鉴](https://end.canmoe.com/zh-CN/wiki/characters/chr_0040_sweetpie)可核实五档潜能及第 1、3、5 潜的独立插画。五个通用阶标来自 [wiki.gg](https://endfield.wiki.gg/images/Potential_1.png) 的 `Potential_{n}.png`。两类媒体独立绑定，不将有插画的节点自动列为推荐。
- [Prydwen 小刻](https://www.prydwen.gg/arknights-endfield/characters/kay) 的同一组测算相对零潜标注，团队和个人分开。技能顺序缺目标等级时只列排序。精英化 1 至 4 阶、四项技能升至 9 级、专精三分别汇总，范围不包含未核实的经验和天赋支出。

### 4.4 已验证受限源记录（暂不接入主链路）

- **森空岛 (`zonai.skland.com`)**：`https://zonai.skland.com/web/v1/wiki/item/catalog` 直接免登录访问返回 `401 Unauthorized`（`https://wiki.skland.com/endfield` 为需要鉴权参数的 SPA），违反“公开免登录”原则，阶段一不依赖森空岛。
- **灰机 Wiki (`endfield.huijiwiki.com/api.php`)**：直接 API 请求返回 `403 Forbidden`，暂不接入。

---

## 5. 《异环》(`nte`)

### 5.1 Layer A 主力：BWIKI 异环 MediaWiki API（已验证 `200 OK`）

BWIKI 提供主目录。探测和同步使用相同的合并逻辑，按角色中文名合并 Prydwen 正式条目与第 5.6 节的国服开放记录。主目录为空仍须中止本轮，不能拿补充名单建立基线。BWIKI 详情没有可核对的角色署名时舍弃该来源。来源列表只记录实际采用的资料。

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
- **已知避坑**。`cdnimg-v2.gamekee.com` 图片直链曾返回 `HTTP 567`，只消费已核实的文本。未完成的角色页可能借用其他人物的招式。详情名称、页面状态与技能归属需要同时核对。残虹旧缓存中出现哈尼娅专属技能或共鸣时停止发图，正常队友名不参与该判断。

### 5.3 Layer B 结构化攻略主力：Prydwen NTE（已验证 `200 OK`）

- **目录页**。`GET https://www.prydwen.gg/neverness-to-everness/tier-list`，回退 `/characters`。只有 RSC 明确返回 `is_upcoming=false` 且有可靠中文映射的条目才能独立补充目录。纯链接可用于识别同一人，不能证明开放。国际服预告不否定国服的开放记录。目录或详情仍标记为预告时，禁止采纳预告中的加点、装备、配队和测算。
- **弧盘目录**：`GET https://www.prydwen.gg/neverness-to-everness/arcs`（提取全量 53 把弧盘攻击力、副词条数值与 `id`）。
- **角色详情页**：`GET https://www.prydwen.gg/neverness-to-everness/characters/<slug>`（App Router RSC 载荷，含 `arcRecs`、`setRecs`、`statsRecs`、`skillPriority`、`dupeCalcs`、`teams`、`synergies`、`endgame_stats` 与 `console` 驱动特化），资源来自 `cdn.prydwen.gg/images/nte/`。

---

### 5.4 NTE DB 简中档案与专属素材

以 [残虹](https://nte-db.pages.dev/zh-CN/characters/1036/) 为例，先从 `/data/locales/zh-CN.json` 与 `/data/core/characters.json` 按实装状态和唯一中文名查 ID。`/data/core/characters/1036.json` 的 ID 与姓名再次通过后，才合并立绘、独立背景、技能、被动、六档觉醒和 3、6 觉共鸣。弧盘按中文全名与混频等级取效果。补充接口不可用时可回退其他已验证来源。

突破按六阶段汇总，技能按四项各 1 至 10 级汇总。缺少阶段时不展示为完整总量。未知物品星级用中性色。[Prydwen 残虹](https://www.prydwen.gg/neverness-to-everness/characters/zankou) 的 `dupe_aN` 与 `dupe_aN_solo` 分组排序，节点不混用两个系列的较大值。

### 5.5 觉醒及共鸣中的动态倍率

简中文案有 `{0}` 时，按角色 ID、节点 ID、语言键和已核实原句定位。用[异环信息站的角色页](https://www.ntestation.com/娜娜莉)补充时，核对页面名、同阶标题、技能和专属列，再读取完整等级表的 10 级数值。只解析静态数据，不执行页面脚本。缓存须匹配相同身份。无表时保留已核实的效果说明并标记待补，不能用普通技能倍率替代，也不能覆盖已有的可靠数值。

### 5.6 国服先行角色与攻略补齐

1. 从[异环官网公告](https://yh.wanmei.com/news/gamebroad/index.html)最多取两页索引、两篇近期版本更新或停服维护公告。只接受官网限定路径。校对同一段中的全新角色、稀有度、棋盘说明与开放时间。时间用北京时间，跨年按公告发布日期计算。「版本更新后」「维护更新后」「更新维护后」均查找当天维护结束时间。找不到结束时间或当天延迟开服时，推迟到次日复查。前瞻长图只用于核对排期。[国服 1.6 更新公告](https://yh.wanmei.com/news/gamebroad/20261216/265608.html)中 12 月 17 日的开放记录是妮夏，绘莉在剧情中登场不能证明棋盘已开放。
2. **合并与回退**。新条目使用 `cn:<中文名>`。已有同名记录保留原目录 ID 和修订时间。只有阶段二更新当前实例的已开放缓存 `games/nte/cache/cn_releases.json`。按当前官网、有效缓存、独立复核的随包历史依次取证。核实公告路径、完整姓名、等级与开放时间。后续切换至 `prydwen:` 或 BWIKI ID 时沿用同一角色的巡检状态。

   阶段一和阶段二在核实改期或延迟开服后，立即将公告、姓名、等级及时间写入同实例的 `games/nte/cache/cn_release_delays.json`，兼容旧缓存的 `history_delays`。明确的改后开放时刻与全服延迟后的复查时间分开保存。断网、重启、旧正文、其他等级或时间已过均无法单独解除暂缓。须再次核实原公告同名同等级的有效棋盘及改后开放时间。若另有同名同等级的独立有效国服公告，可按该公告单独取证。

   改期记录和临时复核凭据不能单独创建已开放角色。阶段二保存匹配的开放记录后清理临时凭据。暂缓期间，其他目录、旧图、内存缓存和待发重试均不能绕过。查询及逐会话发送前的本地复核不增加网络请求。
3. **档案**。NTE DB 缺档时先查[异环信息站中文角色页](https://www.ntestation.com/妮夏)，再回退 GameKee。核对网页标题、`wgPageName` 和信息框中文全名。信息站只提供资料，不能用于判断实装。只接受唯一的立绘，含人物的觉醒原画不作背景。校验材料表头、连续阶段及数量，六阶突破与四项常规技能分开合计，排除被动和角色经验。仅缓存完整且同名的档案。
4. **查询与推送**。有已核实技能后可先返回 `meta.guide_pending` 标记的档案。图片和知识库同时标明攻略待补，不虚构节点、数值或排名。转为正式攻略前，须满足档案质量条件，具备技能加点、弧盘、卡带、含本人的四位不同成员组成的队伍和觉醒增益或备选弧盘测算。单独的协同角色名单不算完整配队。观察期内继续巡检，放宽推送配置也不能发送待补档案，入队和待发恢复均复核。仅有档案时不得覆盖完整攻略。

### 5.7 国服攻略补充

国服先行期间，角色开放、档案、攻略、素材分别验收。实装依据仍取自 §5.6。国服公告已开放的角色仍须独立核实 Prydwen 目录状态。预告或回退目录缺少正式标记时，不采用该站的配装和测算。

随包攻略对应的首发棋盘须在实际开放后单独复核。将核实的中文全名、等级、公告及带时区的开始时间登记在 [domestic.py](../core/games/nte/domestic.py) 的 `_HISTORY`。当前只录入妮夏。公告移出近期窗口后，历史记录可以补足新装实例的开放依据。它不增加抓取请求，也不写成最新公告。攻略文件本身不能证明角色开放，维护工具会交叉比对公告和已登记的历史记录。

#### 同名档案与素材

- 优先用完整的 NTE DB 简中档案。若核心资料缺项，核对姓名、稀有度、属性、版本和弧盘类型后再选用信息站完整档案。队友可由合并目录或已加载的 NTE DB 简中实装名单确认。后者要求同名唯一且头像文件名匹配角色 ID。
- [Everness 简中图鉴](https://everness.info/zh-Hans/espers/1078)可补信息站缺少的技能、被动、觉醒图标和 80 级基础面板。先打开简中页，再用同一临时语言会话请求公开图鉴的 `GetEspers` 和 `GetEsperById`。只保存在内存中，无需用户登录。按唯一中文名、ID、属性、稀有度、技能槽位、中文标题、素材所属角色复核。面板校验 80 级序列与生命、攻击、防御汇总值。仅复用通过同样校验的完整缓存。
- 妮夏为 `1078`。本次两处共鸣素材指向 `1009`，只用核对过的共鸣文案。空幕卡带图标取自 [Everness 套装表](https://everness.info/zh-Hans/modules)，效果取自 BWIKI 或本地已核对的效果表。「恶魔之血：诅咒」对应旧词典的「恶魔之血：魂伤」。[专属弧盘 e8=Q#](https://www.ntestation.com/E8%3DQ) 的末尾符号不能直接拼成页面地址。

#### 维护一位新角色

1. 以 [妮夏的结构化记录](../data/guides/nte/妮夏.json) 为例，在 `data/guides/nte/<中文全名>.json` 保存开放公告、复核日期、角色身份、四个技能名、六个觉醒标题、推荐、原帖出处和测算配置。只提炼能复查的结论。保持完整编队，不用「协同角色」补空位。资料不足就保留档案。
2. 在仓库根目录运行 `python -m tools.check_nte_guide 妮夏`。该命令只读核对官网同名棋盘、阶段一目录、中文档案、测算结构和队员。每篇 TapTap 原帖只读唯一的 `moment-ld-json` 正文，复核网址、账号 ID、作者、标题、发布日期和编辑时间。正文去空白与零宽空格后取 UTF-8 的 SHA-256。正文变化时重读原文并重新核实推荐，不直接替换指纹。评论与推荐流不作为证据。
3. 人工复看视频对应时间，按相同队伍与装备复算各次模拟。核对脚本不能判定视频里的数字或攻略建议是否正确。正文、录像和测算须分别注明用途。单节点增益等于本次队伍秒伤除以零觉队伍秒伤再减一，最后转百分数。基线和六次结果均保留，禁止累加独立收益。
4. 在隔离数据目录验证该角色的档案、直接查询和单角色同步。检查 PNG、知识库、JSON、图标与出处，并模拟预告、来源故障、缓存回退和旧卡升级。用户的 `overrides/` 仍最后应用。

#### 妮夏的复核记录

- 技能手法和编队参考 [尤雪落儿](https://www.taptap.cn/moment/882727736659935521)与[花萋萋](https://www.taptap.cn/moment/882689830239076706)。卡带和词条另参见[轩儿Zero](https://www.taptap.cn/moment/882677240809131747)与[江波衿](https://www.taptap.cn/moment/882610213872468535)。两套卡带适用条件分开表述。
- [莫凡的退休生活的弧盘表，02:48](https://www.bilibili.com/video/BV1Z9m9zQEu7/?t=168)提供七把弧盘的相对队伍秒伤，以混频 1 的 e8=Q# 为 100%。不对备用弧盘推定未标出的混频等级。
- 2026-12-28 用[异环战力云](https://www.ntetools.com/dps/) V3.29 复算 V2.33 的队伍。依次选妮夏主 C、达芙蒂尔副 C、黑羽副 C、早雾默认档案，都用 80 级、混频 1。四把弧盘依次为 e8=Q#、月的对跖点、罪与罚、好狗狗走四方。妮夏用静谧山庄与暴击率主词条。按 20 秒一轮，勾选倾陷伤害估算。黑羽也有主 C 模板，复核时须选副 C。
- 零觉队伍基线为 143,771.11。每次还原零觉，再只开妮夏的一个节点。按 1 至 6 顺序测得 155,614.49、144,282.27、150,189.86、151,844.07、143,771.11、149,159.87。按 5、2、6、4、1、3 换序复算，逐项与原版一致。5 觉的生存效果不折算成增伤。这组模拟和视频装备表各用自己的基准。

#### 分发、缓存和补查

- 阶段一不取攻略。阶段二只处理已有官网开放记录及同名档案的角色。优先读随包文件。尚未内置时，从本项目 `raw.githubusercontent.com/Kaga33/astrbot_plugin_game_card/main/data/guides/nte/` 按中文全名取单份 JSON，限 32 KiB，超时 5 秒。只读取规定字段，来源网址由代码按固定站点和合法 ID 生成。用户查询不采集社区帖子、不执行页面脚本。
- 校验失败或断网时，对 `games/nte/cache/guides/` 中的旧记录重做身份与结构校验，无法通过时沿用其他合格来源或待补档案。后续角色需要维护者完成复核并将同名记录纳入主分支。只有使用这个机制的插件版本才能读取该记录。
- `meta.cn_guide_revision` 跟踪内置记录内容。升级带来同名新记录时可越过旧档案的四小时查询冷却。普通缺项仍按原间隔补查，完整卡纯换样式继续离线重绘。已有攻略转到其他来源时同样检查对比测算、配队和图标覆盖，不能降级。待补档案即使开启宽松推送也不发。

- **旧版面板迁移**。同名毕业目标按对应弧盘分别显示。旧版 Exe 的英文计算过程可在展示时收起。更新时须核对同一来源、编号、属性和弧盘类型，确认上游返回有效空词条且新面板已补齐，才将撤下的旧主副词条另存到 `cartridges.legacy_stats`。请求失败、身份不符、手工改过或无法逐项保留时继续保护旧卡。

## 6. 《原神》（`genshin`）

### 6.1 国服角色与开放状态

- [观测枢](https://baike.mihoyo.com/ys/obc/channel/map/189/25) 使用 `act-api-takumi-static.mihoyo.com/common/blackboard/ys_obc/v1/home/content/list?app_sn=ys_obc&channel_id=25`。结合米游社养成计算器 `POST https://api-takumi.mihoyo.com/event/e20200928calculate/v1/avatar/list`，逐页请求 `page`、`size`、`is_all=true`、`lang=zh-cn`，验证总数。不携带 UID。核对角色名、元素、武器、星级、图鉴链接和可养成记录。预告标记仍在或证据不齐时保留目录条目，暂缓查卡和推送。
- 图鉴号和游戏角色号分别存为 `entry_id` 和 `avatar_id`。[雷电将军](https://baike.mihoyo.com/ys/obc/content/2404/detail) 分别为 `2404` 和 `10000052`。旅行者按实际头像、条目号、元素与男女编号对应，不按目录排列顺序推断。奇偶的通用档案在计算器中按元素重复，图鉴未确认的元素和星级留空。
- 详情从 `/hoyowiki/genshin/wapi/entry_page?entry_page_id=…` 读取，使用 `x-rpc-wiki_app: genshin` 和 `x-rpc-language: zh-cn`。核对上线状态、角色目录、档案名称、属性和武器后解析天赋、命之座及突破。用计算器给出的命座真名定位阶数，缺行不前移。可从 [Yatta 简中详情](https://gi.yatta.moe/api/v2/chs/avatar/10000052) 补充同编号说明、透明立绘、徽章和材料，角色不符时弃用该来源。

- 祈愿立绘使用 Yatta 的角色素材名。先在简中 `avatar` 词典按游戏角色号复核姓名、英文名、星级、元素、武器和 `icon`，再派生立绘 URL。详情与目录矛盾时仅用已核实的国服页面。纳西妲的图鉴号为 `5111`，角色号为 `10000073`。

### 6.2 推荐与材料

- [BWIKI 攻略](https://wiki.biligame.com/ys/雷电将军/攻略) 使用共享限速并一次请求 `prop=wikitext|text`。验证攻略页名和施工状态，只取默认流派的明确加点、武器、圣遗物搭配与词条。保留“不升级”“可选升级”“≥”等原文。武器类型和星级由观测枢武器目录核对，图鉴推荐仅补有依据的项目。
- [Genshin-Builds](https://genshin-builds.com/cn/character/nahida) 核对面包屑、角色路径、四名队员的中文名和元素。从同一队员的链接提取定位和示例命座。优先看配装流派，档案里的通用定位无法代表各套玩法。遇到明确的主输出、副输出或辅助配装，先筛选相同定位再取至多四支队。未标明命座时不补零命。来源不可用时保留 BWIKI 明列的完整队伍。旧档只存人名时需重新核实，暂不展示这部分推荐。
- BWIKI 的上场流程仅在定位与配装相符、四名不同角色依次明确上场且包含本人时可用。冻结挂水须核对队伍主题、本人为水系辅助及队内冰系成员。旧档缺少主题依据时先收起推荐再复核。
- 90 级属性表中同名的基础数值与突破百分比分栏保存。攻击力只取明确的无武器数值或单个纯数值。旧表丢失白值时收起该栏，按需补查。原神与星铁的链接保留正文，昵称使用对应游戏的主角称呼，性别分支只按已核实的主角形态选择。
- 国服表和 Yatta 逐阶核对六次突破、三个天赋的九次升级。两份完整明细冲突时暂缓这一组，禁止均分总数。旅行者突破不套用首领材料，火旅行者的高等级天赋单独核实。实测雷电将军六阶突破需 420,000 摩拉，三项天赋从 1 至 10 合计 4,957,500 摩拉，不含角色经验和升级所需摩拉。
- 旅行者的同元素 BWIKI 攻略允许以多义词导航开头，仍校验标题、已开放形态和国服技能。观测枢的武器、圣遗物分别检查所有可见推荐表。某类装备已按元素分栏时，只接受唯一的对应元素表。冰系辅助流派按同页明确引用，最多另读一名已开放站场角色的 BWIKI 攻略。核对辅助定位、技能和四人上场流程，同一位置的明确备选分别列队。每步只允许一人上场，效果说明可以提及其他队员。Genshin-Builds 只补同一队的示例命座。
- 原神与星铁的本次双源对照保存在 `meta.material_checks`。缺少组名表示本次未完成双源核对，空列表表示一致，有差异时保留该步的项目、目标和两份用量。此前两份来源一致、本次只有单源时，须核对图鉴号、角色号、形态名与每一步用量。完全相同的组记入 `meta.material_checks_retained`，其他资料可照常更新。提交前与磁盘上的最新卡片再比一次。连续单源刷新也不能改写旧用量。
- 在线更新角色卡时才复核差异。每处差异都须支持同一张完整表，不能拼接。`meta.material_verification` 中的指纹覆盖角色编号、材料组、原始分歧、复核方法、复核用量和整组逐级明细。缺少指纹或任一级被改动时暂停该组。图标、合计行排序不参与指纹计算。手工恢复须明确提供该组全部明细并与合计相符。
- 原神调用 `POST https://api-takumi.mihoyo.com/event/e20200928calculate/v3/batch_compute`，不传 UID。按角色号和元素确定形态，以国服目录的技能名称、技能号和 `group_id` 核对。每个差异步骤单独占一个 `items` 条目，同一条目重复技能组会导致多级用量相互覆盖。每组最多查六处差异。天赋核对该级的全部费用。跨突破门槛只查一级，剔除经验书和混合摩拉，双方已一致的突破摩拉才可保留。

## 7. 《崩坏：星穹铁道》（`hsr`）

### 7.1 国服角色与开放状态

- 使用 `act-api-takumi-static.mihoyo.com/common/blackboard/sr_wiki/v1/home/content/list?app_sn=sr_wiki&channel_id=18` 和 `GET https://api-takumi.mihoyo.com/event/rpgcalc/avatar/list?lang=zh-cn&page=1&size=200`。核对角色、属性、命途、星级、等级上限和 `is_forward=false`。只有目录无预告且国服计算器明确可养成时才放行，海外站的时间和角色建页均不作为开放依据。
- [开拓者笔记](https://bbs.mihoyo.com/sr/wiki/content/2300/detail) 从 `/common/blackboard/sr_wiki/v1/content/info?app_sn=sr_wiki&content_id=2300` 获取黄泉，游戏编号为 `1308`。不要用相同编号请求通用 HoYoWiki 路径，实测可能得到另一款游戏的非角色页面。核对 `rpg_new_tmp_content` 中的角色类型、`avatarId`、`trace_graph.roleId`、命途与属性。
- 白露的国服图鉴条目 `564` 中 `avatarId` 为 `0`。仅在已开放、唯一行迹图的角色号与命途均匹配、国服筛选项明确给出相符的属性、命途及星级时接受零值。缺号或非零编号冲突继续拦截。
- 开拓者有些详情抬头仅含命途，性别需同时核对摘要和角色编号。三月七（1001）与仙舟三月七（1224）按属性、命途分卡，晋阶共用。部分技能的名称位于 `subList[].subTitle`。已强化角色采用整组 `pointsEnhanced`，星魂取加强后的效果，奇缘星魂单列。

- 以同一份国服详情的强化开关选择行迹和星魂。没有分版标记的官方说明可直接使用，分版说明须能唯一确定对应段落。强化后的资料缺行时不以无版本标记的社区旧说明填补。

### 7.2 推荐与材料

- [Prydwen](https://www.prydwen.gg/star-rail/characters/acheron) 读取 RSC 载荷，用 [Yatta 简中详情](https://sr.yatta.moe/api/v2/cn/avatar/1308) 与分游戏的角色、光锥、遗器词典对照编号、命途、属性和简中名称。空载荷或暂时错误退避，404 快速退出。国内表格只补明确列出的推荐和队伍，缺加点不猜排序。命途图标来自 [StarRailRes](https://github.com/Mar-7th/StarRailRes/tree/master/icon/path)。
- Prydwen 的并列主词条保留选项和比较符号。缺槽时只接受完整且与已有选项及顺序相符的国服表。行迹天赋节点附带助战技说明时，仍须确认只有一份实际升级消耗，不能把助战技单独累加。
- 六次晋阶按国服逐阶消耗核算。行迹采用同一角色逐级表，分别计算普攻、三个主要技能、额外能力与属性加成，记忆和欢愉另算适用技能。忆灵技能和天赋分别位于 `servantSkills.skills` 与 `servantSkills.talents`。缺逐级明细时不从总量反推。
- 物品词典补查仅在已有逐级表且词典缺少物品时使用。向 `https://api-takumi.mihoyo.com/event/rpgcalc/compute?game=hkrpg` 提交不含 UID 的公开计算参数。核对物品 ID 集合与行迹用量后只补中文名称和图片。实测黄泉的行迹合计与国服计算器的 9 种物品数量一致。晋阶按各阶明细核对，流梦阀门为 6 + 9 = 15，未采用有差异的汇总值 16。
- 晋阶非货币材料冲突时，先经国服 `rpgcalc/avatar/detail` 复核已开放角色，再调用上述计算器，只跨过争议晋阶的一级。响应不回显角色号和等级，须用组表时的物品词典逐项核对编号、中文名称和已知分类，再检查用途及数量。不能靠数量相同判断物品身份，也不能从升级总额反推晋阶费用。
- 遐蝶的忆灵天赋节点含同名同图的攻击说明，按唯一的逐级费用表计一次。Prydwen 加点栏允许 Memo 缩写，技能图从网址路径核对角色编号，版本参数和页内锚点不参与。图标编号不明或命途不符时舍弃这份加点建议。
- 仅信用点有差异时，使用 StarRailRes 的[角色表](https://github.com/Mar-7th/StarRailRes/blob/master/index_new/cn/characters.json)和[六阶晋阶表](https://github.com/Mar-7th/StarRailRes/blob/master/index_new/cn/character_promotions.json)核对。须对应同一角色号、中文名、星级、命途和属性，并检查六阶材料编号、数量和其余费用。两份索引成对读取，核对后本地缓存四小时。该社区表不代表国服计算器的独立金额确认。

## 8. 历史实测汇总表（2026-12-07）

| 游戏 | 数据源 | 角色/层级 | HTTP 状态 | 关键限制 / 备注 |
| :--- | :--- | :--- | :--- | :--- |
| `wuthering_waves` | `api.kurobbs.com/.../getPage` | Layer A 目录 | `200 OK` | 免登录，~117KB JSON |
| `wuthering_waves` | `wiki.kurobbs.com/mc/item/{id}` | Layer A+B 详情 | `200 OK` | Playwright 拦截 `getEntryDetail` |
| `zzz` | `act-api-takumi-static.mihoyo.com/.../home/content/list` | Layer A 目录+字典 | `200 OK` | 免登录，~716KB 一次拉全角色/音擎/邦布/驱动盘 |
| `zzz` | `act-api-takumi-static.mihoyo.com/hoyowiki/zzz/wapi/entry_page` | Layer A 补充详情 | `200 OK` | HTTP GET，核对国服编号与 `x-rpc-wiki_app`，立绘优先使用 HoYoWiki |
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
