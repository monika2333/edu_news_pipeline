# Environment Reference

本项目会按顺序读取 `.env.local`、`.env`、`config/abstract.env`。显式系统环境变量优先级最高；文件中后读取到的同名变量不会覆盖已经存在的值。

`.env.local` 不应提交到 Git。下面示例只放占位值，不包含真实密钥。

## 必须填写

### 数据库

```env
DB_HOST=localhost
DB_PORT=5432
DB_NAME=edu_news_pipeline
DB_USER=postgres
DB_PASSWORD=replace-with-your-password
DB_SCHEMA=public
```

这些字段用于应用代码连接 PostgreSQL。`DB_PASSWORD` 是否必须取决于本地数据库配置；如果数据库允许无密码连接，可以不写。

### LLM API

运行 `score`、`summarize`、`enrich-summary`、`geo-classify`、`external-filter` 等 LLM 步骤时必须设置 API key。`geo-classify` 会先执行本地规则，再对疑似北京文章调用 Beijing Gate：

```env
LLM_API_KEY=replace-with-your-llm-api-key
```

模型与接入点（endpoint）配置已迁入控制台设置页（`llm_endpoints` / `llm_models` 分区）：每个 LLM 步骤可以指定接入点，接入点保存服务地址与 Key 所在的环境变量名，API Key 本身仍只存放在 `.env.local`。修改 `.env.local` 后无需重启服务：控制台进程在处理请求前会自动检测 env 文件的改动（`.env.local`、`.env`、`config/abstract.env`）并重新读取，改完直接回控制台保存即可。接入点地址的主机必须在 `LLM_ALLOWED_HOSTS` 白名单内：

```env
LLM_ALLOWED_HOSTS=your-new-provider.example.com
```

最终白名单 = 内置默认列表 + 该变量追加的域名（去重、小写化；该变量**不能**替换或删掉默认列表）。默认列表覆盖常见服务商：`openrouter.ai`、`api.deepseek.com`、`open.bigmodel.cn`、`api.moonshot.cn`、`api.moonshot.ai`、`dashscope.aliyuncs.com`、`ark.cn-beijing.volces.com`、`api.siliconflow.cn`，都无需配置。精确匹配主机名、大小写不敏感、不支持通配符、只允许 443 端口；新增其他服务商时，把它的域名追加到该变量（只写新增的，不用重复写默认的），控制台会自动读取。阿里云百炼按业务空间分配的专属域名（`<WorkspaceId>.cn-beijing.maas.aliyuncs.com`）每个账号不同，不在默认列表里，要用就追加。`LLM_API_BASE_URL` 已不再生效（仅单一地址、无法按步骤区分），设置后启动时会告警提示移除。

注意失败半径（只针对自己追加的域名）：默认列表里的域名删不掉，不会出问题；从 `LLM_ALLOWED_HOSTS` 里删掉自己追加的域名，而数据库里仍有接入点指向它时，被步骤使用的接入点会让**整条流水线的配置加载失败**（`load_business_config` 报「数据库业务配置无效」），没有步骤在用的只记一条警告。设置页不受影响（照常打开并标出问题接入点），可以在控制台里把该接入点改掉或删除。

#### 新增一个接入点（服务商）

保存接入点时控制台会用它的默认模型实测一次，测不通就不保存，所以要按这个顺序：

1. 在服务器的 `.env.local` 里加上这个服务商的 Key，变量名必须以 `_API_KEY` 结尾，例如 `GLM_API_KEY=...`；
2. OpenRouter、DeepSeek、智谱 GLM、Kimi、通义、豆包、硅基流动已在默认白名单里，不用处理；其他服务商，把它的域名追加到 `LLM_ALLOWED_HOSTS`（只写新增的，不用重复写默认的）；
3. 到控制台「模型」页签的「管理接入点」里新增接入点，填写地址、Key 变量名和默认模型，然后保存。

控制台会自动发现 env 文件的改动，不用重启。第 1～2 步没做完就保存，会被拒绝，控制台会写明缺的是哪个变量或哪个域名。
改已有接入点的 Key 变量名或地址也一样：先在 `.env.local` 里配好，再保存。

## 建议填写

浏览器控制台使用数据库账号登录。下面两项只为旧 Basic 认证兼容保留：

```env
CONSOLE_BASIC_USERNAME=admin
CONSOLE_BASIC_PASSWORD=replace-with-a-strong-password
```

## 数据库迁移

Dbmate 不读取分开的 `DB_*` 字段，需要单独的 `DATABASE_URL`：

```env
DATABASE_URL=postgres://postgres:replace-with-your-password@localhost:5432/edu_news_pipeline?sslmode=disable
DBMATE_MIGRATIONS_DIR=database/migrations
DBMATE_SCHEMA_FILE=database/schema.sql
```

## LLM 配置

### 推荐只设置这些

