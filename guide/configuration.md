# 环境变量配置参考

本文档列出 TradingAgents 的配置项与读取口径。

## 配置分层（先读这一节）

- **`.env` / 环境变量只放九项启动期基础设施**：`TA_ADMIN_SUPER_EMAIL`、`TA_ADMIN_SUPER_PASSWORD`、
  `MYSQL_USER`、`MYSQL_PASSWORD`、`MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、
  `TA_APP_SECRET_KEY`、`ENV`。
- **凭据统一在运营端配置，密文入库**：模型 Key、Tushare / 问财凭据、通知 Webhook、SMTP 六项、
  视觉模型 Key 一律在运营端「系统配置 → 运营业务参数」维护，值以密文存进 `admin_config`
  的 `sysconfig.<KEY>` 行；运行期只从该行解密读取，写进 `.env` 或进程环境不会生效。
- **其它运营业务参数落 `fusion_config` 表**（功能开关、数据源参数、采集参数、模型名、通知开关…），
  运营端保存即生效。下面各节里，注明「配置键」的指数据库配置项；未注明的底座 / 部署期变量
  （语言、任务超时、调度并发、容器角色、存储路径等）仍按本表从环境变量读取。

约定：

- **加粗**的变量是大多数部署必须关注的；其余保持默认即可。
- 除特别说明外，布尔类取值以 `1/true/yes/on`（大小写不限）为真。
- 新增或调整配置项时，请同步更新本文档（维护约定）。

## 核心 LLM 接入

模型也可以在网页「设置」中按用户配置；以下服务端配置作为全局默认与兜底。

系统兜底模型 Key（`TA_API_KEY`）只在运营端「平台兜底模型接入」填写，密文入库；它不再从
`.env` 读取。用户未在页面配置自己的 Key 时，由 `ALLOW_SERVER_LLM_FALLBACK` 决定是否用它兜底。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `TA_BASE_URL` | `https://api.openai.com/v1` | 主 LLM 的 Base URL，可指向任何 OpenAI 兼容服务 |
| `TA_LLM_PROVIDER` | `openai` | 服务商：`openai` / `xai` / `openrouter` / `ollama` / `deepseek`。为 xai/openrouter/deepseek 时 Base URL 自动切换，无需手填 |
| `TA_LLM_QUICK` | `gpt-4o-mini` | 快速模型（信息整理、快报等高频调用） |
| `TA_LLM_DEEP` | `gpt-4o` | 深度模型（研究员辩论、最终决策） |
| `DEEPSEEK_API_KEY` | （空） | provider 为 `deepseek` 时读取 |
| `XAI_API_KEY` | （空） | provider 为 `xai` 时读取 |
| `OPENROUTER_API_KEY` | （空） | provider 为 `openrouter` 时读取 |
| `ALLOW_SERVER_LLM_FALLBACK` | `1` | 用户未配置自己的模型 Key 时，是否允许使用服务端 `TA_API_KEY`。多用户部署建议设为 `0`，避免被盗刷 |

> provider 为 `ollama` 时固定使用 `http://localhost:11434/v1`，Key 为占位符 `ollama`，无需配置。

## 安全

| 变量 | 默认值 | 说明 |
|------|--------|------|
| **`TA_APP_SECRET_KEY`** | （空，不安全） | 加密用户 LLM API Key、签发登录 JWT 的主密钥。**生产环境必须设置**，生成：`openssl rand -base64 32`。首次设置会自动把已有数据从默认密钥迁移到新密钥；设置后不可更改 |

## 分析行为

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `TA_LANGUAGE` | `zh` | 提示词语言：`auto` / `zh` / `en` |
| `TA_MAX_DEBATE` | `2` | 研究员辩论轮数（1-5） |
| `TA_MAX_RISK` | `1` | 风险讨论轮数（1-5） |
| `TA_TRACE` | `1` | 运行日志追踪：`1` 开启 / `0` 关闭 |

## 任务生命周期（超时）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `TA_JOB_TIMEOUT` | `1800` | **软期限**（秒）。到期仅发出 `job.overtime` 提醒，任务继续运行。`0` 禁用提醒 |
| `TA_JOB_HARD_TIMEOUT` | `7200` | **硬上限**（秒）。到期取消任务并标记失败，释放调度资源。`0` 禁用。若小于等于软期限，则不发提醒直接按硬上限处理 |
| `JOB_STATE_TTL` | `86400` | Redis 任务状态哈希的 TTL（秒），仅配置 `REDIS_URL` 时生效 |
| `INMEMORY_JOB_TTL` | `600` | 内存 job store 中已完成任务的保留时间（秒） |
| `JOB_EVENT_QUEUE_MAXSIZE` | `2000` | SSE 事件队列上限 |

