# 后台任务与容器并发

所有应用配置写在 `backend/.env`。修改后在任务空闲时运行 `./start.sh restart --reload`，让独立 Worker 和 Runner 一并加载配置；只重载 FastAPI 不会改变已有 Worker 的并发。

## 当前参数

| 场景 | 配置 | 当前值 | 范围 |
|---|---|---:|---|
| 长任务执行 | `TASK_WORKER_CONCURRENCY` | 4 | 每个 Worker 进程 |
| 长任务执行 | `MOBILE_JOB_MAX_WORKERS` | 16 | 所有 API / Worker 进程共享 |
| 长任务排队及执行 | `TASK_MAX_OUTSTANDING` | 128 | 全站 |
| 长任务排队及执行 | `TASK_MAX_OUTSTANDING_PER_USER` | 8 | 每用户，管理员也遵守 |
| 生成等重操作 | `MAX_CONCURRENT_OPERATIONS` | 2 | 每用户，长任务领取时沿用此限制 |
| 文档解析 | `DOCUMENT_PARSE_CONCURRENCY` | 2 | 单个解析 Worker 的 RabbitMQ prefetch |
| 文档索引 | `DOCUMENT_INDEX_CONCURRENCY` | 2 | 单个索引 Worker 的 RabbitMQ prefetch |
| 文档解析 | `DOCUMENT_PARSE_MAX_ACTIVE` | 4 | 所有解析 Worker 共享 |
| 文档索引 | `DOCUMENT_INDEX_MAX_ACTIVE` | 4 | 所有索引 Worker 共享 |
| 文档解析及索引合计 | `DOCUMENT_MAX_ACTIVE_PER_USER` | 4 | 每用户 |
| 一次性沙箱容器 | `SANDBOX_MAX_CONCURRENT` | 8 | 同一 Runner 的解析、MCP、工作区导出合计 |
| 一次性沙箱容器 | `SANDBOX_MAX_CONCURRENT_PER_USER` | 2 | 每用户，跨这三类操作合计 |
| 等待容器的请求 | `SANDBOX_MAX_WAITERS` | 64 | 同一 Runner 合计，不含运行中的容器 |
| 等待容器的请求 | `SANDBOX_MAX_WAITERS_PER_USER` | 8 | 每用户 |
| 容器排队超时 | `SANDBOX_QUEUE_SECONDS` | 15 秒 | 三类容器统一使用 |

默认只启动一个长任务 Worker，因此当前实际最多同时执行 **4 个长任务**；增加 Worker 后，全站仍最多 16 个。解析和索引各一个进程时仍各处理 2 个，增加进程后分别最多 4 个。它们是不同资源层的限制，不表示会同时加载同样数量的大模型。

这些容器上限不包括 PostgreSQL、MinIO、Milvus 等长期运行的基础设施，也不是 Docker Desktop 总内存硬上限。本地模型仍沿用已有的共享推理调度。

## 如何防止并发失控

### 长任务

提交和手工重试通过同一个 PostgreSQL 事务锁检查全局、个人待处理数量，超额返回 HTTP 429 和 `Retry-After`。同一请求 ID 的重复提交复用原记录，不重复占位。个人上限统计排队与正在执行的任务，完成、失败、取消后释放。

Worker 领取前检查全局有效租约和用户操作租约。查询在 `LIMIT` 前排除已经满额的用户，避免前 32 条全是某些用户的待处理任务时，其他用户迟迟领不到任务。执行租约、心跳、检查点和已完成节点复用仍保持原逻辑。

### 文档队列

RabbitMQ prefetch 只约束一个消费者，不能阻止启动多个消费者后并发倍增。因此在领取 `document_jobs` 时额外使用数据库事务锁：按类型检查有效执行租约，按用户检查解析与索引合计执行量。

容量不足时先把任务写回 `pending`，设置下一次可投递时间，再 ACK；outbox 后续重新投递。不会丢弃数据库任务，不会进行高频 NACK 循环，也不增加处理尝试次数。即使 Worker 已取得文档任务，但 Runner 容器暂时繁忙，也会回到排队状态，撤销该次资源拒绝带来的尝试计数。

### 容器

`deploy/sandbox/admission.py` 统一管理全局和个人名额。符合条件的请求按等待顺序取得名额；某个用户已满额时会跳过它，让其他用户使用仍然空闲的资源。

返回的容器租约只由对应清理任务释放。HTTP / WebSocket 断开、超时、启动失败时都清理；取消恰好撞上名额发放也不会遗留占位。Docker 暂不可用时继续保留该名额，确认容器删除或不存在后才放行后续请求。工作区导出也使用独立清理任务，避免请求取消后提前归还名额。

Runner 私有 `/health` 提供容器 `active`、`queued`、`max_active`、`max_active_per_user` 数量，不返回用户 ID。Runner 必须保持单进程、单实例控制同一套沙箱；多台 Runner 的资源上限按实例分别计算。

一键启动只把上述非敏感 Runner 配置透传过去，不把数据库管理凭证或模型密钥传进沙箱。手工或 systemd 启动 Runner 时需单独设置这些环境变量，默认值相同。

## 验证

测试覆盖多 Worker 同时领取、全局及个人队列上限、超过首批 32 条的公平领取、RabbitMQ 容量延后提交再 ACK、解析与索引共享用户限制，以及三类容器共享名额、排队满额、取消与名额发放竞态、清理后归还。

真实 Docker 测试提交 6 个工作区请求，以“全局 2、每用户 1”验证排队和回收；测试过程不调用付费大模型、不修改业务用户数据。
