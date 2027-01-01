# 数据流与表职责

本文档说明一条新闻在系统中的完整流转路径、每张表的职责，以及不能随意改动的契约级约束。

**这份文档的目的是补充代码读不出来的信息。** 表结构本身看 `database/schema.sql`；本文只写"为什么是这样"和"什么不能动"。

---

## 一、主干流转

一条新闻从抓取到报送，经过以下阶段。每个阶段对应一个 CLI 命令，由计划任务按顺序调用。

```
                    [抓取]
raw_articles ──────────────────────► crawl
     │
     │ 关键词初筛 + 去重指纹
     ▼
filtered_articles ─────────────────► crawl（同一步内完成）/ hash-primary
     │
     │ 选出代表文章（同一事件多篇报道 → 一篇主文）
     ▼
primary_articles ──────────────────► score
     │
     │ 生成摘要、情感、地域、外部重要性
     ▼
news_summaries ────────────────────► summarize / enrich-summary
     │                                geo-classify / external-filter
     │
     ├──────────────┬─────────────────┐
     │              │                 │
     ▼              ▼                 ▼
manual_reviews   shift_reviews    submission_
（管理员复核）    （值班编辑复核）   duplicate_matches
     │              │              （与历史报送比对）
     │              │ 管理员采纳
     │◄─────────────┘
     │
     │ 人工采纳、编辑、定稿
     ▼
（实际报送稿由人工发出，系统内不留记录）


另一条独立入口：

submitted_reports ──► submitted_report_items ──► 回链到 news_summaries
（人工粘贴已报送的稿件）      （逐条拆分 + 相似度回链）
                                  │
                                  └── 反馈条目与更早综报/晚报条目比对
                                      └──► submission_item_duplicate_matches
```

---

## 二、流水线各阶段

### 阶段 1：抓取（`crawl`、`crawl-epapers`）

**写入**：`raw_articles`、`filtered_articles`

来源分两套互斥的集合，各有自己的入口：

- **每小时来源**（`crawl`，主流水线的一部分）：集合来自 `app_settings.crawl_sources`，
  抓取顺序固定为 `SOURCE_CATALOG` 的目录顺序；设置写入与运行时读取都会规范化为该
  顺序。账号型来源只读取 `crawl_accounts` 中启用的行。流水线启动时读取一次业务配置，
  整轮不随控制台修改而变化；单次 `--sources` 仅覆盖本轮来源列表，并按命令行给定的
  顺序执行。
- **电子报**（`crawl-epapers`，独立的 `EduNews_Epapers` 计划任务）：日报/晚报/周报的
  电子版不按小时更新，而是一天固定五轮（08:00、12:00、16:00、20:00、00:00）抓「站点
  当前这一期」。启用集合来自 `app_settings.epaper_sources`（有序列表，允许为空 = 全部
  关闭，由设置页「数据源 · 电子报」的开关维护），同样按 `SOURCE_CATALOG` 目录序抓取。
  新登记的电子报默认不启用，由用户在设置页打开，不需要新脚本或新计划任务。

**电子报任务只做抓取，不跑评分/摘要。** 后续步骤按状态直接查「待处理」文章，没有
行级认领机制；两个进程同时跑处理步骤会重复调用大模型、并发写同一行。主流水线靠自己的
锁文件保证同一时刻只有一个处理进程，所以处理只能留在主流水线这一个入口。电子报任务
抓进 `raw_articles` 的文章由下一轮主流水线（每 15 分钟）接手。电子报时间点与主流水线
整点重合没有问题：两边抓的来源不重叠，且电子报只做抓取。

电子报里「当天这一期还没上线」不是故障：北京日报只抓当天刊期，00:00 那一轮几乎必然赶在
当天电子版上线之前，抓取流程只记一行「北京日报 YYYYMMDD 期尚未上线」并跳过该来源，
不计入失败来源；网络错误、5xx 与页面解析失败仍按真正的故障计入
`pipeline_runs.artifacts.crawl_failed_sources`。北京晚报（及同平台的北京商报、北京青年报、北京城市副中心报）、劳动午报、中国教师报、新京报抓的是
「站点当前最新一期」（北京晚报等四家跟随 `paperindex.htm` 的跳转、新京报跟随首页 meta refresh
后读该期 `data.json`、另外两家跟随各自的最新期入口），不存在这个问题；非出版日只是重复检查同一期，靠 `article_id` 幂等去重。
北京晚报（及同平台三家）每期的纯图片版面（广告、电视节目预告、答案页等）没有文字正文，按纯文字流水线
的口径正文留空写入，不算抓取失败。

**教育关键词闸门**：正文写入 `filtered_articles` 前，会对正文做大小写不敏感的
子串匹配，词表来自 `app_settings.education_keywords`（随业务配置整轮冻结）。
未命中任何关键词的文章不写入 `filtered_articles`，也就不进入后续所有流程；
命中的关键词本身随行记录到 `filtered_articles.keywords`。这个词表在校验层
禁止为空——空词表等于全部放行，且不会报错，因此被显式拒绝。

各来源 adapter 抓取列表页后写入 `raw_articles`，同时做关键词初筛，命中的写入 `filtered_articles`。

账号名称由控制台解析并写入 `crawl_accounts.display_name`；抓取流程本身不回写账号名。头条优先使用、腾讯在官方接口失败后使用同一账号在 `raw_articles` 中最近一条非空记录的 `token → source` 作为兜底（该反查依赖 `raw_articles_token_idx`，token 无索引时每查一个账号都在数百万行上顺序扫描）；北京时间、北京号、新京号、中国日报和千龙网不使用这条兜底。库内兜底给不出名称时，头条用与抓取流程同款的无头浏览器打开主页取首页 feed 的来源名（纯 HTTP 拿到的主页是空壳、feed 接口返回非 JSON，这条路不能省）；头条已有名称时不再为复核现成名起浏览器。中国日报的"账号"是栏目列表页 URL（`normalized_identifier` 与 `profile_url` 是同一个规范 URL），名称取栏目页标题并剥掉站点后缀（如「地方资讯 - 中国日报网」→「地方资讯」）；千龙网的"账号"同为栏目列表页 URL（beijing / edu 等子域名，根路径合法），名称直接用栏目页标题（如「千龙网-教育」）；新京号的"账号"是 `https://m.bjnews.com.cn/mp/<xjh_id>` 号主页，`normalized_identifier` 存数字号 ID，名称取号信息接口的 `institution_name`（失败回退主页标题），正文由文章列表接口一并返回，不需要再请求详情页；新京号来源下还可以加新京报栏目，"账号"是 `https://m.bjnews.com.cn/column/<column_id>.html` 栏目页（控制台也接受栏目分享链接 `api.bjnews.com.cn/api/v101/news/column_qrcode.php?column_id=<id>`），`normalized_identifier` 存 `column:<column_id>`（带前缀以免与数字号 ID 撞名），名称取栏目页标题；栏目列表接口不带正文，稿件在列表阶段逐篇请求详情页补正文，详情失败的稿件本轮不写 feed 行、下轮重试。号与栏目的稿件 `article_id` 同为 `xinjinghao:<uuid>`，同一篇出现在两处自然去重。`token` 还承担头条和腾讯账号首次抓取的无状态判据：本轮启动时只读取一次 `raw_articles` 中的非空 token，尚未出现的账号仅抓第一页且最多抓取 `CRAWL_FIRST_RUN_LIMIT` 条；只要列表行成功写入，后续轮次就恢复原有连续命中停止逻辑。该判据不写回 `crawl_accounts`，账号停用后重启或删除后重加也不会被误判为首次抓取。

