# 执行记录、任务记忆与 Worker 恢复

Web 入口：我的账户 → 执行记录；后台任务执行中也可以点“执行详情”。

## 数据来源与身份

执行中心本身是只读视图；后台任务入口已使用独立 Worker。`mobile_jobs` 负责排队、执行资格和投递结果，`agent_runs` 负责业务结果。

| 执行编号 | 权威记录 | 内容 |
|---|---|---|
| `run:<UUID>` | `agent_runs` | 岗位匹配、面试题库、学习计划，以及已保存结果 |
| `practice:<UUID>` | `mock_interview_sessions` | 模拟面试题数、状态、来源题库与面试入口 |
| `job:<UUID>` | `mobile_jobs` | 尚未建立业务执行记录的投递；建立后作为对应 run 的稳定别名 |
| `preparation:<UUID>` | `career_preparations` | 固定阶段的组合任务、子任务链接和用户最终验收 |
| `chat:<UUID>` | `conversations` | 对话目标与整段对话调用详情，由聊天页直接进入，不混入任务列表 |
| `skill:<UUID>` | `messages.metadata.skill_acceptance` | 带验收合同的技能交付、验收收据和返回对话入口 |

同一 run 的初次投递、人工确认后恢复等 mobile job 合并到一条执行记录中。一个 run 的工具审计按 `tool_sessions.owner_id + scope_type=match + scope_id` 关联，展示 `tool_attempts` 的状态、耗时和结果条数。题库、学习计划关联来源匹配，模拟面试关联来源题库。不会按时间相近猜测关联关系。

## API

- `GET /api/executions?offset=0&limit=20&kind=match`：类型可省略，支持 match/interview/learning_plan/practice/skill/preparation。数据库先分页，最大 50 条，返回 has_more。
- `GET /api/executions/{execution_id}`：详情、结果、后续入口、投递记录（最多 50 次）、工具审计（最多 100 次），超限有标记。
- 浏览器通过现有 `/web-api/executions` 同域 Cookie 桥接访问。全部查询以服务端登录用户为 owner；管理员也只看自己的执行。
- 不返回原始输入、租约 token、工具参数、args_hash 或工具完整输出。

## 状态与恢复边界

业务执行已完成/失败时，以业务结果为准；尚在运行/审核的业务执行结合最新投递记录显示状态。新任务排队时不占用执行租约；Worker 接管后才领取租约。旧版任务缺少有效租约时显示 interrupted。读取详情不会修改任务，不会重新执行模型。暂停审核入口返回对应报告，由用户确认后继续。

详情页只在 queued/running 时每 5 秒查询一次；结束或离开页面后停止。查状态不调用模型，不扣模型积分。模拟面试在等待用户作答时不轮询。

## 独立 Worker 与检查点

Web 与小程序的 `/api/mobile/jobs` 提交入口只校验并持久化参数，不再创建 API 进程内的执行 Task，不保存登录 Token。Worker 独立运行，重查账户是否启用，以持久化 owner_id 执行并沿用积分与模型调用限制。

本阶段使用 PostgreSQL 持久化领取队列，Worker 默认每 2 秒扫描，用 SKIP LOCKED 与短事务防止重复领取。RabbitMQ 继续负责原有文档解析、索引，不需要新增容器。

