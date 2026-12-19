# TradingAgents-Ultra（天枢·智投）

面向 A 股市场的**多智能体 AI 投研分析平台**。后端是 Python（FastAPI + LangGraph），前端是 React + TypeScript，数据库使用 MySQL 8.x，可用 Docker 一键部署。

项目在 [TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents) 底座之上叠加了一层「融合层」，把选股、龙虎榜、宏观周期、新闻流量、板块轮动、盯盘、持仓分析、复盘、回测、实盘交易等模块统一到同一套调度、取数降级链与权限体系下，并同时提供**用户端**与**运营管理端**两套前端。

***

## 目录

- [核心特性](#核心特性)
- [多智能体流水线](#多智能体流水线)
- [融合层模块](#融合层模块)
- [系统架构](#系统架构)
- [数据源与降级链](#数据源与降级链)
- [技术栈](#技术栈)
- [快速开始](#快速开始)
- [配置分层](#配置分层)
- [目录结构](#目录结构)
- [测试](#测试)
- [监控与备份](#监控与备份)
- [文档](#文档)
- [许可证与合规](#许可证与合规)

***

## 核心特性

- **15 名智能体五阶段协作**：分析 → 博弈裁判 → 多空辩论 → 执行决策 → 风险管控，输出结构化研判与风险评估。
- **双端分离**：用户端（`/v1/**`）与运营管理端（前缀可配置）共用一套后端与 JWT 鉴权。
- **融合层模块**：选股中心、龙虎榜、宏观周期、新闻流量、板块轮动、盯盘告警、持仓定时分析、复盘、回测、实盘交易、邀请分销、钱包、订阅、实名等。
- **统一数据源降级链**：本地存储 → 多网络源按优先级降级，熔断 / 健康快照 / 同源回退统一实现（见 [`fusion/adapters/`](fusion/adapters)）。
- **MySQL 8.x 存储**：PyMySQL + SQLAlchemy 2.x，连接串由 `DATABASE_URL` 或 `MYSQL_*` 拼装；测试使用独立的 MySQL scratch 库。
- **运营能力完备**：订阅计费、钱包与提现、两级分销佣金、实名、系统配置中心、任务平台、运行状态、日志审计、维护模式。
- **可观测性**：Prometheus 指标端点 `/metrics`、结构化日志、健康检查、数据库备份脚本。

***

## 多智能体流水线

`tradingagents/agents/` 按五个阶段编排（[`tradingagents/graph/trading_graph.py`](tradingagents/graph/trading_graph.py)）：

| 阶段      | 智能体                                 | 职责         |
| ------- | ----------------------------------- | ---------- |
| 1. 分析团队 | 市场 / 新闻 / 情绪 / 基本面 / 宏观 / 主力资金 / 量价 | 多维度原始数据解读  |
| 2. 博弈裁判 | 博弈论管理者                              | 主力与散户预期差分析 |
| 3. 多空辩论 | 多头 / 空头研究员 + 研究经理                   | 对立观点辩论与汇总  |
| 4. 执行决策 | 交易员                                 | 综合研判生成操作建议 |
| 5. 风险管控 | 激进 / 中性 / 保守 + 风险经理                 | 多维度风控审核    |

分析结果落库到报告表，前端通过 SSE 流式展示进度与逐 Token 输出。

***

## 融合层模块

融合层代码在 [`fusion/`](fusion)（业务实现）与 [`api/fusion/`](api/fusion)（端点），统一挂载在 `/v1/fusion` 前缀下。

| 模块    | 目录                                                                     | 说明                                                                                   |
| ----- | ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| 问财选股  | [`fusion/picker/`](fusion/picker)                                      | 五套策略（主力 / 低价擒牛 / 小市值 / 低估值价值 / 净利增长），条件串见 `strategies.yaml`，问财通道不可用时降级到行情表筛选并标注未生效条件 |
| 批量分析  | [`fusion/batch/`](fusion/batch)                                        | 在底座作业链路上做并发编排，单只失败不影响其余标的                                                            |
| 龙虎榜   | [`fusion/longhubang/`](fusion/longhubang)                              | 席位识别 / 营业部画像 / 五维游资打分                                                                |
| 宏观周期  | [`fusion/macro/`](fusion/macro)                                        | 九维指标 + 美林时钟 + 康波长波，统计直连                                                              |
| 新闻流量  | [`fusion/news/`](fusion/news)                                          | 22 平台采集、去重、加权评分、话题聚合、高置信告警                                                           |
| 板块轮动  | [`fusion/sector/`](fusion/sector)                                      | 四因子热度 + 轮动分与状态判定                                                                     |
| 盯盘告警  | [`fusion/monitor/`](fusion/monitor)                                    | 12 项触发条件、分钟级 tick、四通道推送                                                              |
| 持仓分析  | [`fusion/portfolio/`](fusion/portfolio)                                | 定时逐只分析、持仓账                                                                           |
| 实盘交易  | [`fusion/trading/`](fusion/trading)                                    | 账户快照、下单 / 撤单、九道闸门、审计留痕、模拟盘资金                                                         |
| 复盘    | [`fusion/review/`](fusion/review)                                      | 归属分析、指标、快照                                                                           |
| 资金活跃度 | [`fusion/activity/`](fusion/activity)                                  | 活跃度快照与定时刷新                                                                           |
| 通知路由  | [`fusion/adapters/notify_router.py`](fusion/adapters/notify_router.py) | 邮件 / 企业微信 / 钉钉 / 飞书四通道收敛于单文件                                                         |
| 定时与派发 | [`scheduler/`](scheduler)                                              | 底座任务类型注册表 + 主循环，融合任务只登记类型、不自建线程                                                      |

> 约定：融合层不修改底座既有表结构与调度核心循环，新增表统一使用 `fusion_` 前缀。

***

## 系统架构

```
                    ┌───────────────────────── 前端 (React + Vite) ─────────────────────────┐
                    │  用户端  /analysis /reports /picker /longhubang /macro /news-flow     │
                    │          /sector /monitor /portfolio-jobs /trading /review /backtest  │
                    │          /invite /wallet /subscription …                              │
                    │  运营端  /<TA_ADMIN_PATH>/  dashboard users plans orders 配置 日志 …   │
                    └───────────────────────────────┬───────────────────────────────────────┘
                                                    │ HTTP / SSE
        ┌───────────────────────────────────────────▼───────────────────────────────────────┐
        │                              后端 (FastAPI)  api/                                  │
        │  /v1/**            用户端接口（分析、报告、自选、Token、回测…）                       │
        │  /v1/fusion/**     融合层接口（选股、龙虎榜、宏观、新闻、板块、盯盘、交易、复盘…）      │
        │  /<admin_path>/**  运营端接口（api/admin/）                                          │
        │  /metrics /healthz 可观测性端点                                                      │
        └───────┬───────────────────────────┬──────────────────────────┬────────────────────┘
                │                           │                          │
        ┌───────▼────────┐        ┌─────────▼─────────┐       ┌────────▼────────┐
        │  融合层 fusion/ │        │  底座 tradingagents/│       │  调度 scheduler/ │
        │  选股/龙虎榜/宏观 │◄──────►│  智能体图 / 数据流 / │       │  任务类型注册表 + │
        │  新闻/板块/盯盘…  │        │  LLM 客户端 / 提示词 │       │  主循环           │
        └───────┬────────┘        └─────────┬─────────┘       └────────┬────────┘
                └───────────────┬───────────┘                          │
                        ┌───────▼───────────────────────────────────────▼───────┐
                        │            MySQL 8.x  +  可选 Redis                     │
                        └────────────────────────────────────────────────────────┘
```

调度角色可拆分为独立容器（见「快速开始 · 拓扑 B」）。

***

## 数据源与降级链

所有对外取数统一走同一条降级链执行器，业务代码不允许直接调用数据源接口：

```
第 0 级  本地存储
         ├─ 新鲜 → 直接返回
         └─ 落后 → ①后台补数（不阻塞本次请求）②同时走网络降级链
第 1..N 级  网络源，按优先级顺序执行，任一级成功即停
全链失败 → 字段置空并记录 degraded_filters
```

- 链实现位于 [`fusion/adapters/`](fusion/adapters)（字段声明 `field_spec` / 执行器 `field_executor` / 链 `chain` / 熔断 `breaker` / 本地层 `local_tier`）与 [`tradingagents/dataflows/`](tradingagents/dataflows)。
- A 股可用 provider 位于 [`tradingagents/dataflows/providers/`](tradingagents/dataflows/providers)：`tdx`（本地行情）、`tushare`、`wencai`、`cn_akshare`、`cn_baostock`、`yfinance`、`alpha_vantage` 等。
- 机械校验：[`tests/architecture/test_data_source_chain.py`](tests/architecture/test_data_source_chain.py) 扫描业务模块，出现直连即失败。
- 健康快照：`GET /v1/fusion/health` 暴露各模块开关、provider 数量、主源 / 降级链与最近一次取数事实（不回显凭据）。

***

## 技术栈

| 层   | 选型                                                                                                       |
| --- | -------------------------------------------------------------------------------------------------------- |
| 后端  | Python ≥ 3.10、FastAPI、Uvicorn、SQLAlchemy 2.x、PyJWT、cryptography、json-repair                              |
| 智能体 | LangGraph、LangChain（OpenAI / Anthropic / Google GenAI）                                                   |
| 数据  | pandas、akshare、baostock、yfinance、stockstats、jieba（中文分词）                                                  |
| 存储  | MySQL 8.x（PyMySQL）、Redis（分开部署时共享任务状态）                                                                    |
| 前端  | React 18、TypeScript、Vite、Tailwind CSS 4、Zustand、React Router 7、Recharts、lightweight-charts、@xyflow/react |
| 部署  | Docker / Docker Compose（单体与分开部署两套编排）                                                                     |
| 测试  | pytest（后端）、vitest（前端）                                                                                    |

***

## 快速开始

### 拓扑 A：单容器（默认，推荐个人使用）

镜像在同一容器内同时启动 API 服务与定时任务调度器，无需 Redis。

```bash
# 生成主密钥（生产必填）
export TA_APP_SECRET_KEY=$(openssl rand -base64 32)

# 一条命令启动
docker compose up -d
```

访问 `http://localhost:8000` 即可使用。数据库为外部 MySQL 8.x，连接串由 `MYSQL_*` / `DATABASE_URL` 拼成（见 `docker-compose.yml`）。

### 拓扑 B：分开部署（API / 调度器 / Redis 各自容器）

```bash
export TA_APP_SECRET_KEY=$(openssl rand -base64 32)
docker compose -f docker-compose.split.yml up -d
```

- API 容器设 `TA_DISABLE_SCHEDULER=1`，调度器容器设 `TA_DISABLE_API=1`。
- 同一数据库不要同时运行多个调度器实例，否则定时任务可能重复触发。

### 本地开发

```bash
# 后端（仅 API）
pip install -r requirements.txt
uvicorn api.main:app --reload --port 8000     # 或安装后用入口 tradingagents-api

# 调度器（另开终端）
python -m scheduler.main                      # 入口 tradingagents-scheduler:sync_main

# 前端
cd frontend
npm install
npm run dev                   # 默认 http://localhost:5173
```

前端开发服务器已在 `frontend/vite.config.ts` 内置 `/v1`、`/api`、`/<TA_ADMIN_PATH>/api`、`/healthz` 等代理到 `http://localhost:8000`；不设置 `VITE_API_URL` 时前端回退到 `window.location.origin`。

***

## 配置分层

配置分为两层，**运行期只认数据库**（除下列九项基础设施外，写进 `.env` 不会生效）：

1. **`.env` / 环境变量 —— 只放九项启动期基础设施**：
   `TA_ADMIN_SUPER_EMAIL`、`TA_ADMIN_SUPER_PASSWORD`、`MYSQL_USER`、`MYSQL_PASSWORD`、`MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、`TA_APP_SECRET_KEY`、`ENV`。
2. **凭据 —— 运营端「系统配置」维护，密文入库**：模型 Key、Tushare / 问财令牌、通知 Webhook、SMTP、视觉模型 Key，存进 `admin_config` 的 `sysconfig.<KEY>` 行。
3. **业务参数 —— `fusion_config` 表**：功能开关、数据源参数、采集参数、模型名、通知开关等，运营端保存即生效。

完整变量清单见 [guide/configuration.md](guide/configuration.md)。

> `TA_APP_SECRET_KEY` 用于加密用户 API Key 与签发 JWT，生产环境（`ENV=prod`）必填，未设置时服务拒绝启动；设置后不可更改。

***

## 目录结构

```
TradingAgents-Ultra/
├── api/                    后端（FastAPI）：main.py 用户端 + admin/ 运营端 + fusion/ 融合端点 + services/
├── admin/                  运营端数据层：账户 / 计费 / 钱包 / 分销 / 实名 / 配置 / RBAC / 安全（验证码, TOTP）
├── fusion/                 融合层业务实现：picker / longhubang / macro / news / sector / monitor / portfolio /
│                           trading / review / activity / batch / adapters / config / market
├── scheduler/              调度器：main.py 主循环 + 任务类型注册表
├── tradingagents/          底座：agents / graph / dataflows / llm_clients / prompts / default_config
├── frontend/               前端（React + TS + Vite）：src/pages（用户端 + admin/ + fusion/）+ tests/
├── scripts/                运维脚本：backup_mysql.py、gen_sql_init.py、rotate_secret.py、sync_industry_map.py
├── sql/                    建表脚本：init.sql、fusion_usage_daily.sql
├── skills/                 可复用技能：tradingagents-analysis/SKILL.md
├── guide/                  部署与配置文档
├── tests/                  后端测试（含 architecture/ 架构约束测试）
├── assets/                 文档配图
├── Dockerfile / Dockerfile.srv2
├── docker-compose.yml      单体编排
├── docker-compose.split.yml 分开部署编排
└── pyproject.toml / requirements.txt
```

***

## 测试

```bash
# 后端
pytest                       # 全部用例；默认拦截出网，需联网的用例标注 @pytest.mark.allow_network

# 前端
cd frontend
npm run lint
npm run test                 # vitest
```

关键约束：`tests/architecture/test_data_source_chain.py` 是数据源降级链的架构门禁，业务模块一旦直连数据源即失败。

***

## 监控与备份

- **指标**：`GET /metrics` 返回 Prometheus 文本格式（process / business / dependency 三组），**不做鉴权**，上线时应在反向代理层限制来源 IP。
- **健康检查**：`/healthz` 与 `/v1/fusion/health`。
- **备份**：`scripts/backup_mysql.py` 用 `mysqldump` 打全库，文件名带时间戳，默认保留最近 7 份，口令只从环境变量读取。
- **密钥轮换**：`scripts/rotate_secret.py`。

***

## 文档

| 文档                                               | 内容                 |
| ------------------------------------------------ | ------------------ |
| [guide/README.md](guide/README.md)               | 配置与部署指南入口          |
| [guide/deployment.md](guide/deployment.md)       | 部署拓扑、旧版镜像升级、常用运维操作 |
| [guide/configuration.md](guide/configuration.md) | 全部环境变量与配置键参考       |
| [CHANGELOG.md](CHANGELOG.md)                     | 版本与融合一期各模块变更记录     |

***

## 许可证与合规