头条「小视频」详情接口的 `content` 只有视频播放器 HTML，`html_to_markdown` 后是 `视频加载中...`，没有文字正文；可用的文案只在 `title`（有的来源把整篇写成 `【标题】正文`，标题前还可能有 `#话题`）。`http_toutiao.build_detail_update` 在正文恰为这个占位符时把文案写进 `content_markdown`：有显式 `【标题】` 且后面还有正文的，拆成短标题与正文（前导 `#话题` 留在正文里）；没有显式标题的文案无法可靠拆标题，保留原 `title`、整段文案作为正文。这样只查 `content_markdown` 的教育关键词闸门才能看到真实文案；不处理的话稿件会一直留在 `raw_articles`（`detail_fetched_at` 已写，不再自动重抓），在检索里显示「仅抓取未入库」，进不了筛选控制台。

`raw_articles` 的抓取分两步：先写列表信息（`upsert_raw_feed_rows`），再补正文（`update_raw_article_details`，同时写 `detail_fetched_at`）。

> **`detail_fetched_at` 标记「详情是否成功抓过」。** `crawl` 的详情补抓只挑「正文为空且 `detail_fetched_at` 为空」的行：抓取失败（5xx、超时、解析报错）不会写这一列，下一轮自动重试；已经抓过但正文确实为空的稿（例如晚报的纯图片版面、只有视频的页面）写了这一列，不再反复抓。头条、腾讯等按 `existing_ids` 在列表阶段跳过已入库稿的来源，靠 `get_recent_raw_ids_pending_detail` 把**入库（`created_at`）6 小时内**仍「正文为空且 `detail_fetched_at` 为空」的行从 `existing_ids` 里减掉，下一轮重新列出、补抓；过了窗口仍失败的稿不再重试（窗口即重试上限，也避免把存量空正文老稿放回列表打断连续命中停止）。任何新的入库路径都必须遵守这个两阶段约定——写正文时同时写 `detail_fetched_at`，否则该行会一直停在「没抓过」的状态，容易被当成待补抓。

### 阶段 2：去重与选主（`hash-primary`）

**读**：`filtered_articles`　**写**：`filtered_articles`（指纹字段）、`primary_articles`

同一事件常被多家媒体报道。这一步用 simhash 分桶找出相似文章，从中选一篇作为"主文"写入 `primary_articles`，其余标记 `primary_article_id` 指向主文。

`simhash_band1..4` 是为了加速相似度查找而拆出的分段索引，由 `simhash_bigint` 派生。

### 阶段 3：评分（`score`）

**读写**：`primary_articles`

对主文打相关性分。评分前的第一道检查是**全局排除名单**：词表来自
`app_settings.score_exclusion_keywords`（有序数组，元素为非空字符串，空数组
表示不排除任何文章）。标题、正文、已有关键词三个文本源中任意一个包含排除词
即命中——子串、大小写敏感，与加分词典的匹配语义完全一致。命中即淘汰：不计算
关键词加分、不调用模型评分、`status` 写为 `filtered_out`，也不进入
`news_summaries`。优先级从高到低为 **排除名单 > 加分词典 > 阈值跳过 > 模型
评分**：同时命中排除词与加分词时以排除为准，同一篇文章不会因为加分足够而
逃过淘汰。

排除检查通过后，关键词加减分基于同样的三个文本源计算，词表来自
`app_settings.score_keyword_bonuses`（有序列表，加分按配置顺序记录进
`matched_rules`）；空列表表示不加分，代码里没有兜底词典。如果模型原始分即使
达到上限 100，加上净关键词分后仍低于 promotion 阈值，则不调用模型，直接写为
`filtered_out`。这只省略不可能改变结果的模型调用，不改变最终筛选集合。

被排除的文章约定为：`score = NULL`、`raw_relevance_score = NULL`（没有参与
打分，区别于阈值跳过写实际净分），`keyword_bonus_score = 0`、
`matched_rules = []`（排除发生在加分计算之前，省掉一次匹配）。
`score_details.excluded_rules` 按名单顺序记录命中项（`rule_id =
"exclude:<关键词>"`、`label` 为关键词），并以 `llm_skipped = true`、
`skip_reason = "keyword_excluded"` 标记；不写 `news_summaries`。

其余未经模型评分的行（加分不足阈值）约定为：`raw_relevance_score = NULL`，
`keyword_bonus_score` 和 `score` 都写实际净关键词分；`score_details.matched_rules`
保留完整命中规则，并以 `llm_skipped = true`、`skip_reason =
"keyword_bonus_below_threshold"` 明确区别于模型实际判出的低分。其余文章仍由
模型原始分加关键词分得到 `score`，`score_details` 继续保存各组成部分，便于事后
追查。

### 阶段 4：摘要与富化（`summarize`、`enrich-summary`、`geo-classify`、`external-filter`）

**写入**：`news_summaries`

这是全系统信息最密集的一张表。四个生成/富化步骤和后续报送查重分别填充不同的字段组：

| 步骤 | 状态字段 | 主要产出字段 |
|---|---|---|
| `summarize` | `summary_status` | `llm_summary`、`llm_keywords` |
| `enrich-summary` | `status` | `sentiment_label`、`sentiment_confidence`、`llm_source` |
| `geo-classify` | `external_importance_status`（见下方注意） | `is_beijing_related`、`is_beijing_related_llm`、`beijing_gate_raw` |
| `external-filter` | `external_importance_status` | `external_importance_score`、`external_importance_raw` |
| `submission-dedup` | 无独立状态字段 | `dedup_embedding`、`dedup_embedding_model`、`dedup_source_hash`、`dedup_embedded_at` |

前四个生成/富化步骤各有独立的 `*_attempted_at` 和 `*_fail_count`，用于重试控制和失败隔离——**某一步失败不会阻塞其他生成/富化步骤**。`submission-dedup` 的四个字段是可重建缓存，不承担流水线重试状态。

> **`news_summaries.is_beijing_related` / `sentiment_label` 从此只由流水线写入。** `geo-classify` 写 `is_beijing_related`、`enrich-summary` 写 `sentiment_label`；人工审阅页的换组不再改写这两个全局字段，只写工作区自己的分类覆盖值（见第三节）。库里已有的值可能混着 2026-11 之前人工换组的结果，**不做回填或还原**。人工工作区看到的「生效分类」= 本工作区覆盖值（若有）否则这两个全局值。

`geo-classify`、`external-filter`、`summarize` 的 `*_fail_count` 只统计与该篇文章相关的失败。系统性 LLM 错误（不可重试的 4xx、额度/计费、请求发出前的配置类错误）与文章数据无关，**不写入这三个计数**，也不会触发达到上限后的状态变更（按北京放行 / 标 `external_filtered` / 标 `failed`）；文章保持原待处理状态，下一轮继续请求。**429 限流**（请求层已按退避/`Retry-After` 重试过仍被拒）同样不计入这三个计数——限流是接入点侧的瞬时负载，计入会让一波限流把稿件误标 `external_filtered`（分数 NULL、不再导出）、标 `failed`（再也不进后续流程），或在 `geo-classify` 按「默认北京」放行（京外稿错进京内组）；这类失败只记日志，文章保持待处理（`summarize` 同样退回 `mark_attempt` 的预加）。`summarize` 的 `mark_attempt` 在提交请求前就把 `summary_fail_count` +1（同时用作认领），遇到系统性错误或 429 限流会退回这次预加（仅当行仍是 `summary_status = 'pending' AND status = 'pending'` 且计数 > 0），因此该字段最终仍反映真实的文章级失败次数。

`external-filter` 与 `geo-classify` 的提示词正文来自 `prompt_revisions`：控制台每次保存
追加一个 revision，流水线启动时按 key 取最大 revision 并冻结到本轮运行；数据库里没有
该 key 时回退 `config/prompts` 文件。四个评分提示词实际使用的版本写入
`news_summaries.external_importance_raw.prompt_version`，`score_feedbacks` 与聚类反馈
统计按 `prompt_key + prompt_version` 关联——因此**同一 key 的 revision 只增不复用**，
旧反馈不会错绑到新评分。京内判定不写 `prompt_version`，其 revision 只用于回看与恢复。