```env
LLM_API_KEY=replace-with-your-llm-api-key
```

`LLM_ALLOWED_HOSTS` 未配置时就是完整的内置默认列表（见上文），只有新增默认之外的服务商才需要追加。`LLM_API_BASE_URL` 已失效：服务地址改由控制台「接入点」配置管理，不要在 `.env` 中保留。

OpenRouter 可选请求标识（仅对 `api_style: openrouter` 的接入点发送）：

```env
LLM_API_HTTP_REFERER=https://your-project.example
LLM_API_TITLE=Edu News Pipeline
```

默认行为：

- 各步骤模型、reasoning 开关及所用接入点已迁入控制台设置页；默认模型归各接入点
  （`llm_endpoints` 每个接入点的 `default_model`，步骤「模型」留空时使用）。
- reasoning 默认不传 `effort`，并设置 `exclude=true`，避免响应里返回思考内容。
- `api_style: thinking` 的接入点（DeepSeek、GLM 官方接口）关闭思考时显式发送 `{"thinking": {"type": "disabled"}}`。
- LLM timeout 默认 90 秒。

### 模型配置

八个步骤（含「提示词优化」）的模型覆盖、各步骤 reasoning 开关及各步骤使用的接入点已迁入控制台
设置页；每个接入点自带必填的默认模型（`default_model`），分区里没有全局默认模型。
旧的 `LLM_MODEL`、各 `LLM_*_MODEL`、`LLM_REASONING_ENABLED`、
`LLM_SUMMARY_REASONING_ENABLED`、`LLM_SOURCE_REASONING_ENABLED`、
`LLM_SENTIMENT_REASONING_ENABLED` 和 `LLM_API_BASE_URL` 变量不再生效——只在
全新部署的 `import-settings` 一次性导入中作旧值来源：解析出的模型等于默认接入点
`default_model`（兜底值 `deepseek/deepseek-v4-flash`）的步骤写双 `null`，其余步骤
显式绑定默认接入点 key + 该模型。

### reasoning 的全局参数

effort、max tokens 和是否从响应排除 reasoning 仍由环境变量统一控制：

```env
LLM_REASONING_EFFORT=high
LLM_REASONING_MAX_TOKENS=2048
LLM_REASONING_EXCLUDE=true
```

### 覆盖 timeout

这些值是单次 HTTP 读取的间隔超时：若相邻响应字节之间超过该时长，请求会失败。通常不需要设置；需要应对慢模型或限速时可用：

```env
LLM_TIMEOUT=90
LLM_SCORING_TIMEOUT=90
LLM_SUMMARY_TIMEOUT=90
LLM_EXTERNAL_FILTER_TIMEOUT=90
LLM_BEIJING_GATE_TIMEOUT=90
LLM_PROMPT_OPTIMIZER_TIMEOUT=180
```

`LLM_PROMPT_OPTIMIZER_TIMEOUT` 只服务夜间提示词优化；未设置时取 `max(LLM_TIMEOUT,
120)` 秒。

### 覆盖单任务墙钟预算

墙钟预算限制一次业务调用的总耗时，包括该条任务内部的全部 HTTP 请求、重试与退避等待。它与上面的 timeout 不同：`LLM_TIMEOUT` 系列限制单次读取的字节间隔，`LLM_BUDGET` 系列限制整次业务调用的累计墙钟时长。

全局预算默认 180 秒。该值是尚待生产耗时分布校准的初值；各阶段未配置覆盖项时继承全局值：

```env
LLM_BUDGET=180
LLM_BEIJING_GATE_BUDGET=180
LLM_SCORING_BUDGET=180
LLM_SUMMARY_BUDGET=180
LLM_EXTERNAL_FILTER_BUDGET=180
LLM_SENTIMENT_BUDGET=180
LLM_SOURCE_BUDGET=180
LLM_DUPLICATE_REVIEW_BUDGET=180
LLM_PROMPT_OPTIMIZER_BUDGET=300
```

`LLM_PROMPT_OPTIMIZER_BUDGET` 是「提示词优化」步骤一次调用的独立墙钟预算；
未设置时取 `max(LLM_BUDGET, 300)` 秒。它不覆盖回放评分调用，
回放仍使用 `LLM_EXTERNAL_FILTER_*` 的 timeout 与预算。

### 额度不足飞书提醒

默认启用被动告警：当 LLM 调用返回明确的余额、额度、计费、欠费或 payment 类错误时，系统会复用飞书应用凭证发送文本提醒。普通 429 限速不会触发，除非响应正文明确指向余额或计费问题。

```env
LLM_QUOTA_ALERT_ENABLED=true
LLM_QUOTA_ALERT_COOLDOWN_SECONDS=21600
LLM_QUOTA_ALERT_STATE_PATH=logs/llm_quota_alert_state.json
```

