# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased] — 融合一期 M7 AI 盯盘 + 告警 + W4 持仓管理增强

### Added
- **盯盘条件（M7）**：`fusion/monitor/condition.py` 登记 **12 项条件**，与盯盘中心齿轮弹窗逐行对齐——
  涨跌幅阈值 / 价格上穿 / 价格下穿 / 进场区间 / 止盈价 / 止损价 / 量比阈值 / 换手率阈值（逐 tick 判定）
  与条件组合方式 / 告警冷却时间 / 自动执行 / 单标的仓位上限（命中后策略）。上穿与下穿需要上一 tick 成交价，
  没有历史价时记 `skipped` 而不是误判为穿越；行情快照缺量比 / 换手字段时同样跳过，不伪造命中。
- **盯盘标的管理（M7）**：`fusion/monitor/watch.py` 建表 `fusion_monitor_watch`（`user_id + symbol` 唯一），
  价格主链路走独立列，其余阈值收在 `conditions_json`，另加 `last_price`（判定穿越）与 `last_notified_at`
  （推送节流）两列；入参越界直接拒绝（进场下沿高于上沿、止损不低于止盈、仓位上限超出 0~100）。
  用户没有显式配置时，底座自选股与底座导入持仓按默认值参与兜底监控，两张底座表只读不写。
- **告警（M7）**：`fusion/monitor/alert.py` 命中先落 `fusion_monitor_event`，再按 W5 四通道推送；
  同一标的在冷却窗口内只推一次（窗口内仍落事件、`notified=0`）；命中的标的若在底座导入持仓里，
  事件带 `position_ref` 供持仓页跳转；自动执行只做双开关判定（标的开关 + `FUSION_AUTO_EXECUTE`），
  **本层不生成任何委托**，委托归实盘通道那一层。
- **分钟级 tick（M7）**：`fusion/monitor/tick.py` 交易时段（默认 09:30-11:30 / 13:00-15:00）内按
  `FUSION_MONITOR_INTERVAL_SEC`（默认 60 秒）轮询，非交易时段休眠；行情按 `tdx → cn_akshare`
  顺序降级，模块开关或实采开关任一关闭时不发任何请求；任务类型 `fusion_monitor_tick` 只登记进
  底座调度任务类型注册表，**不自建线程与循环**。
- **持仓定时分析（W4）**：`fusion/portfolio/job.py` 建表 `fusion_portfolio_job`（按用户级配置，
  `schedule_cron` 5 段 cron，`enabled` 默认 0）与 `fusion_position`（自动执行成交后的持仓账：
  加权成本、可卖数量、持有天数、止损止盈价、平仓时间）；到点取该用户当前底座导入持仓逐只提交
  底座单标的分析，结果仍落底座 `reports`，本表只记调度态（`last_run_at` / `last_status`），
  `last_run_at` 成功失败都写，同日不重复跑。
- **端点**：盯盘 3 个（`POST /v1/fusion/monitor/watch`、`GET /v1/fusion/monitor/events`、
  `DELETE /v1/fusion/monitor/watch/{id}`）与持仓 5 个（`GET|POST /v1/fusion/portfolio/jobs`、
  `PATCH|DELETE /v1/fusion/portfolio/jobs/{id}`、`POST /v1/fusion/portfolio/jobs/{id}/trigger`），
  全部复用底座 JWT 中间件。时间线端点同时带出当前盯盘清单与 12 项条件清单，
  持仓列表端点同时带出持仓概况与自动执行持仓账，页面一次请求即可渲染。
- **前端**：新增 `pages/fusion/Monitor.tsx`（监控标的列表 / 告警时间线 / K 线 AI 标注 / 12 项触发条件弹窗 /
  新增监控）挂在 `/monitor`；新增 `pages/fusion/Portfolio.tsx`（导入管理持仓 / 四张统计卡 /
  详细版与简洁版切换 / 定时分析任务增删改与立即分析 / 盯盘入口）挂在 `/portfolio-jobs`。

### Changed
- `fusion/config/loader.py` 新增盯盘实采开关 `FUSION_MONITOR_LIVE`（默认 `false`），既有键零改动。
- `api/fusion/router.py` 注册盯盘与持仓两组路由；`fusion/db.py` 追加通用读写 helper
  （`fetch_all` / `fetch_one` / `execute` / `insert_row` / `update_row`），供盯盘与持仓复用。