控制台的「试跑」是只读探针：按 `article_id` 读取该行 `news_summaries` 的标题、来源、
摘要、正文、情感、京内外与 `score_details`（加分命中词），用编辑器当前内容或不保存的草稿
调用对应 LLM 步骤，然后把分数/判定、阈值、原始输出与文章当前生产结果回显给管理员。
它**不写 `news_summaries`、不写 `score_feedbacks`、不改变文章状态**，因此可以反复试跑。

### 夜间评分提示词自动优化（`optimize-prompts`）

四个评分提示词（`external_positive` / `external_negative` / `internal_positive` /
`internal_negative`）各有一轮独立的夜间优化，京内二次判定不参与。每轮只处理
“一篇文章 + 一个期望方向 + 一个达标判据”的案例，来源只有两类：

| 来源 | 取数口径 | 方向 | 达标判据 |
|---|---|---|---|
| 评分标注 | `score_feedbacks`，`feedback_type` 为 `too_low` / `too_high`；按 `updated_at` 进窗口，不区分标注人；同一篇多条取最新 | 调高 / 调低 | 回放分 ≥ min(标注时分数 + 10, 100) / ≤ max(标注时分数 − 10, 0) |
| 报送存档 | `submitted_report_items.link_status = 'matched'` 且 `article_id` 非空；按 `link_matched_at` 进窗口；综报、晚报、反馈三类报别都算 | 调高 | 回放分 ≥ 该提示词的达标线（默认 `internal_positive` 50 / `external_positive` 75 / `external_negative` 60 / `internal_negative` 60，分别对齐各自档位边界；可用环境变量 `PROMPT_OPTIMIZER_SUBMITTED_FLOOR_<提示词>` 覆盖，见 `env_reference.md`） |

归属按文章评分时实际使用的 `news_summaries.external_importance_raw.prompt_key`
（评分标注用自身 `prompt_key` 列）。同一篇文章同时有标注和存档时**以标注为准**；
两类案例合并后按事件时间取最近 90 条。没有正文或不在 `news_summaries` 的文章跳过并计数。

**窗口语义**：当期窗口起点 = max(该提示词当前 revision 的 `created_at`, 当前时间 − 30 天)；
数据库无该 key 的 revision（文件回退）时取 30 天。标注按 `updated_at`、存档按
`link_matched_at` 判定是否在窗口内。保存任何新版本（人工或自动）都会自然重置窗口。
当前版本第一次回放已达标者直接进入参照集 R（窗口内外都算，不再二次确认）；窗口内
第一次回放不达标的案例**进入 T 之前用当前版本再打一次确认**——两次都不达标才进入
待修正集 T（T 案例衡量涨幅的“原分数”取两次中更接近达标的那次，调高取较大值、调低
取较小值，防止把一次偏低的抽样当作起点），一次达标一次不达标视为分数波动、归入忽略
并写 `skip_reason`（不进 T 也不进 R）；确认回放出错或解析不出分数按当前版本回放失败
同样归入忽略。窗口外且不达标者照旧忽略、不确认。

**波动容差与二次确认**（2026-10-31 生产库实测：约 90% 文章同版重打的最大分差在
0–4 分、5–9 分近乎空档）：一个案例的分数只有朝某方向**变动至少 5 分**（`NOISE_BAND`）
才算“真的变了”，修好与改坏都以此为前提。算修好 / 改坏之前各有一个二次确认触发点：
T 案例候选第一次回放同时“达标且相对原分数涨幅过容差”、R 案例候选第一次回放同时
“不达标且相对当前分朝相反方向跌过容差”时，用候选版本再打一次，**两次都满足**才计
修好 / 改坏；只有第一次满足的记为“波动”，不计入。三个触发点（进 T 前、算修好前、
算改坏前）都只对会影响判定的案例补打，确认回放同样并发执行并计入 `model_calls`。

T 非空时才调用「提示词优化」LLM 步骤。模型只返回 1–3 处 `old → new` 精确文本替换，
由代码套用，`old` 必须恰好出现一次，改动量按去掉公共前后缀后的实际新增/删除字符数
累计（新增一个 240 字锚点后的 162 字只算 162 字）；再用候选版本回放 T 和 R，全部分数
可解析（任何候选回放含确认回放解析不出分数都计入未解析并使整次检查不通过）、T 至少
修好一半且至少 1 条（按条数）、R 改坏条数 ≤ max(1, ⌊|R|×10%⌋)（按条数）且**少于修好
计权分**才算通过——计权只用在“改坏须少于修好”这一条：评分标注来源每条修好记 2 分、
报送存档记 1 分（人工标注是更强的证据），另两条门槛仍按条数计。
不通过时把失败原因回传模型重试一次；每个提示词每晚最多两次尝试。模型输出格式不合格
（JSON 解析失败、字段类型错误等）按一次失败尝试处理，同样重试一次；`note` 超过 200 字
直接截断。只有网络、超时等调用本身的失败才直接记为 `error`。当前版本回放单条出错
（异常或解析不出分数）的案例归入忽略并写 `skip_reason`，不进入 T/R 或检查。

**只读回放**：回放复用 `fetch_prompt_test_article`、`ExternalFilterCandidate`、
`call_external_filter_model` 与 `parse_external_filter_score`，只读
`news_summaries`，不写文章分数、不写评分标注、不改变文章状态，也不重打已有文章。
当前版本、确认回放与每次候选版本的回放都用线程池并发执行；结果按案例对应回填，
案例与 T/R 顺序、检查结论与串行执行一致。新版本只影响此后新打分的文章。

正式运行（非 dry-run，无论是否生成版本）在 `prompt_optimization_runs` 写一行：结果、起止时间、
窗口起点、基准/新版本 id、模型、每条案例明细、每次尝试的改动与检查结论、错误信息。
案例明细除首次回放分数外还带两次确认回放的分数（`current_confirm_score` /
`candidate_confirm_score`，没打的为空）与每条的最终判定 `fix_state`（修好 / 改坏 /
波动 / 未变化），检查结论带修好计权分与波动条数；历史运行记录没有这些字段，控制台
展示按缺失容错。该表是“为什么改 / 为什么没改”的**权威展示与校准依据**，但不参与业务
判定；历史版本本身仍以 `prompt_revisions` 为权威。自动版本与「初始文件版本」的
`created_by_user_id` 都为空，控制台只能通过运行记录的 `new_revision_id` 关联识别自动
版本，**不得给 `prompt_revisions` 增加来源列**。

`--dry-run` 只做预览：读当前版本、窗口与案例，执行预检；预检不通过时再逐条读取文章
统计缺正文/不在摘要库的跳过数，然后停止。它**不调用评分模型、不调用优化模型、
不写版本、不写运行记录**，结果值为 `preview`（仅用于 CLI 汇总与返回值，不写数据库）。

八个 LLM 步骤的模型与 reasoning 开关由 `app_settings.llm_models` 提供。分区没有
顶层 `default`：默认模型归各接入点（`llm_endpoints` 每个接入点的必填
`default_model`）。每一步按「所选接入点 + 步骤填写」解析出最终模型：接入点取
`endpoint`（为 `null` 时取 `llm_endpoints.default`），模型取 `model`（为 `null`
时取该接入点的 `default_model`）。合法组合只有三种——双 `null`（跟随默认接入点
的默认模型）、接入点 + 空模型（用该接入点的默认模型）、接入点 + 模型（显式
组合）；「无接入点、有模型」被校验拒绝，因为模型名只在某个服务商处有效，不固定
接入点的话，切换默认接入点时这一步会拿着别家格式的模型名调用。reasoning 则始终
使用该步骤的明确布尔值。解析后的具体模型与最终接入点 key 照旧进入
`pipeline_runs.config_snapshot`。