- `task_checkpoints`：按 run_id 保存原始输入快照、最新阶段状态、结构化任务记忆及版本。
- `task_steps`：按 run_id、节点、输入哈希保存已完成节点的输出；每次写入同时校验 owner、job 和有效租约。
- Worker 每次重建临时 LangGraph 控制流，完成的节点直接返回持久化输出；图的控制流重放不代表再次调用模型。单次执行的内存图不会覆盖其他 Worker 的检查点。
- 已保存节点之间退出：租约到期后自动排队，复用已完成结果继续。
- 模型或工具调用过程中退出、结果尚未保存：暂停为失败待确认，不自动再次付费调用。执行详情可显示已保存的阶段报告，点“确认费用风险并继续”后才重试。
- `POST /api/mobile/jobs/{id}/retry` 只允许所属用户重试可恢复任务。不确定调用须提交 `{ "accept_repeat_cost": true }`；调用前的积分不足或日预算拒绝可安全重试。已完成节点保留，仅经确认的待确认节点重新开放。显式重试计入生成频率限制；自动恢复沿用已保存的模型调用预算。`attempt_count` 记录领取总次数，`recovery_failures` 独立限制失败恢复，安全资源拒绝不消耗也不重置风险预算。
- 默认租约 45 秒，心跳 3 秒；全局并发仍由 MOBILE_JOB_MAX_WORKERS 控制，每个用户沿用 MAX_CONCURRENT_OPERATIONS。TASK_WORKER_CONCURRENCY 默认 4，TASK_RECOVERY_MAX_ATTEMPTS 默认 3，包含首次领取。
- 用户主动停止与 Worker 退出分开处理：主动停止不会自动复活；进程退出由到期扫描决定是否安全恢复。
- 旧同步/SSE 直连接口保留兼容旧任务；新 Worker 管理的报告必须通过后台任务入口恢复，避免两套引擎同时写入。

一键启动脚本已包含 task_worker 的启动、状态查询与停止。手工启动时，先启动后端完成表结构初始化，再在 backend 目录运行：

```bash
python scripts/task_worker.py
```

## 长期任务记忆与对话摘要

任务记忆保存 goal、constraints、decisions、completed_steps、open_questions、next_step、artifacts。由服务端根据任务参数和真实执行结果维护，不额外调用总结模型，不允许模型输出改写授权、租约或工具权限。每个 Worker 模型节点会将有长度限制的任务记忆作为用户数据加入结构化模型输入；完整原文与节点输出仍保存在检查点。

聊天摘要继续用于控制聊天历史长度，本次不改变其策略。任务记忆跨刷新、重启及人工审核恢复，但属于当前任务，并非跨所有任务的用户画像。删除匹配记录会级联删除检查点、节点输出，并清除相关投递中保存的参数和结果，保留请求编号墓碑防止同一编号被重新执行。

## 尚未覆盖

匹配、题库与学习计划已增加独立的任务文件导出，详见 [任务工作区](task-workspace.md)。执行详情展示导出状态与文件下载；导出失败独立重试，不重跑付费模型节点。

两项带验收合同的求职技能已接入只读执行视图：`skill:<助手消息ID>`。收据来自已有消息元数据，包含验收状态、版本、代表性原文依据和修正次数；仅所属对话用户可见，支持返回原对话。`needs_input`、`needs_revision`、`unverified` 分别显示待补充、待完善、未完成验收。具体合同、调用预算与局限见 [skills.md](skills.md#交付验收首批两项)。普通聊天和其他五项技能仍未统一进入执行列表。

这还不是所有模型调用共用的全局 trace，也没有将每笔积分、模型 Token 用量与 execution_id 贯通，因此页面不展示推算的单任务积分或总耗时。聊天、文档处理和评测暂时保留各自原有执行链路；模拟面试的 ASR、TTS 和逐题点评不迁入该 Worker。外部模型无法保证精确执行一次，结果不明时必须保留这一不确定性。

验证：后端隔离 PostgreSQL schema 测试覆盖权限、别名去重、租约失效、分页和关联；前端测试覆盖只读轮询、终态停轮询、分页、过滤和离开页面时的过期响应。


## 新增运行快照、任务目标与调用用量

详见 [Harness 实施与验证](harness-runtime.md)。新任务保存运行版本；旧任务版本变化需要显式确认采用当前版本，已完成步骤保留。任务目标是独立结构化数据，不依赖滚动摘要。执行详情关联模型、工具、语音阶段和已结算积分收据，历史未关联账单不会显示为零费用。