### Notes
- 事件类型在设计稿的进场 / 止盈 / 止损三类之外，补齐弹窗里的涨跌幅、上穿、下穿、量比、换手五类，
  以及 AND 组合命中（`combo`），共 9 类；三类价格主链路的口径未变。
- 命中后的研判文案由价格、涨跌幅、量价与所处区间按事实拼装，不预测涨跌；LLM 决策说明在自动执行那一层接入，
  本任务默认不发起任何模型请求。

## [Unreleased] — 融合一期 M3 板块轮动

### Added
- **横截面取数（M3）**：`fusion/sector/heat.py` 两个融合适配器各管一段数据——`sector_board`
  （东方财富行业板块行情：涨跌幅 / 换手率 / 涨跌家数 / 领涨股）与 `sector_flow`
  （行业资金流排名：今日与 5 日主力净流入）。两段按板块名对齐，一段失败只降级该段字段，
  两段都失败才返回空结果，不阻塞其它任务。
- **四因子热度（M3）**：热度 = 涨跌幅 40% + 主力净流入 30% + 换手率 15% + 连板集中度（领涨股涨幅代理）
  15%，逐因子先映射到 0-100 再加权，资金项按横截面最大绝对值做对数压缩，避免个别板块压倒性偏置；
  分档固定为过热 / 温热 / 温和 / 偏冷 / 寒冷（≥75 / ≥60 / ≥45 / ≥30 / 其余）。
- **轮动判定（M3）**：`fusion/sector/rotation.py` 的轮动分 = 热度 45% + 5 日资金趋势 25% +
  上涨家数广度 15% + 名次变化 15%；方向只在涨跌幅与主力净流入同号时给「偏多 / 偏空」，其余为
  「中性」；轮动状态按「热度与名次」分成主线 / 接力 / 退潮 / 观察。
- **落库（M3）**：表 `fusion_sector_signal`（`trade_date / sector_code / direction / heat /
  rotation_score` 等 18 列，`(trade_date, sector_code)` 唯一），同日重算先删后写不堆行；
  触发时间落 `created_at`，**不往底座定时分析任务表插行、不改其建表定义**。
- **调度归并（M3）**：补强源 `sector_strategy_scheduler.py`（626 行自带定时循环 + 本地库 + 推送）
  **整文件丢弃**；`fusion/sector/scheduler.py` 只把任务类型 `fusion_sector_daily` 登记进底座
  `scheduler/` 的任务类型注册表，任务体复用 `SectorService.refresh` 并走 `NotificationRouter`
  推送（默认全关，未开启不发请求）。底座调度进程的核心循环、并发信号量与既有分支**零改动**。
- **端点**：`GET /v1/fusion/sector/rotation`（热力矩阵 + 轮动趋势 + 资金流向榜 + 轮动信号解读，
  `demo=true` 用内置样例现算，不读库不写库不联网）、`POST /v1/fusion/sector/analyze`
  （宏观策略 / 板块诊断 / 资金流 / 市场情绪四维规则研判，`sync=true` 时才尝试刷新，
  需 `FUSION_ENABLE_SECTOR` 与 `FUSION_SECTOR_LIVE` 同时开启）。两个端点复用底座 JWT 中间件。
- **前端**：新增板块轮动页 `pages/fusion/Sector.tsx`（热力矩阵 / 轮动趋势 / 资金流向榜 /
  轮动信号解读），挂在 `/sector` 路由；`?demo=true` 走内置样例。

### Changed
- `fusion/config/loader.py` 新增三个板块配置项（`FUSION_SECTOR_LIVE` 默认 `false`、
  `FUSION_SECTOR_CHAIN`、`FUSION_SECTOR_TOP_N`），既有键零改动。
- `scheduler/__init__.py` 只追加「任务类型注册表」（登记 / 取用 / 分发三个函数），
  `scheduler/main.py` 与其它底座调度代码零改动；`api/fusion/router.py` 注册板块路由。