`LLM_QUOTA_ALERT_COOLDOWN_SECONDS` 默认 21600 秒，即同类 LLM 额度/计费问题 6 小时内最多提醒一次。`LLM_QUOTA_ALERT_STATE_PATH` 用于跨定时任务进程记录最近一次提醒时间。

### LLM 请求错误飞书提醒

额度之外的**系统性**请求错误会单独告警。**`geo-classify`（京内判定）、`external-filter`、`summarize` 三个步骤接入了这条告警**，覆盖：

- 不可重试的 4xx（例如接入点不支持某种 `response_format`、模型名不存在、鉴权失败）；
- 请求发出前的配置类错误（缺少 API Key、接入点主机不在 `LLM_ALLOWED_HOSTS` 白名单、业务配置缺步骤或接入点）——这类错误没有 HTTP 状态，消息显示 `no HTTP response`，`Provider code` 用异常类名。

系统性错误不增加单篇文章的失败计数，也不触发任何「达到上限后」的处理（按北京放行 / 标 `external_filtered` / 标 `failed`），文章保持原来的待处理状态。同一轮里已提交的请求照常处理（成功的照常写库），步骤正常结束、后续步骤照跑；失败只体现在逐篇错误日志和 `log_summary` 的 `failed` 计数里。每个步骤每轮最多发一条请求错误告警。`summarize` 的尝试计数在提交请求前预加，遇到系统性错误时会退回这一次（见 `docs/data_flow.md`）。

属于单篇文章超限的错误（400/413 且正文指向上下文/长度/体积）以及临时错误（408/429/5xx/网络）不告警，仍按各步骤原有的逐篇计数与兜底逻辑处理。**例外是 429 限流**：三个步骤都不让它占用文章的失败名额（不写 `*_fail_count`、不触发兜底），文章保持待处理等下一轮（见 `docs/data_flow.md`）。零星限流不告警；但如果某个步骤**整轮有请求被 429 拒绝且没有任何一篇成功**，会发一条请求错误告警（操作名里注明「本轮 N 次请求被 429 限流，无一成功」），防止限流持续不退时流水线静默卡住。该告警与其他请求错误告警共用每轮一条的名额和 `LLM_REQUEST_ALERT_COOLDOWN_SECONDS` 冷却（指纹不含步骤名，三个步骤撞同一条 429 文案时共用一个冷却窗口）。

```env
LLM_REQUEST_ALERT_ENABLED=true
LLM_REQUEST_ALERT_COOLDOWN_SECONDS=1800
LLM_REQUEST_ALERT_STATE_PATH=logs/llm_request_alert_state.json
```

冷却按「status（配置类错误记为 none）+ provider code + provider message + 接入点 label + model」指纹计算，默认 1800 秒内同一指纹只提醒一次；状态按指纹写入独立的 JSON 文件，跨进程共享，不要与 `LLM_QUOTA_ALERT_STATE_PATH` 混用（两套告警各记各的）。告警发送失败只打印日志，不影响流水线。

## 控制台认证

浏览器使用数据库账号和可撤销的服务端会话。先执行迁移，再通过
`python -m src.cli.main create-console-user` 创建管理员账号。

```env
# HTTPS 部署必须设为 true；本地 HTTP 开发保持 false
CONSOLE_COOKIE_SECURE=false

# 服务端会话有效期，默认 14 天
CONSOLE_SESSION_DAYS=14

# 每日班次边界，默认北京时间 22 点
DUTY_SHIFT_BOUNDARY_HOUR=22

# 兼容期共享 Basic 认证，仅用于旧入口
CONSOLE_BASIC_USERNAME=admin
CONSOLE_BASIC_PASSWORD=replace-with-a-strong-password

# 受控自动化调用的 Bearer token，不可用于值班班次接口
CONSOLE_API_TOKEN=replace-with-a-long-random-token

# 控制台窗口日志：默认只显示中文操作日志（谁、何时、做了什么），
# 设为 raw 时额外恢复 uvicorn 原始网址式访问日志（排查问题用）。仅 run_console.py 启动时生效
CONSOLE_ACCESS_LOG=
```

共享 Basic 认证和 Bearer token 是迁移兼容路径，不代替真实用户账号。生产环境应通过
HTTPS 暴露控制台，并设置 `CONSOLE_COOKIE_SECURE=true`。

## 流水线运行参数

这些都有代码默认值，通常不需要设置：

```env
PROCESS_LIMIT=5000
CONCURRENCY=50
SUMMARY_CONCURRENCY=50
```

流水并行（`scripts/run_pipeline_once.py`，每小时任务与控制台手动运行都走这里）：
计划里连续的处理步骤（hash-primary、score、summarize、enrich-summary、geo-classify、
external-filter、submission-dedup）同时启动，各自按小批取待处理、处理完立刻写库再取下一批，下游不必等上游整步
结束；某步在上游全部结束且自己再取一批没有推进时收工，一轮里清空积压，不再受每步默认 500 条
（hash-primary 200 条）的单轮上限。crawl 仍在最前面串行。

