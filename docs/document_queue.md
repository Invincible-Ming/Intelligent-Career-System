# RabbitMQ 文档后台任务

```text
Web / 小程序上传 → MinIO 保存原文件
  → PostgreSQL 同一事务保存 documents + document_jobs → HTTP 202 返回 ID
  → 投递器 → RabbitMQ .parse 队列 → 解析 Worker
  → 下载 → Docker 沙箱解析 / 按需 OCR → 按类型分块 → PostgreSQL
  → 混合检索用户：同事务创建索引任务 → 投递器 → .index 队列
  → 索引 Worker → Embedding → Milvus
  → Web / 小程序按需查询真实阶段
```

## 启动

在项目根目录运行原来的 `./start.sh` 即可，脚本管理一个 RabbitMQ 容器及 `document_parse_worker`、`document_index_worker` 两个独立进程。
`./start.sh status` 查看 Worker；`./start.sh stop` 会停止 Worker，默认保留容器和数据卷。

手动启动时，保留原有 PostgreSQL、MinIO、Redis、Milvus、沙箱 Runner、前后端等服务，在根目录另执行：

```bash
conda activate career-agent
python -m pip install -r backend/requirements.txt
python backend/scripts/setup_rabbitmq.py
docker compose --env-file deploy/.local/rabbitmq.env -f deploy/docker-compose.rabbitmq.yml up -d --wait
```

另开一个终端：

```bash
conda activate career-agent
cd backend
python scripts/document_worker.py --kind parse
```

再开一个终端运行索引消费者：

```bash
conda activate career-agent
cd backend
python scripts/document_worker.py --kind index
```

后端及两个 Worker 需重启以加载新代码。脚本生成随机 RabbitMQ 密码，将容器凭据保存在仅当前用户可读的 `deploy/.local/rabbitmq.env`。不要提交这两个配置文件。默认 AMQP 端口为 5672，管理端口为 15672，均只绑定 127.0.0.1。遇到冲突时，修改 `backend/.env` 中本机 `RABBITMQ_URL` 的端口，脚本会同步 AMQP 映射。管理端口可在 `deploy/.local/rabbitmq.env` 中通过 `CAREER_RABBITMQ_MANAGEMENT_PORT` 指定。数据卷保留时，修改环境变量不会自动修改 RabbitMQ 中已有账号的密码，需同步轮换两端。

先在项目根目录运行 `python deploy/migrate_database.py` 完成增量建表，再启动后端和 Worker。一键启动已安排此顺序；Worker 不重复执行 DDL，也不会创建不使用的 LangGraph 连接池。

消费者 prefetch、跨进程执行限制和共用沙箱队列见 [后台任务与容器并发](background-concurrency.md)。

## 可靠性与资源边界

- `documents.status` 保持 `processing / ready / failed`，新增 `processing_stage` 与 `processing_attempts`。已解析但索引未完成的文件可预览；检索只使用当前版本已就绪的公共及本人索引，其他文件准备中或失败不阻断可用资料。指定类型的检索范围完全未就绪时仍提示等待或重试，避免将不可用误报成无匹配。
- `document_jobs` 兼作事务发件箱和执行记录，主键为 `(document_id, kind)`，任务类型为 `parse / index`。后端与 Worker 均可投递，数据库行锁避免冲突。索引补建由后端独立后台任务每 5 秒维护，索引维护等待或失败不会阻塞消息投递；解析完成仅为当前文档创建索引任务。RabbitMQ 故障时上传仍保存待办，恢复后重新投递。
- 消息持久化、队列持久化、手动 ACK、发布确认；发布与数据库提交之间崩溃可能重复投递，Worker 用代次、状态、行锁与租约排除重复执行。错误结构的消息进入 `.dead` 队列。消息只含文档 ID、类型和代次，不含正文、密钥或客户端提供的用户归属。
- 上传事务只保存文档与 outbox 并提交。投递器用短事务及 SKIP LOCKED 预留最多 16 条任务，提交后在事务外发布，单进程并发 4、单次网络上限 10 秒；再用短事务按投递 token、代次与 60 秒预留租约确认。消费者无需等待网络发布事务，领取或容量延期会清除投递 token，晚确认不会覆盖消费状态。发布崩溃后预留过期可重投，失败写入退避且不增加执行次数。短暂的领取／重置锁冲突仍等待至多 5 秒，超时 NACK/requeue，不将撞锁误判成任务不存在。
- 默认解析并发 **2**、索引并发 **2**，合计 **4**；每类独立 channel、prefetch 和消费者。解析积压不会占用索引消费名额，但二者仍共享机器 CPU、内存和数据库资源。多个 Worker 总并发为各进程之和，仍受 Runner 限制；M2 8 GB 可从此配置起步，根据 Docker 内存和 OCR、向量服务负载调整。
- 租约默认 60 秒，每 20 秒续约；续约失败会取消当前消费，投递器回收过期执行。统一使用 PostgreSQL 时间，避免宿主机与 Docker 时钟差。结果与完成标记同事务提交，旧执行无法覆盖新的结果。
- 临时故障最多执行 3 次，指数退避从 5 秒开始；文档无有效文本、权限问题、OCR 配置/额度错误、积分不足会终止，可修正后手动重试。达到上限的索引任务与索引状态同步标记失败，定时补建不清零次数；手动重试或模型配置变化才重建任务。手动重试增加代次，使旧消息失效。解析和索引仍分别受原有耗时、模型调用次数及积分预算限制。
- Worker 强制退出后，在租约过期与投递轮询后恢复，不会在退出瞬间立即恢复；正常完成后同一消息只确认，不重复解析。
- Milvus 不能与 PostgreSQL 做原子事务：索引重试先删除该文档旧向量再插入，数据库未确认就绪的索引不会参与检索。崩溃前已完成的 OCR/Embedding 调用仍可能产生费用；消息幂等不代表外部模型调用恰好一次。
- 向量查询使用 Strong 一致性，避免独立 Worker 刚写完索引、前端显示已就绪后仍因跨客户端可见性延迟查不到结果。
- 解析继续在原有非 root、无网络、受限目录的 Docker 沙箱执行。可信 Worker 使用 RabbitMQ、MinIO、模型凭据；这些凭据不注入解析容器。Worker 仅访问 Runner 专用 Unix socket，无需 Docker socket。
- Web 仅在存在处理中任务时每 3 秒批量请求 `/api/documents/status`，只传当前处理中 ID（每批最多 100 个），稳定列表不定时请求；手动刷新获取其他设备上传、删除或改名。状态接口只返回当前用户的阶段、次数、分块数及错误，省去完整文件元数据。网络失败保留最近列表与筛选控件，重试间隔逐步延长到 30 秒，手动刷新可立即重试。小程序同样只轮询活跃文件，且只在页面可见时运行，切走即停止。
- `DOCUMENT_QUEUE_ENABLED=false` 保留同步兼容模式；建议保持 true。