每个 LLM 步骤的 `endpoint` 字段（`null` 表示跟随默认接入点）指向
`app_settings.llm_endpoints` 分区中的接入点：接入点保存服务地址 `base_url`、Key
所在的**环境变量名** `api_key_env`（Key 本身不进数据库）、`api_style`
（`openrouter` / `thinking`，决定 reasoning 请求体写法与归属 header）和必填的
`default_model`。读取兼容历史数据：`endpoint` 字段缺失按 `null` 处理。
`llm_endpoints` 或 `llm_models` 保存时会统一做模型实测：任一步骤保存前后解析出的
「接入点 + 模型 + reasoning」变化，或所用接入点的连接信息（`base_url` /
`api_key_env` / `api_style`）变化，就实测该组合（相同组合只测一次）；新增接入点
或 `default_model` 变了的接入点即使暂无步骤引用也实测一次默认模型，任一失败整次
保存被拒绝。步骤级实测带上该步骤真实请求的固定参数（`response_format`、
`temperature`，由各步骤 adapter 的 `request_extras` 构造——真实请求也用
它拼请求体，额外参数只有这一份定义），避免「实测通过、跑到这一步才因
参数不被支持报 400」；接入点级实测
（暂无步骤引用的接入点）没有步骤可依，用不带这些参数的简单探针。

主机白名单检查与结构校验是分开的：读取已保存配置的路径（设置页负载、保存
`llm_models` 时解析旧接入点、流水线 `load_business_config`）只做结构校验，
不因主机不在白名单而失败；设置页负载的 `endpoints` 里带 `configured_api_key_envs`
（服务器当前已配置的 Key 环境变量名，只有名字、绝无值）与每个接入点的
`host_allowed`，前端据此判断任意变量名配没配、把白名单外的接入点标红。
只有保存 `llm_endpoints` 时才要求待保存的每个接入点都在白名单内；流水线加载时
失败半径按「是否有步骤在用」收窄——被使用的白名单外接入点让加载失败，
没人用的只记警告。白名单外的主机在任何路径上都不会收到请求：
`post_chat_completion`（传输层）与保存实测、「测试」按钮的探针都在发请求前拦截。

`llm_source` 表示模型识别出的发布/署名媒体名称。来源响应完成既有格式清洗后，只有长度不超过 64 个字符的结果才会进入来源名称归一化；归一化依次剥离一次渠道后缀、再按整串全等规则替换别名，规则来自 `app_settings.source_aliases` 分区（suffixes 为有序列表，剥离只发生一次；aliases 为整串映射），处理后的值才写入数据库。超过 64 个字符的内容视为模型未按格式返回，必须整体丢弃并写入 `NULL`，不得截断保存。来源为空时，导出与人工复核界面回退使用抓取来源。归一化结束后，识别结果还会与同一分区的回退名单（`fallback_names`）比较：归一化前与归一化后的名称任一与名单项整串全等（大小写、符号都不做归一），该识别结果不保存、直接写入 `NULL`，后续展示自然回退到抓取来源；判断在写入时完成（`enrich-summary`），读取路径不感知名单。

京内本地判定（`geo-classify` 的本地路由与 `geo-tag` 回填）使用
`app_settings.beijing_keywords` 分区的词表，对摘要、标题、正文做小写化后的子串
匹配；命中即进入 Beijing Gate 或直接标记京内，未命中判为京外。这个词表在校验层
禁止为空——空词表等于把全部稿件判为京外，且不会报错，因此被显式拒绝。

> ⚠️ 新增富化步骤时，应当沿用这个模式：**独立的状态字段 + 独立的失败计数**，不要复用已有步骤的状态字段。

### 阶段 5：人工复核

分两条并行路径，见第三节。

---

## 三、双轨复核模型

这是本系统最需要理解的部分。管理员和值班编辑用**两张不同的表**，互不干扰。

审阅页的「自动排序」是**纯展示层**功能：按 市教委 → 中小学 → 高校 的固定优先级对条目标题+摘要+来源做小写子串匹配，未命中落「其他」，只在报送桶内部调整顺序，不写任何业务字段（保存的顺序值除外）。词表来自 `app_settings.review_sort_keywords`（键固定为三个类别，允许留空；查重对大小写不敏感，跨类别重复被显式拒绝——低优先级类别里的重复词永远不生效），由设置页「高级 · 自动排序关键词」维护。审阅页渲染时嵌入该分区值，分区行缺失或损坏时回退代码默认词表（与迁移种子一致），排序功能不因配置问题阻断页面。修改保存后下次点击「自动排序」立即生效，不需要重算任何数据。

### `manual_reviews` —— 管理员工作区

- 每位管理员对每篇文章各有一行，归属由 `owner_user_id` 标识；唯一约束为 `owner_user_id + article_id`
- 外部重要性过滤通过时，为当时所有在职管理员（`role = 'admin' AND is_active AND deleted_at IS NULL`）各预写一行；新管理员只接收账号创建后的新闻，不回填历史
- 状态：`pending` / `selected` / `backup` / `discarded` / `exported`。`exported` 是历史状态：原由控制台「归档」写入（旧审计事件 `manual_review.archive`），该操作已于 2026-11 移除，此后不再有新写入；已有记录保留只读，状态值不改名、不迁移。这个名字是早期自动导出脚本的历史残留，与任何自动导出行为无关，不要按字面意思清理或改写它
- `report_type` 只有 `zongbao` / `wanbao`，且**只在采纳时才有意义**——`pending` 状态下这个值不代表任何东西
- `version` 用于乐观锁，防止同一管理员的并发请求覆盖自己的新决定
- `category_override`：**本管理员工作区的分类覆盖值**，取值与前端分组键 `ReviewGroupKey` 同一套——`internal_positive` / `internal_negative` / `external_positive` / `external_negative`；`NULL` 表示跟随 `news_summaries` 的全局分类。审阅页把条目拖进另一个分组并保存时，和该条的全局分类比较：相同写 `NULL`（清空冗余覆盖、回到跟随全局），不同写分组键；**只写这一列，不再写 `news_summaries`**。覆盖值跟着工作区里的这条记录走：之后被放弃、恢复为待处理、再次采纳都保留（待处理条目在候选池与聚类视图里也按生效分类归组）
- **生效分类** = 本工作区的覆盖值（若有）否则全局分类。审阅列表、候选池、分类筛选与计数、批量放弃/恢复、清理旧新闻、聚类视图都按生效分类计算；全库文章检索（`articles_service`）、归因分析（`db_postgres_article_attribution`）与 `manual_clusters` 缓存构建（`refresh-manual-clusters` / `fetch_manual_cluster_sources`）以及流水线各 worker 仍读全局分类，不受任何工作区覆盖影响
- 人工摘要/来源（`summary` / `manual_llm_source`）只在用户实际编辑时写入：前端以「最近一次被服务端确认的值」为基准做改动判定，决定操作不再顺带把界面显示值整份写成人工值；历史数据中已有的此类副本不做清理
- 汇总审阅的「一键清空」（`POST /api/manual_filter/clear-review-buckets`）已于 2026-12-20 删除，清空列表改用「清理旧新闻」（日期选未来即覆盖全部条目）。历史说明：库里 `decided_by = 'system:scheduled_clear'` 的行，以及审计 `manual_review.clear_buckets` 事件（`after_data.trigger` 为 `scheduled` 的来自 2026-11 已移除的每周自动清空命令，为 `manual` 的来自已删除的一键清空），都属于只读历史，不清理、不改写。
- **按条件恢复**（`POST /api/manual_filter/bulk-restore`）：把当前管理员（`owner_user_id`）符合条件的 `status = 'discarded'` 行改回 `pending`。在一个事务里先 `SELECT ... FOR UPDATE` 锁定匹配行，再经 `update_manual_review_statuses_with_versions` 写入：`rank` 置空、`report_type` 走 `COALESCE`（与 `/decide` 恢复到待处理的写法一致，不真正清空该列）、`version + 1`、`decided_at` 写恢复发生时间。筛选子句与放弃列表接口共用同一构造（`_build_manual_review_filters`），保证列表、预览计数与实际恢复范围同口径；无任何条件时接口直接拒绝
- **「同一批」依赖 `decided_at` 精确相等**：放弃页可按 `batch_decided_at` 定位「同一批放弃」的条目，其依据是——同一次操作放弃的条目共享同一个 `decided_at`（带版本的更新在一条 SQL 里取同一个 `COALESCE(%s, now())`/事务时间戳，`/decide` 每个请求只生成一个时间戳）。今后新增任何批量写入路径都必须保持「一次操作一个时间戳」，否则「同一批」定位会漏条目。放弃页「最近批次」下拉（`/discarded-batches`，管理员与值班各一个端点）直接按 `decided_at` 分组返回，依赖的正是这一性质；序列化沿用原始 datetime，与放弃列表行的 `decided_at` 逐字一致，前端原样作为 `batch_decided_at` 传回。
- **「清理旧新闻」两个入口都是一次请求、一个事务**：全量筛选页的 `POST /api/manual_filter/cleanup-candidates`（按京内外 × 正负面最多 4 个分类）与汇总审阅页的 `POST /api/manual_filter/cleanup-review-buckets`（按报别 × 采纳/备选最多 4 个桶）都在同一个事务里依次锁定各分类（桶）的匹配行，再经 `update_manual_review_statuses_with_versions` 一次写入。事务内 `now()` 是同一时间戳，所以一次「清理」产生的所有 `discarded` 行共享同一个 `decided_at`，在放弃页显示为**一个**批次；任一分类（桶）失败整个事务回滚，不存在部分完成。两个接口都只写**一条**审计事件（`manual_review.cleanup_candidates` / `manual_review.cleanup_review_buckets`）。`cleanup-candidates` 每个分类的匹配条件与 `/bulk-discard` 带 `created_before`、不带关键词和细化筛选时完全相同（复用 `_build_manual_candidate_filters` 及其计数、锁定函数）；`cleanup-review-buckets` 的圈选条件是桶（报别 × 采纳/备选）加新闻入库日期早于 `created_before`（上海时区，不含当天）。`dry_run: true` 只逐分类（桶）计数不写入。撤销按 `discarded` 明细的乐观锁版本号回退：分类路径一次 `/decide` 整批回 pending；审阅桶路径按桶各调一次 `/decide` 恢复原状态（`/decide` 一次只接受一个 `report_type`）。