```env
# 每步每批取多少条；默认跟随 CONCURRENCY（hash-primary 至少 200）。越小交接越快
PIPELINE_STREAM_BATCH_SIZE=
# 上游未结束、本步暂时无事可做时，隔多少秒再取（上游一结束会立即再取）
PIPELINE_STREAM_POLL_SECONDS=5
# 进度看板多久打一行（秒，最少 5）
PIPELINE_STREAM_PROGRESS_SECONDS=30
```

并行期间日志是「安静模式」：各步逐条 OK、每批 start/result/finished、空批次提示都不打，
只留出错行与 WARNING/GATE EXHAUSTED/GATE FALLBACK；每隔上面的秒数打一行
`[进度 HH:MM:SS] 去重 N | 打分 N | … | 出错 N`（√ 已收工、× 异常中止），结束时打每步处理条数、
出错条数和用时。单独跑一个步骤（如 `src.cli.main score`）时仍是原来的逐条输出。

注意：并行时各步各自使用 `CONCURRENCY`（摘要、补全摘要用 `SUMMARY_CONCURRENCY`），
所有步骤都满载时打到模型的并发约为单步的 5 倍；想维持原来的总并发，按步数折算调小。
`PROCESS_LIMIT` 仍对每一批生效。

评分和重要性阈值：

```env
SCORE_PROMOTION_THRESHOLD=60
EXTERNAL_FILTER_POSITIVE_THRESHOLD=20
EXTERNAL_FILTER_NEGATIVE_THRESHOLD=20
INTERNAL_FILTER_POSITIVE_THRESHOLD=20
INTERNAL_FILTER_NEGATIVE_THRESHOLD=20
```

夜间提示词优化的报送存档达标线（报送过的稿件回放分要达到的分数，一般设成该提示词 Tier 1 或采纳档的下沿）：

```env
PROMPT_OPTIMIZER_SUBMITTED_FLOOR_INTERNAL_POSITIVE=50
PROMPT_OPTIMIZER_SUBMITTED_FLOOR_EXTERNAL_POSITIVE=75
PROMPT_OPTIMIZER_SUBMITTED_FLOOR_EXTERNAL_NEGATIVE=60
PROMPT_OPTIMIZER_SUBMITTED_FLOOR_INTERNAL_NEGATIVE=60
```

上面是默认值，不设置或留空就用默认值。值必须是 0–100 的数字，配错会直接报错、不静默回退。改提示词档位时同步改这里，不用改代码。

外部过滤批处理和重试：

```env
EXTERNAL_FILTER_BATCH_SIZE=50
EXTERNAL_FILTER_MAX_RETRIES=3
BEIJING_GATE_MAX_RETRIES=3
```

### 报送存档与查重

以下六项都可省略；不配置时使用代码默认值：

```env
SUBMISSION_DEDUP_LOOKBACK_DAYS=15
SUBMISSION_LINK_AUTO_THRESHOLD=0.65
SUBMISSION_LINK_REVIEW_THRESHOLD=0.55
SUBMISSION_DEDUP_RECALL_THRESHOLD=0.90
SUBMISSION_FEEDBACK_LOOKBACK_DAYS=7
SUBMISSION_FEEDBACK_MATCH_THRESHOLD=0.90
```

以上六个数值就是 `submission_archive_config.py` 中的代码默认值；修改该文件中的
默认值时必须同步更新本节。

`SUBMISSION_DEDUP_LOOKBACK_DAYS` 只控制每天自动比对的日期窗口，不会
删除历史存档。`SUBMISSION_FEEDBACK_LOOKBACK_DAYS` 控制反馈条目在取材日
（`compiled_date`）轴上向前查找综报/晚报条目的天数；候选窗口为
`[反馈 compiled_date - 天数, 反馈 compiled_date]`，上界是闭区间。
`SUBMISSION_FEEDBACK_MATCH_THRESHOLD`
是条目间向量余弦相似度阈值；二者与新闻查重配置相互独立。嵌入模型固定为
`BAAI/bge-large-zh`，不能通过环境变量更换；
更换模型必须清空已有存档向量并完整重算。

## 提示词路径（仅文件回退）

提示词正文已迁到控制台设置页「提示词」，版本与内容保存在 `prompt_revisions` 表。
下列环境变量只在数据库里还没有该提示词的 revision 时决定回退文件；控制台保存过之后，
数据库版本优先，修改文件不再影响流水线（文件里 `<prompt>` 标签外的说明文字本来就
不会发送给模型）：