## [Unreleased] — 融合一期 M4 宏观周期 + M5 宏观数据直连 + W3 宏观增强

### Added
- **九维指标（M4/M5）**：`fusion/macro/indicators.py` 固化九个维度——PMI / CPI / PPI / 社融增量 /
  M2 同比 / 利率（DR007）/ 市场指数（沪深300）/ 大宗商品（CRB）/ 房地产（销售面积），不增不减；
  每条自带单位、小数位、展示格式、景气徽章与一句话解读，读数变动时按阈值重算徽章，
  数字变了结论跟着变。同文件给出「宏观 → 行业」六条规则映射（映射依据 / 景气判断 / 代表标的）。
- **美林投资时钟（M4）**：`fusion/macro/clock.py` 四象限（复苏 / 过热 / 滞胀 / 衰退）按
  「增长方向 × 通胀方向」判定：增长分 = `0.5 + (PMI-50)×0.12 ± 0.05（M2≥8%）± 0.05（社融≥4 万亿）`，
  通胀分 = `0.5 + CPI×0.08 + PPI×0.04 + (CRB-130)×0.002`，0.5 为分界；同文件叠加政策取向
  （货币 / 财政 / 基调），信用走弱时财政一档抬高。
- **康波长波（M4）**：`fusion/macro/kondratieff.py` 按第五轮康波锚定年份分段
  （1982 回升 / 1991 繁荣 / 2008 衰退 / 2020 萧条至 2028），按区间相对位置标注初期 / 中期 / 末期，
  给出「2020 起进入回升起点，2024-2027 为回升确认窗口」与置信度（信用与增长同向改善抬升）。
- **统计局直连（M5）**：`fusion/macro/nbs_api.py` 直连 `data.stats.gov.cn/easyquery.htm`
  （`m=QueryData` + `rowcode=zb` + `colcode=sj`，`k1` 带毫秒时间戳防缓存），13 条序列的
  `dbcode/group_code/series_code` 写在码表里；`index_minus_100` 口径把同比指数换算成百分点；
  单条序列 3 次重试、失败只记 `errors` 不中断整轮。
- **快照（M4/M5/W3 共用）**：`fusion/macro/snapshot.py` 与表 `fusion_macro_snapshot`
  （`snapshot_date` 唯一），M4 落 `kondratiev / clock_quadrant / policy`，M5 落 `indicators_json /
  industry_map_json / raw_json`，同一日 upsert **合并**而不是互相覆盖；取数失败返回**上一快照**并置
  `stale=true`（超过 `FUSION_MACRO_STALE_DAYS` 天同样视为过期），本地无快照时返回 `status=empty`
  与空列表，不返回空壳数字、不伪造读数。
- **端点**：`GET /v1/fusion/macro/cycle`（康波阶段 + 时钟象限 + 政策取向 + 九维指标 + 行业映射）、
  `GET /v1/fusion/macro/stat`（直连清单 + 序列 + 九维指标，`sync=true` 时尝试实采并落库）。
  两个端点只读、复用底座 JWT 中间件，`demo=true` 用内置样例现算，不读库不写库不联网；
  实采开关未开启时 `sync=true` 不发任何请求，只回提示。
- **W3 增强**：`tradingagents/dataflows/fusion/macro_stat_flow.py` 产出可前置到 prompt 的周期上下文
  （康波 + 时钟 + 政策 + 九维读数），底座 `macro_analyst` 的 prompt、输出结构与图连接**零改动**，
  融合侧模块惰性解析，不形成对融合层的静态导入。
- 前端新增宏观周期页 `pages/fusion/Macro.tsx`（周期阶段指针 / 九维指标卡 / 行业映射 · 标的推荐 /
  统计局数据直连 + 手动同步），挂在 `/macro` 路由；`?demo=true` 走内置样例。

### Changed
- `fusion/config/loader.py` 新增四个宏观配置项（`FUSION_MACRO_LIVE` 默认 `false`、
  `FUSION_MACRO_RETRIES`、`FUSION_MACRO_RETRY_DELAY_SEC`、`FUSION_MACRO_STALE_DAYS`），既有键零改动。
- `api/fusion/router.py` 注册宏观路由，底座 `api/main.py` 与 `api/database.py` 零改动。