### `shift_reviews` —— 值班编辑工作区

- **一个班次一篇文章一行**（`shift_id` + `article_id`）
- 同一篇文章可以在多个班次里各有一行，互不冲突
- 值班编辑只能读写**自己班次**的行
- `category_override`：本班次工作区的分类覆盖值，含义、取值与写入/清空规则和 `manual_reviews.category_override` 相同——只写本班次这一列，不改 `news_summaries`。管理员查看某个班次的结果（值班结果列表、预览取数、定稿列表）时，看到的是**该班次**的生效分类，不是自己的覆盖值；聚类视图里，有覆盖值的待处理条目不参与共享缓存簇，按生效分类作为单条出现
- `finalized_batch_id` / `finalized_rank` 表示已定稿，两者必须同时有值或同时为空（有 CHECK 约束保证）
- 批量编辑采用部分更新：请求中未提交的摘要或人工来源字段保持原值；显式提交空字符串时仍按空字符串写入
- 值班编辑按筛选条件批量放弃时，服务端直接用 `INSERT ... SELECT ... ON CONFLICT DO UPDATE` 写入本表；匹配条件复用管理员候选池的统一筛选器（细化筛选五参数经 `normalize_candidate_refine_filters` 归一化后逐层透传到 `bulk_discard_shift_candidates`），但额外受班次归属约束。预览计数与实际写入走同一段匹配 SQL，保证「全部放弃」确认框里的数字与实际放弃范围同口径。该路径不读取或写入 `manual_reviews`，不覆盖已有决定或已定稿条目，也不做逐行版本校验。
- **按条件恢复**（`POST /api/duty/shifts/{shift_id}/bulk-restore`）：把当前班次内匹配筛选条件的 `decision = 'discarded'` 行改回 `pending`，同时 `rank = NULL`、`decided_at = NULL`（与 `upsert_shift_review` 中待处理的语义一致）、`version + 1` 并写 `updated_by_user_id` / `updated_at`；`report_type` 保持不变。只更新 `finalized_batch_id IS NULL` 的行，已定稿条目不受影响。返回的 `matched` 是按条件匹配到的已放弃条目数（含被跳过的已定稿行，与批量放弃的口径一致），`updated` 是实际恢复数——两者在同一条 MATERIALIZED CTE 语句里计算。匹配子句与值班放弃列表（`fetch_shift_review_items`）共用同一基础筛选构造，无任何条件时接口直接拒绝；写入后记审计事件 `shift_review.bulk_restore`。
- 同样依赖上文的「同一批」事实：值班侧「全部放弃」在同一事务内用 `now()` 写 `decided_at`，同批条目精确相等；按条件恢复后这些行的 `decided_at` 置空，自然退出批次筛选。
- 人工摘要/来源（`edited_summary` / `manual_llm_source`）只在用户实际编辑时写入：前端以「最近一次被服务端确认的值」为基准做改动判定，决定操作不再顺带把界面显示值整份写成人工值；历史数据中已有的此类副本不做清理

### 两者的关系

值班编辑先做初筛，管理员通过"送入管理员工作区"把结果导入 `manual_reviews`（`import_shift_reviews_into_manual`）。**导入时会复制内容字段**（编辑过的摘要等）与**班次的分类覆盖值**（`shift_reviews.category_override` → `manual_reviews.category_override`）：新导入、或冲突时选择「值班版本」的条目，按值班版本覆盖（值班没有覆盖则管理员这条也清空为 `NULL`）；冲突时选择「保留现有」的，管理员原有覆盖值不动。此后两张表各自独立演进。

管理员查看值班结果时，默认的「未处理」范围会重新展示在自己全量新闻筛选中已被 `discarded` 的文章，给值班编辑的采纳或备选结论保留一次复核机会。此时全量页的放弃记录只作为当前管理员自己的后台历史存在：值班结果卡片按「未处理」呈现，管理员可以直接采纳、备选或放弃，不需要先撤回原决定，采纳或备选时也不触发版本选择。只有文章已在当前管理员工作区采纳、备选或归档，或者当前管理员已在值班结果页明确放弃时，才从其「未处理」中排除。管理员驳回记录存放在 `shift_review_admin_discards`，以 `owner_user_id + shift_review_id` 唯一；接口仍以 `admin_discarded_at`、`admin_discarded_by_user_id`、`admin_discarded_by_display_name` 返回当前查看者自己的记录。切换到「全部」仍可查看该栏目的完整值班结果，栏目数字必须与当前查看者的「未处理 / 全部」范围使用相同口径。

对称地，管理员全量新闻筛选页可启用「只看值班编辑未处理」过滤：只要新闻存在一条属于未取消班次的 `shift_reviews` 记录，就视为值班编辑已处理，不区分 `decision`（包括 `pending`）；已取消班次的记录不生效，也不按新闻入库时间与班次时间窗另作判断。该过滤只在读取时收窄当前管理员的普通浏览、检索和聚类展示；开启过滤后执行「全部放弃」时，预览计数和实际写入范围必须同步收窄到当前可见的未处理新闻。`manual_clusters` 是共享缓存，固定从 `news_summaries.status = 'ready_for_export'` 中按 `created_at` 取最新 5000 条，完全不读取任何管理员的决定；展示时才与当前管理员自己的 pending 求交，未进入缓存的 pending 以 `single-<article_id>` 单条聚类兜底。

