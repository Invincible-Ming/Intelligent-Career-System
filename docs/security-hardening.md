# 本地部署与资源防刷加固

2026-11-15 已在本机完成现有 PostgreSQL / MinIO 的迁移，保留原有命名数据卷。后端新增回归测试覆盖积分拒绝、并发预算和真实 Uvicorn HTTP / WebSocket 票据日志。

## 数据库账号和启动

- `backend/.env` 的 `DATABASE_URL` 使用 `career_app`。它可以读写业务表及 LangGraph 检查点，不能建表、建库、创建角色、绕过 RLS 或执行超级用户操作。数据归属授权仍由服务端执行；这不是数据库逐用户 RLS 隔离。
- 管理连接单独保存在 `deploy/.local/database-admin.env`，权限为 `0600`，仅由独立维护进程加载。API、Worker 不读取该文件。
- `DATABASE_AUTO_MIGRATE=false` 为默认值，HTTP 启动只检查表、字段和运行角色权限；核心数据库不可用时停止启动。`deploy/migrate_database.py` 只在自己的进程里启用迁移权限，执行增量 DDL 和运行角色授权。
- `./start.sh --reload` 会先运行迁移脚本，再启动业务进程。只在本机访问可运行 `./start.sh --local --reload`。独立使用 Uvicorn 时，先在项目根目录运行 `python deploy/migrate_database.py`，再到 `backend` 启动 Uvicorn。
- 不要删除 `deploy/.local/database-admin.env`。部署到多人服务器时，应把迁移凭证交给独立运维账号或 Secret 管理系统；同一 macOS 用户拥有的文件并不构成 OS 权限隔离。

一次性迁移现有旧部署的命令是 `python deploy/harden_local_storage.py`（使用 career-agent Python）。脚本备份数据库并验证备份目录、轮换旧管理密码、验证运行账号后再更新配置，最后用同一镜像 ID 和同一数据卷重建本地端口绑定。它不适用于任意未知 Docker 网络或挂载配置，也不会删除数据卷。备份在 `deploy/.local/security/`，包含敏感配置，不能提交 Git；不要把旧 `.env` 直接覆盖回来，旧密码已轮换。

`./start.sh stop --containers` 现已包含单容器 `career-milvus`，仍保留其数据卷。

PostgreSQL 的 5432 和 MinIO 的 9000/9001 只绑定 `127.0.0.1`。启动器会拒绝继续使用向所有网卡开放的这两个存储容器。MinIO 本次保留原有访问凭证；收紧的是网络入口。

## Worker 积分不足

`InsufficientCredits` 会绕过模型重试，交给 Worker 明确处理。一个节点尚未产生新的积分调用记录时发生拒绝，该节点退回 `pending`，任务立即结束并释放租约；补充积分后可以继续，已完成节点不再执行。若本节点已经产生调用记录，或并行步骤仍有结果不确定的调用，则保守保留费用风险确认。

新增 `mobile_jobs.failure_code` 区分 `insufficient_credits`、`daily_budget` 和 `uncertain`。服务端重试接口会独立核验费用风险确认，前端只对真正不确定的重试显示相应确认。

## MCP 与票据

MCP 搜索、文档解析和工作区导出共用 Runner 的容器名额和有界等待队列，默认全局 8、每用户 2。资源排满、超时及断开后的处理和最新配置见 [后台任务与容器并发](background-concurrency.md)。旧的 MCP 专用排队参数已统一为 `SANDBOX_QUEUE_SECONDS` 和 `SANDBOX_MAX_WAITERS`。

应用访问日志不记录查询参数原值；Uvicorn HTTP 和 WebSocket 日志也统一遮蔽整个 URL 查询串。启动器关闭重复 HTTP access log，手工启动 Uvicorn 仍保留脱敏过滤。已生成独立 `TTS_TICKET_SECRET`，旧能力票据会失效，需要重新进入语音面试取得新票据。

## 注册及模型积分预算

默认规则可在 `backend/.env` 覆盖：

| 配置 | 默认值 | 作用 |
|---|---:|---|
| `AUTH_REGISTRATIONS_PER_IP_DAY` | 5 | 同一服务端认定来源 IP 每日注册尝试上限 |
| `AUTH_REGISTRATIONS_PER_DAY` | 100 | 全站每日注册尝试上限 |
| `CREDITS_INITIAL_GLOBAL_DAILY_POINTS` | 10000 | 全站每日初始积分赠送总量上限 |
| `CREDITS_GLOBAL_DAILY_SPEND_POINTS` | 1000 | 积分计费模型调用的全站每日预留及消耗上限 |

上表限制的日窗口采用 UTC 00:00，即北京时间 08:00。初始 100 分保留；每日签到仍按北京时间自然日计算。注册账号和初始钱包在同一事务提交；赠送额度不足不会留下半完成的注册账号。全局模型预算采用数据库事务锁和积分流水校验，包含未结算的预留量，跨用户、跨 API / Worker 进程生效。

这不是人民币账单硬上限：模型实际定价、免费额度及未接入积分账本的语音服务仍需按其各自规则管理。已明确授权的离线维护（无 `billing_scope`）继续不扣应用积分，也不占该积分预算，仍消耗真实模型 API 额度。

注册限制不能识别一个真人持有多个 IP；没有实现手机验证或验证码。共享校园网络、代理或隧道可能被识别为同一来源，必要时调整上限。应用只使用 ASGI 层已经处理的客户端地址，不单独信任可伪造的 `X-Forwarded-For`。

## 开发依赖与验证

升级 Vitest 5.1、Vue Test Utils 2.5.1，并锁定已修复的 glob / minimatch 依赖范围，`package-lock.json` 必须一同保留。依据 [Vitest 迁移文档](https://vitest.dev/guide/migration/) 核对 Node 和 Vite 要求；项目声明支持 Node 22.18+、24.12+ 或 26+。不能只删除 lock 文件来“修复”审计。

本轮验证：后端 200 项、前端 45 项通过；前端类型检查及生产构建通过，完整与生产依赖 `npm audit` 均为 0。测试没有调用付费大模型。测试夹具只在临时 schema 创建/删除测试数据；建表所需的管理连接只在测试进程读取，CI 可用 `CAREER_TEST_DATABASE_URL` 指定独立测试库。尚有 LangGraph / langchain-community 的既有弃用警告，后续应单独迁移依赖 API。