配置项见 `deploy/.env.example`：`RABBITMQ_URL`、`DOCUMENT_QUEUE_NAME`、`DOCUMENT_PARSE_CONCURRENCY`、`DOCUMENT_INDEX_CONCURRENCY`、`DOCUMENT_JOB_MAX_ATTEMPTS`、`DOCUMENT_JOB_LEASE_SECONDS`、`DOCUMENT_JOB_POLL_SECONDS`、`DOCUMENT_JOB_REPUBLISH_SECONDS`、`DOCUMENT_JOB_RETRY_SECONDS`。

## 文件删除与存储一致性

`DELETE /api/documents/{id}` 在同一个 PostgreSQL 事务内创建 `document_deletions` 清理待办，
并删除 `documents` 及其解析、索引、解析队列记录。提交失败则全部回滚，提交之前不会调用 MinIO 或 Milvus 删除。
提交成功返回 HTTP 202；文件立即从列表、检索、原文预览和下载范围中移除，物理文件和向量由后台清理。
同一账号重复删除原编号返回已有状态，其他账号仍返回 404；待办完成后重复删除返回 200。

清理任务由后端生命周期管理，通过 PostgreSQL 待办轮询执行，独立于 RabbitMQ 的解析/索引队列。
每次最多领取 2 条，行锁与 60 秒执行租约防止多个后端重复领取；每条执行最多 40 秒。
依次清理原集合内的文档向量、原桶内的对象和本机 BM25 缓存，并持久保存完成阶段。
已有向量/对象不存在时可重复清理；失败按 5 秒起、最长 300 秒间隔退避重试，保留异常类型供排查。
进程退出后的待办在租约到期后由新进程继续领取，旧执行不能覆盖新执行的进度。
新上传文件使用新的文档编号和对象键，旧清理任务不会删除同名新文件。
其他后端进程的 BM25 缓存通过版本检查更新；即使远端数据或旧缓存尚未清理，PostgreSQL 的访问校验也会排除已删除文档。

新表由后端启动时自动创建，升级后重启后端即可。可用以下只读查询检查积压：

```sql
SELECT document_id, status, attempts, error_code, next_attempt_at
FROM document_deletions WHERE status <> 'completed'
ORDER BY created_at;
```

## 运行状态检查

代码测试与一次性冒烟脚本已清理。运行时通过文档的 processing_stage、
DocumentJob 的状态和租约，以及上述删除 outbox 查询检查积压；具体错误查看当前 Worker 日志。
RabbitMQ、Worker、沙箱和持久化重试流程继续保留。

## 从单队列升级

`DOCUMENT_QUEUE_NAME` 现在作为名称前缀，默认业务队列为 `career.documents.v1.parse` 和 `career.documents.v1.index`，分别有 `.dead` 死信队列，仍只需一个 RabbitMQ 容器。旧的 `DOCUMENT_WORKER_CONCURRENCY` 不再使用，请改为两个并发配置。手动启动必须指定 `--kind`。

一键启动检测到旧的受管 `document_worker` 时，会重启受管后端并停止旧 Worker，然后启动两个新 Worker。若旧 Worker 是手工启动，请先手动停止，避免它继续消费旧队列。已发布但未执行的任务由 PostgreSQL outbox 在默认 30 秒后重新投递到对应新队列；执行中断的任务在默认 60 秒租约到期后恢复。旧队列保留，不自动清空；确认数据库没有遗留任务后再由运维删除。不要同时运行旧版本后端/Worker 与新版本服务。