## 调度器

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SCHEDULER_CONCURRENCY` | `3` | 定时分析并发数（scheduler 进程内的信号量） |

## 容器角色（Docker 入口）

公共镜像默认在同一容器内同时启动 API 与调度器，详见 [deployment.md](deployment.md)。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `TA_DISABLE_API` | （空） | 设为真时本容器不启动 API（调度器容器使用） |
| `TA_DISABLE_SCHEDULER` | （空） | 设为真时本容器不启动调度器（API 容器使用）。两者同设视为误配置，入口直接退出 |

## 状态与存储

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `DATABASE_URL` | 由 `MYSQL_*` 拼出的 MySQL 8.x 连接串 | SQLAlchemy 数据库地址。缺省按 `MYSQL_USER`/`MYSQL_PASSWORD`/`MYSQL_HOST`/`MYSQL_PORT`/`MYSQL_DATABASE` 拼成 `mysql+pymysql://…?charset=utf8mb4`；单机调试与测试可用同一台 MySQL 上的独立库 |
| `REDIS_URL` | （空） | 如 `redis://host:6379/0`。设置后任务状态/SSE 事件走 Redis（多进程共享）；不设置为进程内内存态 |
| `UPLOAD_DIR` | 项目根 `uploads/`（容器内 `/app/uploads`） | 上传文件（头像等）目录。注意不在挂载的 `/app/data` 下，容器重建后头像会丢失；需要持久化时设为 `/app/data/uploads` |
| `TA_RESULTS_DIR` | `./results` | 分析中间产物目录 |

### 数据库：compose 只起应用，库是外部实例

`docker-compose.yml` **只起应用容器**，不定义数据库：文件里没有 `mysql` 服务，也没有 `depends_on`。
`DATABASE_URL` 里的 `mysql` 是**网络内可达的外部主机名**（生产是独立容器，与 `ta-app` 同挂
`1panel-network`），要连别的实例就改 `MYSQL_HOST`。不在 compose 里再定义一套库，是为了不造出
「一个部署两套数据库」这种分叉。

`MYSQL_USER` / `MYSQL_PASSWORD` 在 compose 里**故意没有默认值**（写的是 `${MYSQL_USER}`、
`${MYSQL_PASSWORD}`，没有 `:-` 兜底值）：变量缺了这两段就是空串，连接串成
`mysql+pymysql://ta_app:@mysql:3306/trading_ai?charset=utf8mb4`，MySQL 认证直接拒绝
（`1045 Access denied ... (using password: NO)`），应用启动即报错。口令缺失必须报错，
**不许**给口令加默认值——那等于静默降级成空口令去连库。

`DATABASE_URL` 没显式给时按 `api/db_url.py` 的口径拼，代码侧的缺省值：

- `MYSQL_HOST` 缺省 `127.0.0.1`、`MYSQL_PORT` 缺省 `3306`、`MYSQL_DATABASE` 缺省 `trading_ai`
- `MYSQL_USER` 缺省 `ta_app`：这是账号名兜底，不是口令兜底
- `MYSQL_PASSWORD` 缺省空串：空口令连库会被 MySQL 拒绝，报的是认证错误，不会静默连上
- 口令里有 `@`、`:`、`/`、`#`、`%` 或空格时不用手工转义：账号与口令都先做 URL 编码
  （空格编成 `%20` 而不是 `+`，连接串解析只认 `%20`）

## 邮件服务（SMTP）

用于邮箱验证码登录与分析报告邮件推送。六项 SMTP 配置只在运营端「配置中心 → 运营业务参数」
维护（服务器 / 端口 / 加密方式 / 发件邮箱 / 登录账号 / 口令），保存即生效；不配置 `MAIL_HOST`
则邮件功能整体关闭：登录验证码打印到后端日志，非生产环境（`APP_ENV≠production`）下还会直接
返回给前端展示。

这六项**不再读环境变量**：`.env` 里写同名变量不会生效。下表列的是数据库配置键与默认值，
供排查时对照。