### ⚠️ 契约级约束：收录时间与班次划分统一依据 `news_summaries.created_at`

一条新闻属于哪个班次，由这个条件决定：

```sql
ns.created_at >= s.starts_at AND ns.created_at < s.ends_at
```

**因此 `news_summaries.created_at` 必须是不可变的。** 任何会更新这个字段的操作（比如 upsert 时误写 `created_at = now()`）都会导致新闻在班次之间跳动，已经做过的复核记录会对不上。

面向用户的时间展示统一称为「收录时间」，原文内容接口读取该字段。筛选页的管理员视图显示全库最新收录时间；值班编辑视图只显示当前班次半开区间内的最大值，未来班次不显示。待处理新闻的日期筛选与批量放弃也以该字段转换后的 `Asia/Shanghai` 本地日期判定，条件为严格早于所选日期（不含当天）。`publish_time_iso` / `publish_time` 与 `fetched_at` 仍按原链路入库，但不再是这两类读取用途的时间口径。

班次边界默认在 22:00（由 `duty_shift_boundary_hour` 配置）。

**班次由控制台自动续期**：控制台启动时及此后每小时，按 `duty_schedules` 补齐 `duty_shifts` 从当前班次起的 14 天（失败 1 分钟后重试），不依赖管理员打开页面；管理员打开「用户与排班」「值班汇总」时也会补一次。只补不存在的班次（`starts_at` 冲突即跳过），换班、已清除的班次不会被覆盖；自动补的行 `created_by_user_id` 为 `NULL`。轮值表某天没有有效编辑时只跳过那一天，其余照常，并在「用户与排班」顶部提示。补建的班次能看到整个时间段内的新闻，与班次何时生成无关。

---

## 四、报送存档与查重

这是一条**独立于主干流水线**的入口。

### 流程

1. 管理员在 `/submission-archive` 粘贴一份已经报出去的稿件，或白名单用户将格式完整的稿件私聊发送给飞书机器人 → `submitted_reports`
2. 系统解析拆分成条目 → `submitted_report_items`
3. 后台子进程做**自动回链**：把每个条目匹配回系统里的 `news_summaries`（标题相似度 + 正文相似度）。正文候选取值优先级为 `manual_reviews.summary`（多条时 `status = 'exported'` 的历史归档记录优先——该状态只来自历史记录，2026-11 起不再新写入，见上文 `manual_reviews` 状态说明——再按 `decided_at`、`updated_at` 取最新）→ `news_summaries.llm_summary` → `''`
4. 编辑可以确认自动候选，也可以围绕报告 `compiled_date` 检索 `news_summaries.title` / `llm_summary`，人工绑定或解绑条目
5. 自动与人工结果都写回 `submitted_report_items`；人工绑定只改 `article_id`、`link_status`、`link_decided_by`、`link_matched_at`，解绑将状态恢复为 `unmatched`
6. 对反馈报告，在回链完成后把每条反馈与其 `compiled_date`（取材日）向前 7 天至取材日当天（闭区间）的综报/晚报条目逐级比对，结果写入 `submission_item_duplicate_matches`
7. 判定为已报送的反馈条目若还没有原文（`pending` / `unmatched` / `rejected`），直接沿用它命中的更早综报/晚报条目的原文回链（见下文「反馈条目已报送判定」末段）

飞书入口只接受首行匹配当前报送稿标题的私聊纯文本；普通聊天、群聊、非文本消息和非白名单用户消息不进入解析。识别成功后直接保存，解析警告随回复返回但不阻止入库；同报别同日期冲突绝不自动覆盖。`submitted_reports.ingest_source` 记录入口，`source_message_id` 以唯一索引提供跨进程重启的幂等保证，`source_sender_id` 保留提交人审计标识。控制台录入的 `ingest_source` 为 `console`，外部消息字段为空；飞书录入为 `feishu`。

`link_status` 的取值含义：

| 值 | 含义 |
|---|---|
| `processing` | 后台正在处理 |
| `matched` | 已匹配到系统新闻（自动匹配或人工确认均使用此状态） |
| `pending` | 相似度落在中间地带，需要人工确认 |
| `unmatched` | 没找到对应新闻 |
| `rejected` | 人工判定不匹配 |

数据库、worker、控制台 API 与前端统一使用 `matched`，报告汇总统一返回 `matched_count`；不区分标题完全一致、相似度自动通过、队列确认或人工检索绑定。`pending` 尚未人工确认，不算匹配成功。

人工检索绑定保留自动回链证据：`best_candidate_article_id` 与 `link_title_score` / `link_body_score` / `link_combined_score` 一律不改。因而当 `article_id` 与 `best_candidate_article_id` 不同时，可以事后识别人工检索介入。人工绑定与解绑都拒绝 `processing` 条目，避免独立 worker 的整体回写覆盖人工决定。

存档库详情页条目上的修改入口（铅笔图标，仅管理员）允许事后修正已入库条目的 `title` / `body` / `source` / `urls`：改标题会同步重算 `norm_title` / `norm_title_hash`；标题或正文任一变化会清空 `embedding` / `embedding_model` / `embedded_at`，由 `backfill-submission-embeddings` 在下一轮重算查重向量。与人工绑定/解绑一样，`processing` 条目拒绝修改；回链字段（`article_id`、`link_status`、相似度分数）不受条目修改影响。

### 期号（`issue_no`）

期号不是按「报送动作」递增的计数器，而是**取材日的线性函数**：综报与晚报各有一条独立序列，每个日历日 +1；中间停报几天，下一条就跳过几期（周末的例子：周五的晚报之后直接是周日的期号）。

- 综报：取材日 = 报送日，当天编辑当天报送；年度期号与总期号同步 +1，跨年不归零（只换年份标签）。
- 晚报：取材日 = 报送日 − 1（同一份 `default_compiled_date` 口径）；日期行写报送日，值班编辑在自己稿件里写的是制作日（= 取材日），所以期号在两道工序之间不变。

预览题头按**报送日**取锚点：管理员 = 今天；值班编辑 = 所查看班次的 `coverage_date`（班次结束日的上海日期，也是班次下拉里显示的日期）——该班次产出的报送稿正是在这一天报送的，所以看历史班次不会算成今天。

取数顺序是「**归档优先，公式兜底**」：

1. 该报送日已有归档（同报别、`report_date` 相同、`title_line` 与期号都可解析）→ 直接用那一期的 `issue_no` 与日期，历史班次因此显示当时实际报送的题头；
2. 没有归档 → 以「最近一条可解析归档」为基准，按目标取材日（= 报送日，晚报报送日 − 1）与基准取材日的天数差推算（`src/console/issue_sequence.py`）。天数差可以为负，看更早的历史班次时按同一公式往回推。

由此得到的契约是：**`issue_no` 必须保持可严格解析**——晚报为 `总第<N>期`、综报为 `<年>年第<N>期（总第<M>期）`，全角括号；带后缀的脏数据（如验收测试的 `总第9002期(验收测试)`）会掉出基准，而不是被宽松匹配成基准。不要改成计数器表或按提交流程 +1，压稿、停报、补报都会立刻错位。

### 反馈条目已报送判定

`submission_item_duplicate_matches` 记录“反馈条目 → 更早综报/晚报条目”的匹配，
按共同 `article_id`、共同 `norm_title_hash`、向量余弦相似度三个级别依次判定；同一
对条目只保留最高级别。该表是派生数据，每次重算都先删除目标反馈条目的旧结果再完整
写入，可安全重复重建；它本身不承载人工判定。