```env
EXTERNAL_FILTER_PROMPT_PATH=config/prompts/external_positive_importance_prompt.md
EXTERNAL_NEGATIVE_FILTER_PROMPT_PATH=config/prompts/external_negative_importance_prompt.md
INTERNAL_FILTER_PROMPT_PATH=config/prompts/internal_positive_importance_prompt.md
INTERNAL_NEGATIVE_FILTER_PROMPT_PATH=config/prompts/internal_negative_importance_prompt.md
BEIJING_GATE_PROMPT_PATH=config/prompts/beijing_gate_prompt.md
```

## 已废弃：关键词配置改由控制台设置页管理

评分加分词表、抓取教育关键词、京内关键词和来源别名已迁入控制台设置页
（`app_settings` 的 `score_keyword_bonuses` / `education_keywords` /
`beijing_keywords` / `source_aliases` 分区），以下环境变量与本地文件**不再生效**，
设置后启动时会逐项告警提示移除：

```env
KEYWORDS_PATH
BEIJING_KEYWORDS_PATH
SOURCE_ALIASES_PATH
SCORE_KEYWORD_BONUSES
SCORE_KEYWORD_BONUSES_PATH
```

对应的历史文件 `config/education_keywords.txt`、`config/beijing_keywords.txt`、
`config/source_aliases.json`、`config/score_keyword_bonuses.json` 同样不再读取，
仅作为 `import-settings` 的导入来源保留；导入完成后可自行删除。

## 抓取来源

每小时抓取来源及其顺序已迁入控制台设置页。一次性流水线需要覆盖来源时，使用
`python -m scripts.run_pipeline_once --sources ...` 或 `python -m src.cli.main crawl --sources ...`。

当前支持的值：`toutiao`、`tencent`/`qq`、`chinanews`、`chinanews_xj`、`jyb`、`chinadaily`、`gmw`、`qianlong`、`xinhua`、`xinhua_edu`、`stdaily`、`bbtnews`、`laodongwubao`/`ldwb`、`bjrb`/`beijingdaily`、`bjwb`/`beijingwanbao`、`bjsb`、`bjqn`、`fzxb`、`zgjsb`/`chinateacher`、`xjb`/`bjnews`、`btime`、`beijinghao`、`xinjinghao`。

`xinhua_edu`（新华网教育频道）默认不在已保存的来源列表里，部署后在控制台
「设置 → 数据源」手动启用；有噪音时可单独关闭，无需发版。

北京日报、北京晚报、劳动午报、中国教师报和新京报是**电子报**来源，不能加入每小时来源列表。服务器上只注册
**一个**电子报计划任务 `scripts/tasks/register-epapers.ps1`（默认任务名 `EduNews_Epapers`，
默认时间 **08:00、12:00、16:00、20:00、00:00**），它调用 `scripts/run_epapers.ps1` →
`python -m scripts.run_pipeline_once --steps crawl-epapers`，按 `app_settings.epaper_sources`
依次抓取**已启用**的电子报。启用/停用在控制台「设置 → 数据源 → 电子报」的开关里维护，
全部关掉是合法状态。任务只做抓取；评分、摘要等后续处理由每 15 分钟一轮的主流水线接手
（处理步骤按状态取「待处理」文章、没有行级认领，两个进程同时处理会重复调用大模型并并发
写同一行，所以处理只能留在主流水线）。电子报的时间点与主流水线整点重合没有影响，两边抓
的来源不重叠。以后新增电子报只需适配器 + `SOURCE_CATALOG` 一行 + 设置页开关，不需要新增
脚本或计划任务。

中国教师报是周报（每周三出版，一期 16 版），电子版通常在**北京时间 09:00 左右**整期
上线，偶尔当天晚些时候补传。它按「站点当前最新一期」抓取，非出版日只是重复检查同一期，
靠 `article_id` 幂等去重，漏跑一轮也不会丢稿；每天五轮里 08:00、12:00 接常规上新，
20:00 补当天稍晚补传，次日 08:00 兜住 23:30 之后才上传的尾单。

北京晚报抓「站点当前最新一期」：`paperindex.htm` 是跳转页，跟着它指向的刊期走，而不是
按「今天」拼日期。晚报当天的版通常下午才上线，所以 00:00/08:00/12:00 三轮会重复检查
前一天那一期（幂等去重、开销很小），16:00/20:00 接当天新版，次日 00:00 还能兜住
23:30 之后才上传的尾单。纯图片版面（广告、电视节目预告、答案页）没有文字正文，正文留空
写入、不算抓取失败。

部分来源可选配置：