| 配置键 | 默认值 | 说明 |
|------|--------|------|
| `MAIL_HOST` | （空） | SMTP 服务器。别名：`MAIL_SERVER`、`SMTP_HOST` |
| `MAIL_PORT` | `587` | SMTP 端口。别名：`SMTP_PORT` |
| `MAIL_USER` | （空） | SMTP 账号。别名：`MAIL_USERNAME`、`SMTP_USER` |
| `MAIL_PASS` | （空） | SMTP 授权码/密码。别名：`MAIL_PASSWORD`、`SMTP_PASSWORD` |
| `MAIL_FROM` | 同 `MAIL_USER`（为空则 `noreply@example.com`） | 发件人地址/名称。别名：`SMTP_FROM` |
| `MAIL_STARTTLS` | `1` | 使用 STARTTLS（587 端口常用）。别名：`SMTP_TLS`。注意为反向解析：仅 `0/false/off/no` 为关 |
| `MAIL_SSL` | `0` | 使用 SSL/TLS 直连（465 端口常用，与 STARTTLS 二选一）。别名：`MAIL_SSL_TLS` |

## VLM 截图识别（持仓截图）

`TA_VLM_API_KEY` 在运营端「平台兜底模型接入」填写，密文入库（`admin_config` 的
`sysconfig.TA_VLM_API_KEY` 行），运行期解密读取；不配置则截图识别不可用。

端点、模型名、协议与图片编码方式写死在代码里，不是可配项、也不读环境变量：
`https://open.bigmodel.cn/api/paas/v4` + `glm-4.6v-flash`（OpenAI 兼容协议，裸 base64）。

## 数据源

`FUSION_TUSHARE_TOKEN`、`FUSION_WENCAI_COOKIE`、`FUSION_TDX_ENDPOINT` 三项在运营端
「数据供应商」分组填写并落库，进程启动时注入 provider；provider 不读环境变量。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `ALPHA_VANTAGE_API_KEY` | （空） | Alpha Vantage（美股数据） |

## 网络与前端

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `FRONTEND_URL` | （空） | 前端地址，用于拼接邮件中的报告链接等 |
| `CORS_ALLOW_ORIGINS` | （空） | 额外允许的跨域来源，逗号分隔 |
| `CORS_ALLOW_ORIGIN_REGEX` | （空） | 跨域来源正则（如允许某域名全部子域） |
| `TA_SOCKET_DEFAULT_TIMEOUT` | `60` | 全局 socket 默认超时（秒），防止数据源库僵死占满线程池 |
| `TA_DATA_FETCH_TIMEOUT` | `300` | 单次数据抓取超时（秒） |
| `TA_TRUSTED_PROXIES` | （空） | 可信反向代理的 IP/CIDR，逗号分隔（如 `127.0.0.1/32,10.0.0.0/8`）。仅当直连来源 `request.client.host` 命中列表时才读 `CF-Connecting-IP`（优先）或 `X-Forwarded-For`（取最左一段）；空 = 谁都不信任，全部用直连来源。**把不可信来源误配进白名单，等于重新打开 IP 伪造口子**（限流与审计日志会再次失真） |

代理头要分两层收口，缺一不可：应用层用 `TA_TRUSTED_PROXIES` 判信任边界；反代层仍要
`proxy_set_header X-Forwarded-For $remote_addr` 覆盖外部伪造头（卡E 已写，见
`deploy/nginx/ai_trading.conf`）。头里的值解析不成合法 IP 时按「未提供」处理；
`X-Forwarded-For` 多段只取最左一段，最左段非法就整头弃用。

## 高级调优（普通用户无需修改）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `ANYIO_THREAD_LIMIT` | `64` | AnyIO 同步端点线程上限（默认等于连接池容量 `pool_size 44 + max_overflow 20`） |
| `ASYNCIO_DEFAULT_EXECUTOR_WORKERS` | `64` | `asyncio.to_thread` 默认线程池大小；scheduler 进程为 `max(64, 并发数×16)` |
| `LOG_LEVEL` | `INFO` | 日志级别 |
| `TA_MAX_WORKERS` | `2` | API 进程内预留的小型线程池（当前代码基本未使用），无需调整 |
| `ENV` | （空） | 设为 `prod` 时关闭 `/docs`、`/redoc`、`/openapi.json` |
| `APP_ENV` | `development` | 设为 `production` 时，未配置 SMTP 的登录验证码不再返回给前端展示（仍会打印到后端日志） |
| `APP_VERSION` | 镜像构建注入 | 版本号，一般由 CI 通过 `--build-arg VERSION=` 设置 |