人工判定属于反馈条目自身的权威属性，由人工判定接口写入
`submitted_report_items.prior_match_decision`（`submitted` / `not_submitted`）、
`prior_match_decided_by` 和 `prior_match_decided_at`。撤销时三列同时置空。判定接口只
对“已报送判定已结束的反馈报告”的条目开放：综报/晚报条目本身就是报送物、没有已报送
概念；判定进行中时命中结果尚未落库，放行的人工结论会与随后的真实命中混在一起。
条目可判定的范围按命中情况分两档：仅有向量命中时三种判定都可做（确认已报送 /
判为未报送 / 撤销）；无任何命中时只允许「确认已报送」与撤销——这类条目默认就是
未报送，没有可否定的对象，但它覆盖了标题正文被改动导致自动匹配三层全落空、
实际却已报送过的场景。存在 `article` 或 `title_hash` 确定性命中时始终以确定性
结果为准，不接受人工判定。

条目级 `prior_match.status` 四态为：确定性命中或向量命中被人判为已报送时是
`submitted`；未人工判定的纯向量命中是 `suspected`；纯向量命中被人判为未报送时是
`dismissed`；无任何命中时 `prior_match` 为空，页面在报告级判定结束后展示可点击的
“未报送”，是人工标记为已报送的入口；无命中但被人工确认为已报送时摘要返回
`submitted`（`top_similarity` 为空、`count` 为 0），撤销确认后摘要随之消失、
`prior_match` 回到空。`decidable` 明确表示当前命中是否可由人判定，纯向量命中与
无命中条目均为 `true`；`decision` 只在 `decidable` 为真时返回已保存的人工结论。
因此即使后续重算匹配明细，已保存的人工结论也不会丢失。

**已报送条目带回原文**（2026-12-16）：反馈条目判定为已报送（确定性命中，或人工
「确认已报送」）后，如果它命中的更早条目已经 `matched` 且有 `article_id`，就把那篇
原文写回反馈条目自己的 `article_id` / `link_status = 'matched'` / `link_matched_at`，
不必再人工检索绑定（起因：编辑改过标题、反馈又有改动时，自动回链匹配不到原文，
但已报送判定已经找到了那条报送稿）。写入时机两处：判定 worker 写完匹配明细后对
本期全部条目执行一次（`link_decided_by` 为空，`submission-feedback-dedup` 重算也会
补历史条目）；人工确认已报送时在同一事务内执行（`link_decided_by` = 操作人），接口
响应的 `link` 字段带回回链字段供前端局部刷新。只补没有原文的条目，已 `matched` 的不
覆盖；人工解绑过（`unmatched` 且 `link_decided_by` 非空）或人工否决过同一篇候选
（`rejected` 且 `best_candidate_article_id` 等于该原文）的保持原样。多条命中按
`article` > `title_hash` > `vector`、相似度从高到低取第一条有原文的。判为未报送或
撤销判定时**不回滚**已带回的回链——带回的回链与人工绑定在库里无从区分，需要时由
人工「解绑」。

`submitted_reports.prior_match_completed_at` 是报告级的判定终止信号。仅需执行上述判定
的报别在判定流程终止时写入当前时间，正常完成、提前返回与异常退出都必须写入；历史
报告由新增字段的迁移统一回填。它与条目级 `link_status = 'processing'` 是两个独立的
进度信号：后者只表示自动回链是否结束，前者表示回链之后的已报送判定是否结束。API
据此在报告详情返回 `prior_match_pending`，不能用回链状态代替该字段。

自动回链与反馈已报送判定都走 `compiled_date`（取材日轴）。反馈已报送判定的候选
边界为 `compiled_date <= 反馈报告的 compiled_date`，上界是闭区间：晚报的取材日比
报送日早一天，若改用报送日作边界，会把“取材于同一天、且早已发出的晚报”误判为
未来内容而排除。这里曾使用 `report_date` 轴并因此造成大量漏判，后续不要改回去；报别
偏移知识只由 `default_compiled_date` 维护，候选查询不得再按报别复制分支。

### 查重（`submission-dedup`）

用向量相似度，把**当天全部 `ready_for_export` 新闻**与回看窗口内的**全部历史报送存档条目**比对，找出"这条已经报过了"的情况，结果写入 `submission_duplicate_matches`。这一步每轮都保持完整比对范围，不按向量缓存的新旧程度缩小候选集。

流水并行时（`StreamingDedup`）这一步与前面的处理步骤同时运行：第一批把当时已就绪的当天新闻全部比一遍，之后上游每放出一批 `ready_for_export` 就比那一批；同一条一轮只比一次，存档向量整轮只载入一次。所以完整比对范围不变，只是新稿不必等整轮结束才查重。

复核界面据此显示重复标记，编辑可以确认或忽略（`state`：`suspected` / `confirmed` / `dismissed`）。

存档侧向量保存在 `submitted_report_items.embedding`，由 `backfill-submission-embeddings` 补齐。补齐范围必须与 `submission-dedup` 读取存档的回看窗口一致（由 `SUBMISSION_DEDUP_LOOKBACK_DAYS` 控制）：窗口外条目即使缺少向量也不补齐，避免为不会参与查重的长期存档持续占用计算与存储资源。新闻侧向量保存在 `news_summaries.dedup_embedding`，由 `submission-dedup` 在首次参与查重时写入；其编码文本固定为标题加 `llm_summary` 的前 `EMBED_BODY_CHARS` 个字符，不能复用只编码标题的 `news_title_embeddings`。

`dedup_embedding_model` 记录编码模型，读取已有向量时必须与代码中的当前模型常量完全一致，否则整轮报错终止。`dedup_source_hash` 是上述完整编码输入文本的 SHA-256；标题或 `llm_summary` 变化会导致哈希不一致，下一轮仅重新编码这些失效行并刷新 `dedup_embedded_at`，其余新闻直接复用缓存。常规摘要或主文 upsert 不写这四个字段，因此不会无意覆盖已生成缓存；摘要实际变化依靠源哈希在下轮失效。

---

## 五、表职责一览

### 流水线主干（数据逐级流动）

| 表 | 职责 | 权威性 |
|---|---|---|
| `raw_articles` | 抓取的原始数据 | 权威，只增 |
| `filtered_articles` | 关键词初筛通过的文章 + 去重指纹 | 派生自 raw |
| `primary_articles` | 去重后的代表文章 + 相关性分 | 派生 |
| `news_summaries` | 摘要、情感、地域、重要性——**复核环节的数据来源** | 权威 |

### 人工复核

| 表 | 职责 | 权威性 |
|---|---|---|
| `manual_reviews` | 管理员的采纳/放弃决定与本工作区分类覆盖 | **权威，业务核心** |
| `shift_reviews` | 值班编辑的班次内决定与本班次分类覆盖 | **权威，业务核心** |
| `shift_review_admin_discards` | 每位管理员对值班审阅记录的独立驳回决定 | **权威，业务核心** |
| `shift_review_finalization_batches` | 班次定稿批次 | 权威 |
| `duty_shifts` | 具体班次（谁、什么时间段） | 权威 |
| `duty_schedules` | 七天轮值模板，用于生成班次 | 权威 |
| `manual_clusters` | 聚类结果**缓存** | **缓存，可随时清空重建** |

### 报送存档

| 表 | 职责 | 权威性 |
|---|---|---|
| `submitted_reports` / `submitted_report_items` | 人工录入的已报送稿件 | 权威 |
| `submission_duplicate_matches` | 查重结果 | 派生，可重算 |
| `submission_item_duplicate_matches` | 反馈条目与更早综报/晚报条目的已报送判定 | 派生，可重算 |

> **判断某篇是否报送过，一律以 `submitted_report_items` 为准。**
> 实际报送稿由人工定稿后发出，系统内唯一的记录来源是人工录入的报送存档。

### 辅助