```env
# Toutiao（账号已迁入控制台设置页）
TOUTIAO_FETCH_TIMEOUT=20
TOUTIAO_LANG=zh-CN
TOUTIAO_SHOW_BROWSER=false
TOUTIAO_EXISTING_CONSECUTIVE_STOP=5
# 头条和腾讯新账号首次抓取的单账号条数上限（最小为 1）；首次抓取同时只请求第一页
CRAWL_FIRST_RUN_LIMIT=10

# Tencent（账号已迁入控制台设置页）
TENCENT_DETAIL_DELAY=0.5
TENCENT_EXISTING_CONSECUTIVE_STOP=5

# Btime / 北京时间与 Beijinghao / 北京号账号已迁入控制台设置页
# 北京日报客户端频道页（mobile.bjd.com.cn）只收最近 N 天的稿件：频道首屏长期
# 挂着几年前的置顶稿，不过滤会当成新稿入库。只作用于频道页，不影响北京号栏目。
BEIJINGHAO_CHANNEL_LOOKBACK_DAYS=3
# 北京时间视频稿语音转写（SenseVoice-Small，只用 CPU），说明见下文「北京时间视频转写」
BTIME_ASR_ENABLED=1
ASR_SENSEVOICE_MODEL_DIR=
ASR_NUM_THREADS=4
BTIME_ASR_MAX_SECONDS=900
BTIME_BTV_MAX_ITEMS_PER_RUN=30

# Xinjinghao / 新京号账号已迁入控制台设置页

# China Education Daily / JYB
JYB_TIMEOUT=20
JYB_SEARCH_API_URL=
JYB_START_URL=
JYB_KEYWORDS=
JYB_EXISTING_CONSECUTIVE_STOP=5

# China Daily
CHINADAILY_TIMEOUT=20
# 栏目现由控制台「设置 → 数据源」里中国日报的账号面板管理（一行一个栏目 URL）。
# 此变量仅在直连调用（测试、补录脚本）没有下发栏目清单时作回退：
# 可填多个栏目列表页 URL（逗号或空白分隔），留空用内置默认（专稿+地方资讯）
CHINADAILY_START_URL=
CHINADAILY_EXISTING_CONSECUTIVE_STOP=5

# China News
CHINANEWS_EXISTING_CONSECUTIVE_STOP=5

# China News Xinjiang
CHINANEWS_XJ_EXISTING_CONSECUTIVE_STOP=5

# GMW
GMW_BASE_URL=
GMW_TIMEOUT=15
GMW_EXISTING_CONSECUTIVE_STOP=5

# Qianlong
# 栏目现由控制台「设置 → 数据源」里千龙网的账号面板管理（默认 北京 + 教育两个栏目）。
# QIANLONG_BASE_URL 仅在直连调用（测试、脚本）未下发栏目清单时作为回退，
# 定时抓取不再读取它。
QIANLONG_BASE_URL=
QIANLONG_TIMEOUT=15
QIANLONG_DELAY=0.5
# 每栏目每轮抓取的列表页数上限，可选；代码默认 1 页（新栏目没有已入库条目，
# existing 截停无法触发，硬页数上限防止把栏目历史存档整库翻完）。
# 旧部署若还配着 QIANLONG_PAGES=3，请删除该行以回落到代码默认。
# QIANLONG_MAX_PAGES is an older alias; prefer QIANLONG_PAGES.
QIANLONG_EXISTING_CONSECUTIVE_STOP=5

# Xinhua / 新华网北京频道
# 列表项日期早于"今天减 N 天"的直接丢弃；每轮都生效，
# 防止首轮把各栏目的历史稿件一次性灌进库里。
XINHUA_LOOKBACK_DAYS=3

# Xinhua Education / 新华网教育频道
# 与 XINHUA_LOOKBACK_DAYS 同义但独立：教育频道可单独调整回溯窗口。
# 教育频道列表日期以 URL 中的 YYYYMMDD 为准（列表显示日期与真实页面
# 存在 +/-1 天错位），窗口过滤同样按 URL 日期。
XINHUA_EDU_LOOKBACK_DAYS=3

# Stdaily / 科技日报（滚动新闻）
# 翻页深度由 crawl 的 pages 参数控制（每页约 16 条）；此窗口按列表行
# 发布时间过滤，防止补历史稿（大 pages）时把窗口外的旧稿灌进库里。
STDAILY_LOOKBACK_DAYS=3

# Bbtnews / 北京商报（教育频道）
# 翻页深度由 crawl 的 pages 参数控制（每页约 30 条）；此窗口按列表行/
# URL 日期过滤，防止补历史稿（大 pages）时把窗口外的旧稿灌进库里。
BBTNEWS_LOOKBACK_DAYS=3

# Laodongwubao
LDWB_TIMEOUT=20
LDWB_VERIFY_TLS=true
# 站点正文在「SHA-256 工作量证明 + 创天 WAF 环境指纹」两层人机验证之后，第二层
# 只能在真浏览器里跑完：需要 playwright 与 chromium（`playwright install chromium`）。
# 浏览器只负责换取 token cookie，正文抓取仍走 requests；关掉它则遇到第二层验证直接报错。
LDWB_WAF_BROWSER=1
# 浏览器等待验证通过的秒数上限（含页面加载与自动 reload）。
LDWB_WAF_TIMEOUT=90

# Beijing Daily / BJRB
BJRB_DATE=
BJRB_TIMEOUT=20
BJRB_DELAY=0.2
BJRB_BASE_URL=https://bjrbdzb.bjd.com.cn/bjrb

# Beijing Evening News / BJWB（电子报来源，与北京日报同属 bjrbdzb 数字报平台）
# 留空表示跟随 paperindex.htm 抓站点当前最新一期；历史补抓填某一期的日期（YYYYMMDD）
BJWB_DATE=
BJWB_TIMEOUT=20
BJWB_DELAY=0.2
BJWB_BASE_URL=https://bjrbdzb.bjd.com.cn/bjwb

# 北京日报客户端「看报」页的另外三份电子报（与北京晚报同一数字报平台，含义同 BJWB_*）
# 留空表示跟随 paperindex.htm 抓站点当前最新一期；历史补抓填某一期的日期（YYYYMMDD）
# 北京商报 / BJSB
BJSB_DATE=
BJSB_TIMEOUT=20
BJSB_DELAY=0.2
BJSB_BASE_URL=https://bjsbdzb.bjd.com.cn/bjsb
# 北京青年报 / BJQN
BJQN_DATE=
BJQN_TIMEOUT=20
BJQN_DELAY=0.2
BJQN_BASE_URL=https://bqbdzb.bjd.com.cn/bjqn
# 北京城市副中心报 / FZXB
FZXB_DATE=
FZXB_TIMEOUT=20
FZXB_DELAY=0.2
FZXB_BASE_URL=https://bjrbdzb.bjd.com.cn/fzxb

# China Teacher / ZGJSB（电子报来源，周报、每周三出刊）
# 留空表示抓站点当前最新一期；历史补抓填某一期的日期（YYYYMMDD 或 YYYY-MM-DD）
ZGJSB_DATE=
ZGJSB_TIMEOUT=20
ZGJSB_DELAY=0.2
ZGJSB_BASE_URL=http://chinateacher.jyb.cn/zgjsb

# Beijing News / XJB（新京报电子报，稿件来源与「新京号」同为「新京报」）
# 留空表示跟随首页跳转抓站点当前最新一期；历史补抓填某一期的日期（YYYYMMDD 或 YYYY-MM-DD）
XJB_DATE=
XJB_TIMEOUT=20
XJB_DELAY=0.3
XJB_BASE_URL=https://epaper.bjnews.com.cn
```