## [Unreleased] — 融合一期 M6 新闻流量 22 平台

### Added
- **平台定义（M6）**：`fusion/news/platforms.py` 固化 22 个平台（社交 8 / 新闻 6 / 财经 5 / 科技 3）
  与四类目权重（财经 1.5 / 社交 1.2 / 新闻 1.0 / 科技 0.8）。单条新闻的基础权重只有一条口径：
  平台权重 × 类目权重；平台权重表按类目分组、组内按权重降序，页头徽章只显示总数与在线数，
  完整权重表由徽章弹窗展示。
- **采集（M6）**：`fusion/news/collector.py` 串行限流采集，一次只抓一个平台，平台之间按
  `FUSION_NEWS_INTERVAL_SEC`（默认 0.8 秒）排队，单轮最多 22 个平台；有公开热榜接口的平台走
  HTTP 通道，只有网页版的平台记为 `no_endpoint` 并跳过。模块开关与实采开关任一未开启时
  `collect()` 只返回 `status=disabled`，不发出任何网络请求。
- **去重（M6）**：`fusion/news/dedup.py` 用「规范化标题 + 规范化链接」算内容摘要，同一内容只留首条；
  `fusion_news_raw.content_hash` 建唯一索引，重复抓取不会堆行。
- **加权评分（M6）**：`fusion/news/score.py` 给出单条得分（权重 × (1 + 平台内归一化热度)）、
  平台热度、类目热度与占比，以及加权情绪分（正负词表双路判定立场，按平台权重加权）。
- **话题聚合（M6）**：`fusion/news/topic.py` 用 jieba 分词（缺 jieba 时退回字符切分）、过滤停用词，
  按词频 Top 20 出榜；热度 = 词频占比 × 1000（上限 100）+ 跨平台加成（≥5 平台 +20 / ≥3 平台 +10），
  不做纯词频排序。
- **高置信告警（M6）**：`fusion/news/alert.py` 七类规则（`heat_surge` / `rank_change` /
  `sentiment_extreme` / `flow_peak` / `flow_decline` / `viral_spread` / `news_stance`），
  置信度低于 0.6 不落库不推送；等级按置信度分提示 / 警告 / 危险三档。推送只走融合通知路由的
  邮件 / 企业微信 / 钉钉 / 飞书四个通道，四通道全关时只做站内展示，不发任何请求。
- **表**：新增 `fusion_news_raw` / `fusion_news_topic` / `fusion_news_alert` 三张表，按
  `platform` 与快照时间戳软关联，不建外键、不触碰底座表；底座 `news_analyst` 的现有逻辑零改动。
- **端点**：`GET /v1/fusion/news/hot`（话题榜 + 平台权重表 + 采集概况）、
  `GET /v1/fusion/news/sentiment`（新闻情绪结果 + 新闻流 + 市场情绪占位）、
  `GET /v1/fusion/news/alerts`（过门控的告警列表 + 规则清单）。三个端点都只读本地库，
  `demo=true` 时用内置样例数据现算，不读库不写库不发请求。
- 前端新增新闻流量页 `pages/fusion/NewsFlow.tsx`（市场情绪 / 新闻情绪结果 / 新闻流 / 话题聚合 /
  高置信告警 + 平台权重表弹窗），挂在 `/news-flow` 路由；话题聚合卡可视区固定 10 行，超出卡内滚动；
  平台权重表不进页面主体，由页头徽章点击触发弹窗。

### Changed
- `fusion/config/loader.py` 新增三个新闻配置项（`FUSION_NEWS_LIVE` 默认 `false`、
  `FUSION_NEWS_INTERVAL_SEC`、`FUSION_NEWS_ITEMS_PER_PLATFORM`），既有键零改动。
- `api/fusion/router.py` 注册新闻路由，底座 `api/main.py` 零改动。
- `requirements.txt` 新增 `jieba>=0.42.1`（中文分词）；未安装时话题分词自动退回字符切分。

## [Unreleased] — 融合一期 M2 龙虎榜分析

