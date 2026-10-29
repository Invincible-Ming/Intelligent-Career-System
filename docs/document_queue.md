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

后端及两个 Worker 需重启以加载新代码。配置唯一来源仍为 `backend/.env`；脚本生成随机 RabbitMQ 密码，将容器凭据保存在仅当前用户可读的 `deploy/.local/rabbitmq.env`。不要提交这两个文件。5672 和管理端口 15672 仅绑定 127.0.0.1；管理页面为 <http://127.0.0.1:15672>。数据卷保留时，修改环境变量不会自动修改 RabbitMQ 中已有账号的密码，需同步轮换两端。

先启动后端完成增量建表，再启动 Worker。一键启动已安排此顺序；Worker 不重复执行 DDL，也不会创建不使用的 LangGraph 连接池。

## 可靠性与资源边界

- `documents.status` 保持 `processing / ready / failed`，新增 `processing_stage` 与 `processing_attempts`。已解析但索引未完成的文件可预览，混合检索检查索引状态并提示等待。
- `document_jobs` 兼作事务发件箱和执行记录，主键为 `(document_id, kind)`，任务类型为 `parse / index`。后端与 Worker 均可投递，数据库行锁避免冲突。RabbitMQ 故障时上传仍保存待办，恢复后重新投递。
- 消息持久化、队列持久化、手动 ACK、发布确认；发布与数据库提交之间崩溃可能重复投递，Worker 用代次、状态、行锁与租约排除重复执行。错误结构的消息进入 `.dead` 队列。消息只含文档 ID、类型和代次，不含正文、密钥或客户端提供的用户归属。
- 默认解析并发 **2**、索引并发 **2**，合计 **4**；每类独立 channel、prefetch 和消费者。解析积压不会占用索引消费名额，但二者仍共享机器 CPU、内存和数据库资源。多个 Worker 总并发为各进程之和，仍受 Runner 限制；M2 8 GB 可从此配置起步，根据 Docker 内存和 OCR、向量服务负载调整。
- 租约默认 60 秒，每 20 秒续约；续约失败会取消当前消费，投递器回收过期执行。统一使用 PostgreSQL 时间，避免宿主机与 Docker 时钟差。结果与完成标记同事务提交，旧执行无法覆盖新的结果。
- 临时故障最多执行 3 次，指数退避从 5 秒开始；文档无有效文本、权限问题、OCR 配置/额度错误、积分不足会终止，可修正后手动重试。手动重试增加代次，使旧消息失效。解析和索引仍分别受原有耗时、模型调用次数及积分预算限制。
- Worker 强制退出后，在租约过期与投递轮询后恢复，不会在退出瞬间立即恢复；正常完成后同一消息只确认，不重复解析。
- Milvus 不能与 PostgreSQL 做原子事务：索引重试先删除该文档旧向量再插入，数据库未确认就绪的索引不会参与检索。崩溃前已完成的 OCR/Embedding 调用仍可能产生费用；消息幂等不代表外部模型调用恰好一次。
- 向量查询使用 Strong 一致性，避免独立 Worker 刚写完索引、前端显示已就绪后仍因跨客户端可见性延迟查不到结果。
- 解析继续在原有非 root、无网络、受限目录的 Docker 沙箱执行。可信 Worker 使用 RabbitMQ、MinIO、模型凭据；这些凭据不注入解析容器。Worker 仅访问 Runner 专用 Unix socket，无需 Docker socket。
- Web 仅在存在处理中任务时每 3 秒请求状态，稳定列表不定时请求；手动刷新获取外部变更。小程序仅在页面可见且有处理中任务时轮询，切走即停止。
- `DOCUMENT_QUEUE_ENABLED=false` 保留同步兼容模式；建议保持 true。

配置项见 `deploy/.env.example`：`RABBITMQ_URL`、`DOCUMENT_QUEUE_NAME`、`DOCUMENT_PARSE_CONCURRENCY`、`DOCUMENT_INDEX_CONCURRENCY`、`DOCUMENT_JOB_MAX_ATTEMPTS`、`DOCUMENT_JOB_LEASE_SECONDS`、`DOCUMENT_JOB_POLL_SECONDS`、`DOCUMENT_JOB_REPUBLISH_SECONDS`、`DOCUMENT_JOB_RETRY_SECONDS`。

## 测试

`tests/test_document_jobs.py` 使用私有临时 PostgreSQL 数据库和随机独立 RabbitMQ 队列，覆盖上传到检索/下载/删除、去重、配额、持久化、断投递保留、租约恢复、旧执行拦截、自动/手动重试、OCR 阶段及积分不足、跨账号访问和无效消息隔离。模型、MinIO、向量调用使用合成数据；CI 启动专用 RabbitMQ 执行这些用例。

```bash
cd backend
# 另需临时 PostgreSQL :15432、Redis :16379，配置见 tests/conftest.py。
CAREER_TEST_RABBITMQ_URL='amqp://测试账号:测试密码@127.0.0.1:15673/' python -m pytest tests/test_document_jobs.py -q
```

运行中的实际服务可执行无模型调用的冒烟测试（ima/credits 模式）：

```bash
cd backend
python scripts/smoke_document_queue.py
```

它创建临时账号和合成 PDF，走真实 HTTP、RabbitMQ、Docker 解析、PostgreSQL、MinIO，验证阶段、正文、下载、私有关键词检索、越权拒绝与重复上传，最后清理测试数据。不评估模型生成质量或 Embedding 相关性。

## 从单队列升级

`DOCUMENT_QUEUE_NAME` 现在作为名称前缀，默认业务队列为 `career.documents.v1.parse` 和 `career.documents.v1.index`，分别有 `.dead` 死信队列，仍只需一个 RabbitMQ 容器。旧的 `DOCUMENT_WORKER_CONCURRENCY` 不再使用，请改为两个并发配置。手动启动必须指定 `--kind`。

一键启动检测到旧的受管 `document_worker` 时，会重启受管后端并停止旧 Worker，然后启动两个新 Worker。若旧 Worker 是手工启动，请先手动停止，避免它继续消费旧队列。已发布但未执行的任务由 PostgreSQL outbox 在默认 30 秒后重新投递到对应新队列；执行中断的任务在默认 60 秒租约到期后恢复。旧队列保留，不自动清空；确认数据库没有遗留任务后再由运维删除。不要同时运行旧版本后端/Worker 与新版本服务。