`BJRB_DATE` 为空时默认抓取当前北京时间日期；历史回补可临时设置为 `YYYYMMDD`。北京日报由 `EduNews_Epapers` 任务每天 08:00、12:00、16:00、20:00、00:00 统一抓取；当天这一期尚未上线时只记一行「北京日报 YYYYMMDD 期尚未上线」并跳过该来源，不计入抓取失败。本仓库不在开发机注册该定时任务。

`BJWB_DATE` 为空时跟随 `paperindex.htm` 抓站点当前最新一期（不按「今天」拼日期：晚报当天的版通常下午才上线，按当天日期会在 00:00/08:00/12:00 三轮反复抓空，也兜不住 23:30 之后才上传的尾单）；历史补抓可临时设置为 `YYYYMMDD`。北京晚报同样由 `EduNews_Epapers` 任务抓取，在控制台「设置 → 数据源 → 电子报」打开开关后才生效（新来源默认关闭）。

`BJSB_*` / `BJQN_*` / `FZXB_*` 与 `BJWB_*` 含义完全相同：北京日报客户端「看报」页（`mobile.bjd.com.cn/pages/paper?paper=<code>`）嵌的就是各报的 `paperindex.htm`，三份报纸复用北京晚报的刊期定位与纯图片版口径（`src/adapters/http_bjd_epapers.py`）。北京商报稿件来源写「北京商报」，与官网教育频道来源 `bbtnews` 同名、跨来源重复稿可接受。三者同样默认关闭，在「设置 → 数据源 → 电子报」打开。

`XJB_DATE` 为空时跟随首页的 meta refresh 抓站点当前最新一期（新一期约前一天 23:30 上传）；每期只请求一次 `html/YYYY/YYYYMMDD/data.json` 拿到全部版面和稿件，再逐篇抓正文。指定的历史刊期不存在时站方 301 回首页，按「尚未上线」记一行跳过、不计失败。新京报同样默认关闭，在「设置 → 数据源 → 电子报」打开。

### 北京时间视频转写

北京时间来源在控制台「设置 → 账号」里除了作者 uid，还可以填 **BTV 电视栏目页**
（如 `https://www.btime.com/btv/btvxw_bjnz` 北京您早、`https://www.btime.com/btv/btvxw_bjxm`
北京新闻）。栏目按天取今天和昨天的全部片段；稿件来源统一记「北京时间」。