### Added
- **龙虎榜取数（M2）**：`fusion/longhubang/fetch.py` 新增两个融合适配器——`lhb_akshare`
  （akshare 全市场榜单 + 逐标的买卖席位明细，复用底座 akshare 并发锁）与 `lhb_tushare`
  （`top_list` / `top_inst` 备选源，未配置 token 即跳过）；两者只实现 `_fetch`，开关判定、
  限流、重试、错误码与 vendor 链兜底全部沿用融合适配层。链取自 `data_vendors["dragon_tiger"]`，
  可用 `FUSION_LONGHUBANG_CHAIN` 覆盖。
- **席位识别与营业部画像**：`fusion/longhubang/seat.py` 把营业部名称归一到机构专用 / 游资 / 量化 /
  沪深股通 / 普通营业部五类，维护知名游资别名库，并给出营业部维度的上榜次数、涉及标的与买卖净额；
  同文件提供页面头部四张卡的汇总口径。
- **游资打分**：`fusion/longhubang/score.py` 五维打分（资金质量 0.25 / 净流入 0.30 / 卖压 0.15 /
  机构 0.20 / 加分项 0.10），公式确定、输入相同则分数相同，打分明细随分数一起落库，页面上每一分
  都能追溯到输入；席位明细缺失时相关维度退回中性值并标注。
- **表**：新增 `fusion_longhubang`（席位级）与 `fusion_longhubang_score`（标的打分 + 排名 + 明细），
  两表按 `(trade_date, symbol)` 软关联，不建外键、不触碰底座表。
- **端点**：`POST /v1/fusion/longhubang/fetch`（抓取 + 落库 + 打分，数据源异常降级为空结果）、
  `GET /v1/fusion/longhubang/ranking`（席位排行 / 营业部画像 / 指定标的席位明细，只读本地）、
  `POST /v1/fusion/longhubang/analyze`（规则研判：打分 + 席位画像 + 游资追踪；返回体
  `mode=rule_based`，不含多智能体大模型研判）。
  抓取与研判在 `FUSION_ENABLE_LONGHUBANG` 未开启时返回 403。
- 前端新增龙虎榜页 `pages/fusion/Longhubang.tsx`（日期切换 + 拉取榜单 + 四张统计卡 + 榜单表格 +
  席位明细），挂在 `/longhubang` 路由。

### Changed
- `tradingagents/default_config.py` 的 `data_vendors` 新增 `dragon_tiger` 链（`lhb_akshare,lhb_tushare`），
  其它既有键零改动。
- 抽出 `fusion/db.py` 作为融合层共用的引擎注入 / 按需建表 / JSON 编解码模块，选股候选池与龙虎榜
  两张表共用，避免各模块各写一套建表与序列化。
- 前端抽出 `services/fusionApi.ts` 承载鉴权头、请求封装与金额 / 涨跌幅格式化，选股中心页改为复用。

## [Unreleased] — 融合一期 M1 问财选股引擎 + W6 批量分析

### Added
- **选股引擎（M1）**：`fusion/picker/` 新增五套策略（主力选股 / 低价擒牛 / 小市值 / 低估值价值 /
  净利增长），条件串与兜底条件写在 `strategies.yaml`，改配置即生效；`nlp.py` 把中文条件串解析成
  资金面 / 技术面 / 估值面 / 排除 / 行业五类结构化条件，同时给出问财语句；问财通道不可用时自动降级到
  akshare 现价表筛选，并在返回体里标明哪些条件未生效（`degraded_filters`）。
- **候选池**：新增 `fusion_stock_pool` 与 `fusion_picker_runs` 两张表，只由融合层读写，底座既有表零改动；
  同策略同标的覆盖写，不因重复运行膨胀；`report_id` 字段留作批量分析后的回填键。
- **端点**：`GET /v1/fusion/picker/strategies`、`POST /v1/fusion/picker/run`、
  `GET /v1/fusion/picker/pool`、`POST /v1/fusion/batch/analyze`。策略清单与候选池只读本地、不发外部请求；
  选股与批量分析在 `FUSION_ENABLE_PICKER` / `FUSION_ENABLE_BATCH` 未开启时直接 403。