| 表 | 职责 |
|---|---|
| `app_settings` | 分区保存业务配置（提示词正文另见 `prompt_revisions`）：接入点（`llm_endpoints`，每个接入点必填 `default_model`——步骤模型留空时用它）、模型（`llm_models`，无顶层 `default`；每步为 `endpoint` / `model` / `reasoning`，`model` 为 `null` 时用所选接入点的 `default_model`，「无接入点、有模型」非法）、每小时来源（`crawl_sources`）、电子报启用列表（`epaper_sources`，有序来源 key 数组，只接受电子报来源，**允许空数组** = 全部关闭；由独立的电子报计划任务读取，与 `crawl_sources` 各有独立 version）、评分加分词表（`score_keyword_bonuses`，有序数组）、评分排除名单（`score_exclusion_keywords`，有序字符串数组，空数组表示不排除任何文章）、抓取教育关键词闸门（`education_keywords`）、京内本地判定词表（`beijing_keywords`）、来源归一化规则（`source_aliases`，含回退名单 `fallback_names`——可选字段，旧配置行可缺失、缺失按空名单处理）、审阅页自动排序词表（`review_sort_keywords`，键固定为市教委/中小学/高校三个类别）。版本号用于控制台乐观锁；`llm_endpoints` / `llm_models` 的结构迁移（20261106150000）会把两个分区 version 各加 1。接入点只记录 Key 所在的环境变量名，绝不存 Key 本身。`llm_endpoints`、`review_sort_keywords`、`score_exclusion_keywords`、`epaper_sources` 由迁移种子创建（没有旧配置文件，不进一次性导入）；其余分区由 `import-settings` 导入（只写数据库中尚不存在的分区，已存在的一律跳过，不覆盖；重复执行安全；`_legacy_models()` 产出的 `llm_models` 已是新结构——无顶层 `default`，等于默认接入点 `default_model` 的步骤写双 `null`，其余显式绑定默认接入点 key） |
| `crawl_accounts` | 六类账号型来源的账号权威清单（中国日报、千龙网的行是栏目列表页 URL，不是社交账号）；`display_name` 是系统解析的名称，`display_name_synced_at` / `display_name_error` 记录最近成功时间或失败原因；运行时只读取启用行 |
| `console_users` / `console_user_sessions` | 账号与登录会话 |
| `review_events` | 审计日志，记录谁在什么时候改了什么 |
| `pipeline_runs` / `pipeline_run_steps` | 流水线执行记录；`config_snapshot` 保存本轮各步骤解析后的模型、reasoning 与实际使用的接入点、接入点表（key/base_url/api_style，不含任何 Key）、实际来源、启用账号、各词表配置的完整内容（加分词表、排除名单、教育关键词、京内关键词、来源归一化规则、自动排序关键词）和各分区配置版本 |
| `score_feedbacks` | 编辑对 AI 打分的反馈（偏高/偏低），按文章当前评分上下文（prompt_key + prompt_version）关联；人工筛选/值班工作区、全库检索卡片与原文抽屉分数旁的 ⓘ（后两者经 `/api/articles/score-feedback`）都写这张表 |
| `prompt_revisions` | 五类提示词的追加式版本历史：`prompt_key + revision` 唯一，当前版本 = 该 key 的最大 revision；正文只保存 `<prompt>` 标签内的有效模板，`created_by_user_id` 记录保存人（自动优化写 `NULL`）。控制台保存或自动优化时同一事务内必要时先补一条「初始文件版本」，再追加新 revision；历史不修改、不删除，恢复 = 以旧内容新增版本。文件只在表内没有该 key 的记录时作为回退 |
| `prompt_optimization_runs` | 夜间自动优化的运行记录（sidecar，只增）：每提示词每晚最多一行，保存结果、窗口、基准/新版本关联、模型、案例明细、尝试与检查结论、错误。它是控制台展示“为什么改 / 为什么没改”和日后校准阈值的权威来源；**不参与业务判定**，也绝不改写 `prompt_revisions` |
| `news_title_embeddings` | 仅编码新闻标题的向量，用于人工筛选聚类；不参与报送查重 |
| `schema_migrations` | dbmate 迁移记录，**不要手工修改** |

---

## 六、契约级约束清单

以下约束一旦破坏会造成难以发现的数据错乱，修改相关代码前必须确认。

| 约束 | 原因 | 破坏后果 |
|---|---|---|
| `news_summaries.created_at` 不可变 | 班次划分的唯一依据 | 新闻在班次间跳动，复核记录对不上 |
| `manual_reviews(owner_user_id, article_id)` 唯一 | 每位管理员对每篇文章只有一份独立决定 | 同一工作区重复行或管理员之间互相覆盖 |
| 分类覆盖值只落工作区表 | 换组是人的判断，按工作区隔离；全局分类只由流水线写 | 一个人换组改变所有人的候选池、筛选与聚类，管理员隔离失效 |
| 入池为每位在职管理员各写一行 | 管理员候选池采用预写且彼此隔离 | 新闻缺失、重复或新决定被覆盖 |
| 各来源 `article_id` 必须稳定 | 全链路的关联键 | 同一篇文章重复入库，去重失效 |
| `detail_fetched_at` 与正文成对写入 | 详情补抓只挑「正文为空且 `detail_fetched_at` 为空」的行 | 不写标记：该行会被当成没抓过反复补抓；已抓过（含无文字的纯图片版）却没写标记，也会被反复重抓 |
| 复核决定类 `review_events` 的 before/after 形状不可改 | 全库检索的人工复核「首次操作」由 `shift_review.decide`/`shift_review.update`/`manual_review.decide`/`duty_summary.import` 事件的逐条 before/after（`article_id` + `decision`/`status`）还原，决定表只存当前状态 | 改名、改键或批量写入不再记逐条，检索抽屉退回显示最终状态，无报错 |
| `manual_clusters` 是缓存 | 由计划任务整表重建 | ——（可安全清空） |
| 管理员聚类取数与人工决定无关 | 共享缓存只覆盖最新 5000 条可导出新闻，展示时再按查看者 pending 过滤 | 一位管理员的进度改变其他人的聚类结果 |
| 聚类不区分报别 | 待筛选池本来就不分报别 | 加回报别维度会导致 `cluster_id` 唯一约束冲突 |
| `report_type` 的两个枚举不可合并 | 新闻报别两值，报送稿类型三值（含 `feedback`） | 值班编辑下拉出现"反馈"，或报送存档无法录入反馈 |
| 业务配置一轮内冻结 | 文章各步骤必须使用同一轮启动时的配置 | 中途修改会让同一轮文章无法准确归因 |
| 同一 `prompt_key` 的 revision 只增不复用 | 评分反馈按 `prompt_key + prompt_version` 绑定 | 旧反馈错绑到新提示词的评分上，反馈统计失真 |
| 自动优化回放只读 | 复用试跑路径重打分 | 写回 `news_summaries` 会重打已有文章、污染生产评分与反馈绑定 |
| 自动版本只靠运行记录 `new_revision_id` 识别 | `prompt_revisions.created_by_user_id` 为 `NULL` 同时覆盖初始文件版本 | 给 `prompt_revisions` 加来源列会改动已有表结构；靠备注猜来源会随模型备注漂移 |

`pipeline_runs.config_snapshot` 是配置历史的唯一依据，直接记录整轮实际配置（包括
各步骤解析后的模型与 reasoning、每一步实际使用的接入点 key，接入点表
`llm_endpoints`（仅 key / base_url / api_style），**快照中没有任何 Key 或
凭据线索**，`--sources` 覆盖，以及加分词表、教育关键词、京内关键词、来源归一化
规则的完整内容与各分区版本号）。提示词正文不写入快照（体积大且 `prompt_revisions`
已有完整历史），评分文章通过 `external_importance_raw.prompt_version` 指向实际使用的
revision。将
`news_summaries` 各步骤时间戳对应到当时的流水线轮次，即可还原文章处理时的实际配置。