视频稿（栏目片段和作者账号里的视频稿）页面上只有标题和简介，正文由语音转写生成：
抓详情时下载 MP4、抽音轨、用 SenseVoice-Small 转成文字，接在页面已有正文之后，
视频文件用完即删。转写段落前会插一行 `【视频转写】` 标记，编辑和下游据此区分
原文与机器转写。部署步骤：

1. `pip install -r requirements.txt`（新增 `sherpa-onnx`、`av`，Windows/Linux 都有现成 wheel，不需要显卡和系统 ffmpeg）。
2. `python -m scripts.download_asr_model` 下载模型（约 230 MB，放到 `models/sensevoice`）；
   访问 huggingface.co 慢时加 `--endpoint https://hf-mirror.com`。

> 注意解释器：整点流水线计划任务（`EduNewsPipeline-Hourly`）走
> `scripts/run_hourly_task.cmd` 里写死的**系统 Python**，不是仓库 `.venv`。
> 新依赖必须装进那个解释器，只装 `.venv` 只对测试和手工运行生效——曾因此
> 出现「模型已下好、日志仍是 `No module named 'av'`」。

| 变量 | 默认 | 说明 |
|---|---|---|
| `BTIME_ASR_ENABLED` | `1` | 设 `0` 关闭转写，视频稿只保留页面文字 |
| `ASR_SENSEVOICE_MODEL_DIR` | `models/sensevoice` | 模型目录（含 `model.int8.onnx`、`tokens.txt`） |
| `ASR_NUM_THREADS` | `4` | 转写用的 CPU 线程数 |
| `BTIME_ASR_MAX_SECONDS` | `900` | 超过这个时长（秒）的视频不转写，避免整期节目拖慢抓取 |
| `BTIME_BTV_MAX_ITEMS_PER_RUN` | `30` | 每个栏目每轮最多取多少条新片段，剩下的下一轮接着取 |

模型或依赖缺失时只记一条 warning，视频稿照常入库（只有页面文字）；单条转写失败同样不影响入库。
下载的视频落在系统临时目录（`btime_asr_*.mp4`），转写结束即删；进程被强杀或断电时
`finally` 跑不到，残留文件会在下次真正加载转写器时清理（超过 6 小时的才删）。
实测：3 分半的片段约 25–30 秒（大头是下载约 80 MB 的视频，转写本身约 6 秒）；
北京您早 + 北京新闻每天约 70 条、约 130 分钟视频，下载流量约 3 GB/天。

## Feishu 通知

需要飞书推送导出结果或 LLM 额度不足提醒时设置：

```env
FEISHU_APP_ID=replace-with-feishu-app-id
FEISHU_APP_SECRET=replace-with-feishu-app-secret
FEISHU_RECEIVE_ID=replace-with-open-id
FEISHU_RECEIVE_ID_TYPE=open_id
FEISHU_ARCHIVE_ALLOWED_OPEN_IDS=replace-with-open-id
```

`FEISHU_RECEIVE_ID_TYPE` 可选：`open_id`、`user_id`、`union_id`。

`FEISHU_ARCHIVE_ALLOWED_OPEN_IDS` 是允许通过机器人私聊自动新增报送存档的飞书 `open_id` 白名单，多个值用英文逗号分隔。未设置时，如果 `FEISHU_RECEIVE_ID_TYPE=open_id`，系统会将现有 `FEISHU_RECEIVE_ID` 作为唯一白名单用户。白名单为空时，`feishu-archive-bot` 会拒绝启动。

接收存档还需要在飞书自建应用中开启机器人能力、长连接订阅和 `im.message.receive_v1` 事件。部署步骤见 [`docs/feishu_archive_bot.md`](feishu_archive_bot.md)。

如果未配置飞书凭证，LLM 额度类错误仍会按原异常失败并写日志，但不会发送提醒。

## Hugging Face / title clustering

标题聚类会使用 `sentence-transformers`。项目默认设置：

```env
HF_HUB_ETAG_TIMEOUT=20
```

通常不需要写入 `.env.local`。如果模型下载网络较慢，可以临时调大。

## 本地推荐模板

大多数本地开发者可以从这份精简模板开始：

```env
DB_HOST=localhost
DB_PORT=5432
DB_NAME=edu_news_pipeline
DB_USER=postgres
DB_PASSWORD=replace-with-your-password
DB_SCHEMA=public

DATABASE_URL=postgres://postgres:replace-with-your-password@localhost:5432/edu_news_pipeline?sslmode=disable

LLM_API_KEY=replace-with-your-llm-api-key

CONSOLE_BASIC_USERNAME=admin
CONSOLE_BASIC_PASSWORD=replace-with-a-strong-password
```

`LLM_ALLOWED_HOSTS` 不在模板里：默认列表已覆盖常见服务商，只有追加新服务商时才需要它（见上文「LLM API」一节）。