- **批量分析（W6）**：`fusion/batch/runner.py` 在底座作业链路之上做并发编排，逐个复用底座单标的作业，
  并发上限取请求值或底座 `SCHEDULER_CONCURRENCY`，单只默认 300 秒超时；进度聚合成 `batch.progress`
  事件，单只失败不影响其余标的，结果汇总含 `total / success / failed / failed_stocks / elapsed_time`。
- 前端新增选股中心页 `pages/fusion/Picker.tsx`（条件串 + 五套策略标签 + 解析结果 + 候选池表格 +
  导出 CSV + 批量分析），挂在 `/picker` 路由。

## [Unreleased] — 融合一期 W1 数据源韧性 + W5 通知通道

### Added
- **数据源韧性（W1）**：新增 `TdxProvider`（本地行情，实时类目）/ `TushareProvider`（行情备选源）/
  `WencaiProvider`（问财选股，供 M1 复用），三者继承底座 `BaseMarketDataProvider` 并注册进
  `DataProviderRegistry`，降级仍由 `route_to_vendor()` 的声明式 vendor 链驱动；provider 内部自带
  请求补丁（默认头 + UA 轮换 + 默认超时，按 Session 幂等生效一次）与指数退避重试；三个源均以
  「凭据/端点为空即未启用」为准，默认不发任何网络请求。
- **通知通道（W5）**：新增 `fusion/adapters/notify_router.py`，四通道（`email` / `wecom` / `dingtalk` /
  `feishu`）收敛在单文件内；底座 `email_report_service` 与 `wecom_notification_service` 只包一层
  Adapter，签名与调用点不变；钉钉 markdown + 关键词前缀、飞书 interactive 卡片按补强源口径实现。
  全部通道默认关闭，未开启或缺少凭据时 `send()` 直接返回 `False`。
- `GET /v1/fusion/health` 增加 `data_sources`（W1 三个新源的自检：配置状态 / 优先级 / 存活）与
  `notify`（四通道开关状态，且不回显凭据）两段。

### Changed
- `fusion/config/loader.py` 补充通知通道的分项开关与凭据键（默认全部关闭）。
- 前端新增设置页 `pages/fusion/SettingsNotify.tsx`（数据源与稳定性 / 通知与推送），并挂到
  `/settings/notify` 路由。

## [v0.5.0] - 2026-03-22

### Added
- **Token 级流式输出**：全部 15 个 Agent 支持 astream Token 推送，对话框实时展示 LLM 输出过程。
- **自选股管理**：数据库持久化的自选列表（上限 50），支持股票代码/名称模糊搜索。
- **定时分析**：每个交易日在用户设定时间（20:00~08:00）自动触发分析，连续失败 3 次自动停用。
- **后台调度器**：FastAPI lifespan 内嵌 asyncio 调度协程，交易日判断、防重复触发、串行预采集。
- **多阶段状态指示器**：用户提交后即时反馈：连接中 → 识别标的 → 采集数据 → 多智能体分析。
- **股票搜索 API**：`/v1/market/stock-search` 支持代码前缀和名称模糊匹配，7 天 TTL 缓存。
- **Dependabot**：自动依赖更新（pip、npm、GitHub Actions、Docker）。

### Changed
- **对话框重构**：Agent 消息改为紧凑卡片（图标+标签+实时预览），点击展开完整内容，完成后自动转为报告卡片。
- **图标体系统一**：对话框与协作面板使用一致的 Lucide 图标与配色，覆盖全部 15 个 Agent。
- **结构化提取增强**：使用 json-repair 替代正则剥离；Pydantic 模型容忍 LLM 输出变体（数组→首元素、数字→字符串、缺失字段默认值）。
- **后端异步并行**：分析师节点全部转为 async，数据采集并行执行，意图解析不再阻塞 SSE 流返回。
- **Portfolio 页面**：从"热榜选股"重构为"自选 & 定时分析"，去掉外部热榜数据依赖。
- **日志体系**：uvicorn 日志配置文件统一时间戳格式。
- **Docker 优化**：CMD 使用 tradingagents-api 入口点；git tag 注入 VERSION build-arg。
- **登录页**：12-Agent → 15-Agent，补齐宏观分析、主力资金、博弈裁判。
- **SQLite WAL 模式**：启用 WAL 支持并发读写。

### Fixed
- 修复 mini_racer/V8 多线程 crash：启动时预加载交易日历，后续请求全走缓存。
- 修复结构化提取失败：LLM 返回 markdown 代码围栏或非标准 JSON 格式导致 Pydantic 解析错误。
- 修复定时任务重复触发：启动前标记 last_run_date，防止调度循环重复启动。
- 修复 `import re` 缺失导致 report_service 崩溃。
- 修复 `_load_cn_stock_map` 错误导入位置。
- 修复 Agent 卡片状态：job.completed 时标记所有 Agent 为已完成，不再显示"撰写中"。
- 修复意图解析 JSON 在对话框显示的问题。
- 移除协作面板流光动画。

### Removed
- 移除 12 个未使用的依赖（backtrader、chainlit、redis、alembic、rich、typer 等）。
- 移除热榜选股功能（外部数据源不稳定且有合规风险）。
- 移除对话框中冗余的系统消息（job.created、job.running、agent.tool_call）。

## [v0.4.4] - 2026-03-18

### Fixed
- Fixed critical **SQLAlchemy TimeoutError** by unifying database session lifecycle across API endpoints and background tasks.
- Fixed **Resource/Semaphore Leakage** on shutdown by adding executor shutdown to the FastAPI lifespan.
- Improved repository structure by moving `announcements.json` to the `api/` directory and updating search paths.
- Cleaned up redundant `uv.lock.cp313` and `CLAUDE.md` files.
- Resolved **Announcement Schema Validation** errors (500) by aligning `announcements.json` with Pydantic model requirements.
- Made `/v1/announcements/latest` a public endpoint to ensure visibility before login.

## [v0.4.3] - 2026-03-16

### Added
- Added **Task Lifecycle Persistence and Recovery** (#32): Analysis jobs can now survive server restarts.
- Added **Configurable Max Workers** (#33): Job executor concurrency is now tunable via `TA_MAX_WORKERS` env var.
- Added persistent report lifecycle fields, including `status`, `error`, and richer section-level report storage.
- Added structured analyst trace persistence to support future report-side insight displays.
- Added header announcement support backed by `announcements.json` and `/v1/announcements/latest`.

### Changed
- Changed the report flow to initialize records earlier and update report content incrementally during long-running analysis jobs.
- Changed the header announcement entry to load from backend data instead of hard-coded preview text.
- Improved error messaging for failed analysis steps in the UI.

### Fixed
- Fixed report serialization gaps so newly persisted lifecycle and extended section fields can be returned consistently.
- Fixed report finalization and failure recording so completed and failed jobs leave clearer artifacts for follow-up inspection.

## [v0.4.2] - 2026-03-16

### Added
- Added user-context grounding so analysis can incorporate objective, risk preference, investment horizon, and holding constraints.
- Added local Docker one-click deployment script for easier self-hosted setup.

### Changed
- Upgraded the debate workflow to a claim-driven flow for stronger argument organization and downstream judgment.
- Improved multi-horizon analysis wording and parameter handling.

### Fixed
- Fixed structured extraction prompts by explicitly restoring missing JSON keywords that caused 400 errors.
- Removed mistakenly committed runtime artifacts such as `deploy` and `.vite` from version control.

## [v0.4.1] - 2026-03-15

### Added
- Added intent-driven multi-horizon analysis with streaming progress updates.
- Added integrated frontend-backend Docker packaging and multi-architecture CI/CD automation.
- Added restored A-share analysis skills with a hardened CI environment.

### Changed
- Re-applied missing dependency updates including `marshmallow` and `python-socketio`.

### Fixed
- Fixed review issues raised during the v0.4.1 stabilization cycle.
- Improved SKILL metadata and SEO-related presentation.

## [v0.4.0] - 2026-03-13

### Added
- Added monorepo synchronization and the new game-theory agent integration.
- Added report `direction` field and UTC timestamp serialization.
- Added frontend commit message support.
- Added skills support for using TradingAgents through reusable skill workflows.

### Fixed
- Fixed default agent settings.
- Fixed stock symbol normalization at task startup and during K-line data retrieval.

## [v0.3.0] - 2026-03-12

### Changed
- Removed the redundant `frontend_backup/` tree from the main branch to simplify the repository layout.
