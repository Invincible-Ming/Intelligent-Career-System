# 智能求职系统后端代码导读

这份导读覆盖 `backend/` 下的入口、业务源码、配置、评测数据、维护脚本和测试。文件索引可直接跳到源码。生成的评测报告、本地运行数据和缓存按目录说明，配置只说明用途。文中的本机配置以 2026 年 11 月 26 日的工作区为准。

- [核心执行链路](#核心执行链路)
- [后端文件索引](#后端文件索引)
- [部署侧运行入口](#部署侧运行入口)

## 核心执行链路

| 想了解什么 | 从哪里开始读 | 接下来关注什么 |
| --- | --- | --- |
| 请求如何进入系统 | [app/main.py](../backend/app/main.py) | `lifespan` 初始化依赖，`include_router` 注册接口，中间件处理日志、请求大小和限流 |
| 聊天怎么决定搜不搜 | [app/api/chat_api.py](../backend/app/api/chat_api.py) | `chat_completions` → 意图和 Skill → 预检索 → 直接生成或工具调用 |
| 岗位匹配如何恢复 | [app/agents/workflow.py](../backend/app/agents/workflow.py) | `get_match_workflow_builder` → `TaskRuntime.wrap` → `TaskStore` 的节点收据 |
| 文档如何变成可检索证据 | [app/services/document_service.py](../backend/app/services/document_service.py) | 解析队列 → 结构化分块 → 索引队列 → `HybridSearchService.search` |
| 语音面试怎么运行 | [app/api/mock_interview_api.py](../backend/app/api/mock_interview_api.py) | TTS 播放 → WebSocket 临时字幕 → 整段转写 → 流式反馈 |
| 评测怎么算分、续跑 | [app/evaluation/runner.py](../backend/app/evaluation/runner.py) | `RAGExecutor` → 实际送给模型的上下文 → RAGAS → 报告与检查点 |

### 服务启动与数据位置

FastAPI 在 `lifespan` 中初始化 PostgreSQL、Redis、MinIO、Milvus、BM25 和 MCP，并按配置预热重排。Web 和小程序共用后端业务接口。文档 Worker、求职任务 Worker、沙箱 Runner 和本地模型进程有各自的启动入口。 [服务入口](../backend/app/main.py) · [一键启动编排](../deploy/local_stack.py)

`FastAPI(description=...)` 提供 OpenAPI 接口文档说明。应用的模型指令定义在 `prompts.py`，由对应业务入口组装进模型请求。`PROMPT_VERSIONS` 给解析缓存、意图识别记录和评测报告标记所用版本。 [提示词定义](../backend/app/core/prompts.py) · [解析缓存键](../backend/app/services/analysis_cache.py)

| 组件 | 在项目里的职责 |
| --- | --- |
| PostgreSQL | 保存账号、会话、积分、文档元数据、解析结果、执行状态、节点检查点与审计收据 |
| MinIO | 保存上传原件并提供分块下载 |
| Milvus | 保存向量与文档索引字段，执行 Dense 召回 |
| BM25 | 在应用进程内为文档分块维护关键词倒排索引 |
| Redis | 共享解析结果和 Embedding 缓存，以及评测状态等运行数据 |
| RabbitMQ | 投递文档解析和索引任务，任务状态与交接仍由 PostgreSQL 持久化 |
| 本地模型进程 | 提供 Embedding、重排、OCR、ASR 和 TTS。不同模型通过 HTTP 或 Unix Socket 接入 |

### 对话从意图识别到流式回答

1. `chat_completions` 校验当前账号、会话归属和请求预算，获取生成租约，避免同一会话的并发写入。`analyze_intent` 先处理安全规则、关键词和上下文续问，必要时调用 Jev 或模型分类。 [聊天 API](../backend/app/api/chat_api.py) · [意图识别](../backend/app/services/chat_intent.py) · [生成租约](../backend/app/services/chat_lease.py)
2. API 准备滚动摘要、近期消息、独立保存的任务目标和当前 Skill。`chat_prefetch.py` 先检索有权访问的知识资料，根据相关性筛选并在上下文预算内构造引用。知识检索策略管理补查次数与超时后的行为。 [会话持久化](../backend/app/services/conversation_service.py) · [预检索](../backend/app/services/chat_prefetch.py) · [补查策略](../backend/app/services/knowledge_search_policy.py)
3. 聊天有三种主要执行路径。具备足够证据或无需工具时直接调用模型。有明确联网调研意图时，`ResearchCoordinator` 复用预检索资料，按固定计划搜索、选候选和读取正文。其他需要工具的请求可进入 `get_chat_mcp_agent` 创建的模型与工具循环。工具能力、预算和记录由 `ToolGateway` 约束。 [聊天分流](../backend/app/services/chat_delivery.py) · [图与工具入口](../backend/app/agents/workflow.py) · [工具网关](../backend/app/services/tool_gateway.py)
4. `stream_chat_with_persistence` 用 SSE 交付回答增量、进度和引用，处理断开、取消与落库。`chat_evidence.py` 把来源分配给可核对的引用编号，`chat_usage.py` 汇总单次回复用量。 [流式交付](../backend/app/services/chat_delivery.py) · [引用与工具记录](../backend/app/services/chat_evidence.py)

**联网分支。** 本机聊天默认使用百炼，原生搜索请求关闭思考并指定 `tool_choice="required"`。另一条路径通过 MCP 调用搜索服务，岗位调研以受限工具执行。官方文档入口由 `research.py` 的 `_official_sources` 按主题提供。成功读取后，`append_research_context` 才将原文摘录和链接整理给回答模型。当前官网入口覆盖特定主题，公开查询的构造也受词表限制。 [百炼搜索](../backend/app/services/bailian_web_search.py) · [调研计划](../backend/app/services/research.py) · [正文提取](../backend/app/services/web_fetch.py)

### 岗位匹配与长任务恢复

`get_match_workflow_builder` 定义岗位匹配图。入口并行执行 `resume_agent` 和 `jd_agent`，合并提取结果再生成报告。`scoring.py` 计算固定权重总分，`verification.py` 检查引用和事实定位，`verify_agent` 汇总核对结果，由条件边决定完成、有限修正或进入人工审核。题库、学习计划有各自的单节点工作流。 [LangGraph 图](../backend/app/agents/workflow.py) · [评分](../backend/app/agents/matching/scoring.py) · [事实核对](../backend/app/agents/matching/verification.py)

后台入口将求职请求写入 PostgreSQL。`task_worker.py` 领取任务并维护执行租约。`TaskRuntime.wrap` 在每个节点开始和结束时保存收据，恢复时用任务、租约和输入摘要匹配已完成节点。保存过的结果可复用，未确认的付费请求需要明确确认后才能重试。`execution_manifest.py` 记录模型、提示词和代码等运行指纹，恢复时检查版本漂移。同步和流式匹配有 LangGraph PostgreSQL 检查点路径，独立 Worker 的图运行使用内存 Checkpointer，并把业务状态和节点结果持久化到 PostgreSQL。 [任务提交](../backend/app/services/mobile_jobs.py) · [Worker](../backend/scripts/task_worker.py) · [恢复执行](../backend/app/services/task_runtime.py) · [任务存储](../backend/app/services/task_store.py)

一站式准备由 `PreparationStore` 按岗位匹配、所选题库、所选学习计划的顺序推进。父任务关联已有子任务，重启后按已有进度继续。`TaskBrief` 保存用户确认的目标、约束和完成标准，独立于聊天摘要。`task_acceptance.py` 负责程序能够判定的题数、去重和计划完整性，用户确认自由文本目标的最终完成情况。 [组合编排](../backend/app/services/preparations.py) · [任务目标](../backend/app/core/task_contracts.py) · [交付校验](../backend/app/services/task_acceptance.py)

### 文档解析与入库

上传或保存粘贴文本后，`document_service.py` 管理文档、原文件和状态。`document_jobs.py` 将 PostgreSQL 中待投递的任务发给 RabbitMQ，解析和索引各自由独立 Worker 消费。解析 Worker 调用 Unix Socket 上的沙箱 Runner，按页与块恢复文档结构，必要时触发 OCR。`document_chunking.py` 把父段与子片段分开存储，子片段保留章节、页码和父段引用。 [上传服务](../backend/app/services/document_service.py) · [任务投递](../backend/app/services/document_jobs.py) · [解析](../backend/app/services/document_pipeline.py) · [分块](../backend/app/services/document_chunking.py)

索引侧按顺序投影分块正文，生成或复用 Embedding，写入 Milvus 并更新关键词索引所需数据。文档达到索引就绪条件后，按已保存的管理员发布意图公开。删除阶段先更新可见范围，再通过持久清理任务处理派生存储。 [正文投影](../backend/app/services/document_projection.py) · [向量入库](../backend/app/services/milvus_service.py) · [发布](../backend/app/services/document_publication.py) · [删除清理](../backend/app/services/document_deletions.py)

### RAG 检索与引用

本机选用 Milvus 混合检索方案。Ollama 的 Qwen Embedding 生成问题向量，Milvus 和 BM25 分别召回候选，RRF 融合两路排名，再用本地 Qwen/BGE 重排。当前配置每路召回 20 条，融合后最多 12 条进入重排。BM25 先由词项倒排表定位片段，再与可见文档范围求交并按 BM25 打分。 [混合检索](../backend/app/services/hybrid_search.py) · [BM25](../backend/app/services/bm25_service.py) · [本地模型调用](../backend/app/services/local_models.py)

聊天引用还会过滤弱相关项并压制内容重叠。重排相对过滤使用最高有效分值的 15% 作为门槛之一。`retrieval_access.py` 在将内容交给模型前用数据库复核来源权限和索引状态。`chunk_context.py` 投影命中片段和有限父段，`retrieval_context.py` 以问题相关位置构造最多 600 字的连续原文窗口。 [重叠过滤](../backend/app/services/retrieval_selection.py) · [权限复核](../backend/app/services/retrieval_access.py) · [父段投影](../backend/app/services/chunk_context.py) · [引用窗口](../backend/app/services/retrieval_context.py)

### Skill 的加载和验收

`registry.py` 从项目内置目录读取 Skill Markdown 的元数据、指令和验收定义。`routing.py` 根据用户显式选择、明确任务或最近一轮上下文决定当前 Skill。`context.py` 和 `sources.py` 只提供当轮允许使用的材料。`acceptance.py` 结合 `contracts.py` 的格式与引用检查、有限语义核对和修正，产出验收状态。每个 Skill 的业务说明见下方文件索引。 [Skill 加载](../backend/app/skills/registry.py) · [验收](../backend/app/skills/acceptance.py)

### 语音面试与本地推理

模拟面试 API 按归属保护会话，管理选题、答题、反馈和总结。Qwen3-TTS 负责读题和朗读，流式接口可交付 PCM 音频片段。浏览器通过 WebSocket 送音频，`live_asr.py` 以约 300 ms 为目标调度滑窗识别，返回临时字幕。生成正式答案文本时，`local_asr.py` 对整段 WAV 转写。反馈接口可以流式展示内容，结果按租约和幂等校验提交。 [面试 API](../backend/app/api/mock_interview_api.py) · [TTS](../backend/app/services/tts.py) · [实时字幕](../backend/app/services/live_asr.py) · [最终转写](../backend/app/services/local_asr.py)

Qwen3-ASR 和 Qwen3-TTS 的常驻进程由 Unix Socket 客户端访问。Embedding 与重排通过本机 HTTP 访问各自运行时。`local_inference.py` 用有界跨进程 FIFO 和推理租约协调本地模型请求，`local_model_runtime.py` 负责交接时回收本项目闲置模型。OCR 也有独立的本地进程接入。 [推理排队](../backend/app/services/local_inference.py) · [运行时交接](../backend/app/services/local_model_runtime.py) · [OCR 入口](../backend/app/services/local_ocr.py)

### 评测与执行观测

评测 API 供管理员查看题集、创建实验、暂停与续跑。`scope.py` 约束语料范围和快照，`executor.py` 执行 BM25、Dense、Hybrid 等检索配置，按实验选择重排和反思。`runner.py` 控制并发、单题时限和汇总。RAGAS 适配层使用实际提供给回答模型的上下文进行评分，检查点记录已完成题与指标，续跑前验证语料和版本指纹。 [评测入口](../backend/app/evaluation/api.py) · [执行器](../backend/app/evaluation/executor.py) · [RAGAS 适配](../backend/app/evaluation/ragas_adapter.py) · [检查点](../backend/app/evaluation/web_checkpoint.py)

`limits.py` 管请求、模型调用和资源预算。`credits.py` 管积分预留和结算。`execution_tracing.py` 保存阶段、检索、工具和模型跨度，`executions.py` 聚合成执行记录。业务报告可以通过固定工作区协议导出，Runner 在单独的离线容器中渲染并验证产物。 [预算](../backend/app/core/limits.py) · [调用追踪](../backend/app/services/execution_tracing.py) · [工作区导出](../backend/app/services/workspace_runtime.py)

## 后端文件索引

后端源文件以 `backend/` 为起点。环境与运行数据的用途如下。

| 路径 | 用途 |
| --- | --- |
| `backend/.env` | 本机连接、模型、权限、预算和功能配置。由 `app/core/config.py` 加载 |
| `backend/.local/` | 本机初始化与迁移记录、历史对照产物等运行数据 |
| `backend/evaluation_reports/` | 评测与基准生成的结果、图表、进度文件和报告 |
| `backend/.pytest_cache/`、`backend/.ruff_cache/`、`__pycache__/`、`.DS_Store` | 测试、静态检查、Python 字节码及 macOS 文件管理缓存 |

### 后端根目录和应用入口

| 文件 | 职责和关键入口 |
| --- | --- |
| [DOCUMENT_PIPELINE.md](../backend/DOCUMENT_PIPELINE.md) | 介绍解析、OCR、分块、索引与引用元数据的设计。 |
| [PROMPTS.md](../backend/PROMPTS.md) | 说明提示词分组、结构化输入输出和场景约束，实际模板位于 app/core/prompts.py。 |
| [langgraph.json](../backend/langgraph.json) | LangGraph Studio 入口，注册 career_workflow 并指向 make_match_workflow。 |
| [pyproject.toml](../backend/pyproject.toml) | 后端工具配置，包括 Ruff 静态检查规则。 |
| [requirements.txt](../backend/requirements.txt) | 后端主要 Python 依赖。 |
| [requirements-evaluation.txt](../backend/requirements-evaluation.txt) | 评测所需的额外依赖，例如 RAGAS。 |
| [requirements-test.txt](../backend/requirements-test.txt) | 后端测试所需的额外依赖。 |
| [app/__init__.py](../backend/app/__init__.py) | 标记 app 为 Python 包。 |
| [app/main.py](../backend/app/main.py) | 定义 FastAPI app、lifespan、路由注册、中间件、健康检查和关闭清理。 |
| [app/requirements.txt](../backend/app/requirements.txt) | 让 LangGraph Studio 复用后端的主依赖清单。 |
| [app/templates/credits_rules.html](../backend/app/templates/credits_rules.html) | 渲染公开积分规则与产品说明页面。 |

### API 接口

| 文件 | 职责和关键入口 |
| --- | --- |
| [app/api/__init__.py](../backend/app/api/__init__.py) | 标记 HTTP 接口包。 |
| [app/api/api.py](../backend/app/api/api.py) | 文档上传、粘贴预览、公共发布和知识检索接口，也承载匹配、人工续跑、题库、计划与历史接口。 |
| [app/api/auth_api.py](../backend/app/api/auth_api.py) | 注册、登录、退出、当前账号查询、Web 登录桥、音色偏好和用量查询。 |
| [app/api/chat_api.py](../backend/app/api/chat_api.py) | 处理聊天请求、Skill、意图、历史摘要、任务目标和聊天语音接口。主入口为 chat_completions。 |
| [app/api/credits_api.py](../backend/app/api/credits_api.py) | 查询积分钱包、流水和签到，向管理员开放赠送积分及审计接口。 |
| [app/api/executions_api.py](../backend/app/api/executions_api.py) | 列出本人执行和详情，处理关联的工作区导出与下载。 |
| [app/api/mobile_api.py](../backend/app/api/mobile_api.py) | 提交、查询、取消和重试持久任务，使用短请求交付耗时业务。 |
| [app/api/mock_interview_api.py](../backend/app/api/mock_interview_api.py) | 管理模拟面试、音色试听、语音票据、WebSocket 字幕、转写、答题反馈与总结。 |
| [app/api/preparation_api.py](../backend/app/api/preparation_api.py) | 创建、查询、取消和继续一站式求职准备任务。 |
| [app/api/public_pages.py](../backend/app/api/public_pages.py) | 提供公开品牌资源与积分规则页面。 |
| [app/api/subscriptions.py](../backend/app/api/subscriptions.py) | 定义本人订阅状态和管理员授权路由。当前主应用的路由注册表中没有挂载这个模块。 |

### 工作流与匹配规则

| 文件 | 职责和关键入口 |
| --- | --- |
| [app/agents/__init__.py](../backend/app/agents/__init__.py) | 标记 Agent 工作流包。 |
| [app/agents/workflow.py](../backend/app/agents/workflow.py) | 构建 LangGraph 匹配图、人工审核分支、题库和学习计划工作流，同时装配聊天工具和 Agent。 |
| [app/agents/matching/__init__.py](../backend/app/agents/matching/__init__.py) | 标记岗位匹配规则包。 |
| [app/agents/matching/scoring.py](../backend/app/agents/matching/scoring.py) | 按固定权重计算总分，并映射到匹配档位。 |
| [app/agents/matching/verification.py](../backend/app/agents/matching/verification.py) | 定位原文引文、核对报告事实及判定结果，供 verify_agent 使用。 |

### 基础设施和数据契约

| 文件 | 职责和关键入口 |
| --- | --- |
| [app/core/__init__.py](../backend/app/core/__init__.py) | 标记后端核心配置包。 |
| [app/core/access_log.py](../backend/app/core/access_log.py) | 生成访问日志、请求链路 ID 和可信客户端地址。 |
| [app/core/config.py](../backend/app/core/config.py) | 集中定义 Settings，加载并校验模型、存储、网络、功能开关和预算配置。 |
| [app/core/database.py](../backend/app/core/database.py) | 建立 PostgreSQL 异步会话和检查点连接池，负责启动检查、启动时迁移与清理。 |
| [app/core/evidence.py](../backend/app/core/evidence.py) | 把原文及报告陈述整理成带稳定编号、偏移和类型的验证证据。 |
| [app/core/execution_context.py](../backend/app/core/execution_context.py) | 定义服务端维护的执行身份与上下文，供模型和工具追踪关联。 |
| [app/core/limits.py](../backend/app/core/limits.py) | 约束请求体、并发、模型调用次数、Token 和执行时间，管理操作租约与限流。 |
| [app/core/logging_setup.py](../backend/app/core/logging_setup.py) | 配置结构化日志、请求 ID、跨环节关联和敏感字段脱敏。 |
| [app/core/matching_policy.py](../backend/app/core/matching_policy.py) | 在模型核对前后应用岗位匹配的确定性业务规则，判断报告后续可走的流程。 |
| [app/core/models.py](../backend/app/core/models.py) | 定义 SQLAlchemy 数据模型，包括账号、文档、会话、任务、检查点、积分和执行跨度。 |
| [app/core/prompts.py](../backend/app/core/prompts.py) | 集中维护应用管理的模型提示词、版本表、时间基准和输入序列化辅助函数。 |
| [app/core/schemas.py](../backend/app/core/schemas.py) | 定义 Pydantic 请求、响应和模型结构化输出，例如 ResumeAnalysis、JobAnalysis 和 MatchReport。 |
| [app/core/task_contracts.py](../backend/app/core/task_contracts.py) | 定义用户确认的 TaskBrief，保存目标、约束与完成标准。 |

### 认证与浏览器会话

| 文件 | 职责和关键入口 |
| --- | --- |
| [app/security/__init__.py](../backend/app/security/__init__.py) | 标记安全认证包。 |
| [app/security/auth.py](../backend/app/security/auth.py) | 处理密码、登录会话、令牌校验及当前用户和管理员依赖。 |
| [app/security/web_bridge.py](../backend/app/security/web_bridge.py) | 处理浏览器 Cookie 会话、CSRF 校验与 Web 访问的认证衔接。 |

### 业务服务

以下文件均位于 `backend/app/services/`。

#### 聊天与联网服务

| 文件 | 职责和关键入口 |
| --- | --- |
| [chat_intent.py](../backend/app/services/chat_intent.py) | 规则、安全判定、续问继承、Jev 和模型分类，输出 IntentAnalysis。 |
| [chat_lease.py](../backend/app/services/chat_lease.py) | 用短数据库事务获取和续租会话生成权限，处理断开和旧写入者失效。 |
| [chat_prefetch.py](../backend/app/services/chat_prefetch.py) | 准备查询、置信筛选、重复片段合并、引用窗口和上下文预算。 |
| [knowledge_search_policy.py](../backend/app/services/knowledge_search_policy.py) | 记录当轮知识库预检索与工具调用状态，限制低相关补查并在本地推理超时后停止重复调用。 |
| [chat_delivery.py](../backend/app/services/chat_delivery.py) | 管理 SSE 生命周期、心跳、模型调用、调研等待、取消和有界落库。 |
| [chat_stream.py](../backend/app/services/chat_stream.py) | 把 Agent 的流分成公开回答增量、工具进度和心跳。 |
| [chat_evidence.py](../backend/app/services/chat_evidence.py) | 管理引用编号、出处、工具结果和回合审计快照。 |
| [chat_tool_budget.py](../backend/app/services/chat_tool_budget.py) | 提供每轮联网配额与同键共享的工具封装。 |
| [chat_usage.py](../backend/app/services/chat_usage.py) | 从时间记录与已结算流水生成回复的耗时和积分用量。 |
| [conversation_service.py](../backend/app/services/conversation_service.py) | 按用户归属管理会话、消息、滚动摘要和任务目标。 |
| [research.py](../backend/app/services/research.py) | 组织公开检索计划、关键词、官方候选、正文验证、步骤恢复和引用上下文。 |
| [bailian_web_search.py](../backend/app/services/bailian_web_search.py) | 封装百炼 Responses 网页搜索，关闭思考并强制执行一次 web_search，核查工具调用和来源。 |
| [web_fetch.py](../backend/app/services/web_fetch.py) | 在总超时内读取候选网页，校验每次重定向并提取主要正文。 |
| [outbound_http.py](../backend/app/services/outbound_http.py) | 统一校验公网 URL 和 DNS 结果，生成绑定已校验 IP 的连接参数。 |
| [tool_gateway.py](../backend/app/services/tool_gateway.py) | 集中处理工具能力、显式联网授权、并发、预算、尝试审计、错误分类和允许的兜底。 |
| [tool_store.py](../backend/app/services/tool_store.py) | 持久化工具会话、预算、调用收据与调研检查点，管理计划租约。 |
| [mcp_tools.py](../backend/app/services/mcp_tools.py) | 初始化和关闭 MCP 客户端，按调用场景装配可用工具，并提供按用户与运行隔离的搜索入口。 |
| [mcp_container_config.py](../backend/app/services/mcp_container_config.py) | 封装受信 Runner 使用的 MCP 容器连接与固定启动参数。 |

#### 文档接收和检索

| 文件 | 职责和关键入口 |
| --- | --- |
| [document_access.py](../backend/app/services/document_access.py) | 构造用户私有资料和已公开知识的可见范围查询。 |
| [document_batch.py](../backend/app/services/document_batch.py) | 统一校验批量上传的文件、类型与请求限额。 |
| [document_chunking.py](../backend/app/services/document_chunking.py) | 将解析块组织为结构化父子分块，去重保存父级内容并保留子片段位置。 |
| [document_deletions.py](../backend/app/services/document_deletions.py) | 持久化删除后的清理任务，处理 MinIO、向量等派生数据。 |
| [document_jobs.py](../backend/app/services/document_jobs.py) | 管理 PostgreSQL 待投递记录、RabbitMQ 发布确认、Worker 领取、租约和失败恢复。 |
| [document_paste.py](../backend/app/services/document_paste.py) | 推断粘贴资料类型，复用保存链路的解析与分块配置展示预览。 |
| [document_pipeline.py](../backend/app/services/document_pipeline.py) | 解析 PDF、DOCX 和文本等格式，恢复版面顺序、标题、表格及块信息，决定哪些页面需要 OCR。 |
| [document_projection.py](../backend/app/services/document_projection.py) | 在 PostgreSQL 里查询按原顺序排列的分块正文，缩小入库和索引准备时返回的数据。 |
| [document_publication.py](../backend/app/services/document_publication.py) | 在索引就绪后消费管理员保存的发布意图，更新共享资料状态。 |
| [document_service.py](../backend/app/services/document_service.py) | 管理文档上传、JD 文本、MinIO 原件、解析、状态切换、向量入库与重试。 |
| [sandbox_client.py](../backend/app/services/sandbox_client.py) | 通过本机 Runner Unix Socket 提交不可信文档解析请求，检查容量与可用性。 |
| [minio_service.py](../backend/app/services/minio_service.py) | 为上传原件提供保存、元信息读取、流式下载和删除。 |
| [milvus_service.py](../backend/app/services/milvus_service.py) | 管理向量集合、字段校验与搜索、插入、更新和按文档删除。 |
| [bm25_service.py](../backend/app/services/bm25_service.py) | 构建分词和倒排快照，按归属范围定位命中项，再用 BM25 打分和选择 Top-K。 |
| [hybrid_search.py](../backend/app/services/hybrid_search.py) | 并行组织 Dense 与 BM25 召回、RRF 融合、可选重排和结果筛选。 |
| [knowledge_service.py](../backend/app/services/knowledge_service.py) | 统一调度本地 Milvus/BM25/混合检索，并在预算内组织输出。 |
| [knowledge_index.py](../backend/app/services/knowledge_index.py) | 管理知识库索引签名、补建队列、搜索前索引准备和状态。 |
| [retrieval_access.py](../backend/app/services/retrieval_access.py) | 将召回结果交给模型前，复核文档归属、可见状态与索引签名。 |
| [retrieval_context.py](../backend/app/services/retrieval_context.py) | 按查询定位连续引用窗口，处理子段与已验证父段及原文偏移。 |
| [retrieval_selection.py](../backend/app/services/retrieval_selection.py) | 识别标题型候选、同文档重叠片段及相近内容，筛掉冗余并保持排序。 |
| [retrieval_trace.py](../backend/app/services/retrieval_trace.py) | 记录向量化、召回、融合、重排等阶段的耗时、计数和候选标识。 |
| [chunk_context.py](../backend/app/services/chunk_context.py) | 从 PostgreSQL 定向提取命中分块信息和有限父段窗口，补齐引用元数据。 |
| [token_windows.py](../backend/app/services/token_windows.py) | 按 CrossEncoder tokenizer 预算构造查询和正文的重排窗口。 |

#### 模型调用与缓存

| 文件 | 职责和关键入口 |
| --- | --- |
| [analysis_cache.py](../backend/app/services/analysis_cache.py) | 按用户、文本、模型、生成参数、提示词和输出结构缓存简历及 JD 的解析结果。 |
| [bailian.py](../backend/app/services/bailian.py) | 统一 SDK 调用、普通聊天、流式生成、结构化 JSON、Embedding 和 OCR 提供方适配。 |
| [cached_chat_model.py](../backend/app/services/cached_chat_model.py) | 将 LangChain 聊天模型接到供应商前缀缓存，并保留账单、输入校验和降级处理。 |
| [model_cache.py](../backend/app/services/model_cache.py) | 准备供应商侧前缀缓存消息和工具定义，识别缓存参数失败。 |
| [model_metrics.py](../backend/app/services/model_metrics.py) | 记录各次模型的模型名、完结状态、首字时间、总时长、Token 和搜索用量。 |
| [embed_cache.py](../backend/app/services/embed_cache.py) | 缓存 Embedding 向量，处理序列化、读写和临时故障。 |
| [rerank_cache.py](../backend/app/services/rerank_cache.py) | 缓存重排分数，按模型、查询与片段识别评分复用范围。 |
| [reranker_service.py](../backend/app/services/reranker_service.py) | 重排的统一编排入口，支持 Qwen 本地服务与 BGE CrossEncoder 路径。 |
| [local_models.py](../backend/app/services/local_models.py) | 调用本机 Ollama Embedding 和 Qwen 重排 HTTP 服务，处理身份、批处理和连接池。 |
| [local_reranking.py](../backend/app/services/local_reranking.py) | 管理 Qwen 分数请求的 HTTP 连接池，并合并同时到达的相同查询和片段评分。 |
| [local_inference.py](../backend/app/services/local_inference.py) | 跨进程分配本地推理名额，维护有界 FIFO、执行租约和超时回收。 |
| [local_model_runtime.py](../backend/app/services/local_model_runtime.py) | 在模型交接时检查并卸载闲置权重，恢复过期租约和残留运行状态。 |
| [redis_pool.py](../backend/app/services/redis_pool.py) | 创建、复用、预热及关闭 Redis 连接池。 |

#### 语音和本地 OCR

| 文件 | 职责和关键入口 |
| --- | --- |
| [asr_resident.py](../backend/app/services/asr_resident.py) | 通过 Unix Socket 请求常驻 ASR 推理和卸载，在读题和转写交接时做预热。 |
| [live_asr.py](../backend/app/services/live_asr.py) | 管理 WebSocket 字幕授权、缓冲和滑窗识别任务，回传带序号的临时字幕。 |
| [local_asr.py](../backend/app/services/local_asr.py) | 校验 WAV 的格式与大小，执行有界本地语音识别与最终整段转写。 |
| [local_ocr.py](../backend/app/services/local_ocr.py) | 接入本地 OCR 识别，按配置调用常驻进程或隔离子进程。 |
| [ocr_resident.py](../backend/app/services/ocr_resident.py) | 封装本机 OCR Unix Socket 协议，提供识别、预热与卸载。 |
| [mimo_tts.py](../backend/app/services/mimo_tts.py) | 提供小米 MiMo 云端 TTS 调用。 |
| [qwen_tts.py](../backend/app/services/qwen_tts.py) | 组织离线 Qwen3-TTS 语音合成，支持单段与批量输入。 |
| [tts.py](../backend/app/services/tts.py) | 选择语音提供方和音色，管理签名票据、语音文本、结果缓存以及流式交付。 |
| [tts_admission.py](../backend/app/services/tts_admission.py) | 基于数据库做语音请求限流和并发名额分配。 |
| [tts_resident.py](../backend/app/services/tts_resident.py) | 通过 Unix Socket 调用常驻 Qwen3-TTS Worker。 |

#### 任务状态、执行记录与产物

| 文件 | 职责和关键入口 |
| --- | --- |
| [mobile_jobs.py](../backend/app/services/mobile_jobs.py) | 从短 HTTP 请求提交、查询或取消持久任务，提供旧任务导入与应用关闭处理。 |
| [mobile_job_store.py](../backend/app/services/mobile_job_store.py) | 保存手机端任务记录、进度、租约与并发控制，为 TaskStore 提供基础能力。 |
| [task_store.py](../backend/app/services/task_store.py) | 负责求职队列、领取、续租、持久检查点、节点收据、重试和版本变更确认。 |
| [task_runtime.py](../backend/app/services/task_runtime.py) | 按任务类型重建工作流，复用已保存节点结果，保存恢复位置和阶段状态。 |
| [task_memory.py](../backend/app/services/task_memory.py) | 从持久任务记忆提取有界输入，附加给当前执行节点。 |
| [task_acceptance.py](../backend/app/services/task_acceptance.py) | 检查生成题数、去重、学习周期等确定性交付标准，并保存核对结果。 |
| [preparations.py](../backend/app/services/preparations.py) | 推进一站式准备父任务、关联各阶段子任务，处理取消、续跑与最终确认。 |
| [execution_manifest.py](../backend/app/services/execution_manifest.py) | 采集模型、代码、提示词和配置等运行指纹，判断续跑版本是否兼容。 |
| [execution_tracing.py](../backend/app/services/execution_tracing.py) | 通过元数据跨度记录阶段、工具、检索和模型耗时，并提供执行详情聚合。 |
| [executions.py](../backend/app/services/executions.py) | 从原有数据库记录构造当前用户的执行列表、状态和详情。 |
| [run_labels.py](../backend/app/services/run_labels.py) | 从当前账号可访问的材料生成企业名、岗位名等展示字段。 |
| [experiment_store.py](../backend/app/services/experiment_store.py) | 管理评测实验状态，协调 Redis 与本地归档并提供故障降级与清理。 |
| [credits.py](../backend/app/services/credits.py) | 管理积分钱包、签到、授予、预留、模型结算和调用关联记录。 |
| [task_workspace.py](../backend/app/services/task_workspace.py) | 管理按用户与报告版本绑定的工作区导出、文件状态和下载。 |
| [workspace_runtime.py](../backend/app/services/workspace_runtime.py) | 调用独立离线工作区执行容器，导出并核验业务报告产物。 |
| [workspace_protocol.py](../backend/app/services/workspace_protocol.py) | 定义导出载荷、固定文件集合、编码和完整性校验，可由 API 和容器共用。 |

### RAG 评测模块与数据

| 文件 | 职责和关键入口 |
| --- | --- |
| [app/evaluation/__init__.py](../backend/app/evaluation/__init__.py) | 标记评测模块包。 |
| [app/evaluation/_ragas_compat.py](../backend/app/evaluation/_ragas_compat.py) | 处理 RAGAS 与相关 LangChain 依赖的导入兼容。 |
| [app/evaluation/api.py](../backend/app/evaluation/api.py) | 提供管理员评测接口和后台实验调度，配置检索策略、暂停、续跑、删除和报告。 |
| [app/evaluation/checkpoint.py](../backend/app/evaluation/checkpoint.py) | CLI 评测的检查点与单题进度，按语料、配置指纹验证续跑的一致性。 |
| [app/evaluation/cli.py](../backend/app/evaluation/cli.py) | 命令行评测入口，构造快速或完整实验并启动评测。 |
| [app/evaluation/config.py](../backend/app/evaluation/config.py) | 定义检索、反思、实验与运行并发的配置模型。 |
| [app/evaluation/dataset.py](../backend/app/evaluation/dataset.py) | 定义题目、参考答案、原文证据和数据集结构。 |
| [app/evaluation/executor.py](../backend/app/evaluation/executor.py) | 按实验策略执行检索、可选反思和回答生成，组装实际送给模型的上下文。 |
| [app/evaluation/health_check.py](../backend/app/evaluation/health_check.py) | 检查评测依赖和数据集，并提供小流程验证。 |
| [app/evaluation/llm.py](../backend/app/evaluation/llm.py) | 封装独立评测 LLM 与暂时性错误处理。评测 Embedding 使用索引侧的模型。 |
| [app/evaluation/metrics.py](../backend/app/evaluation/metrics.py) | 定义 RAGAS 指标执行和评分请求预算。 |
| [app/evaluation/ragas_adapter.py](../backend/app/evaluation/ragas_adapter.py) | 适配 RAGAS 的 LLM 与 Embedding 接口，执行异步打分并校验评分结果。 |
| [app/evaluation/report.py](../backend/app/evaluation/report.py) | 根据评测结果生成 HTML 报告、图表和对比统计。 |
| [app/evaluation/reproducibility.py](../backend/app/evaluation/reproducibility.py) | 记录语料、检索、源码和模型产物指纹，辅助发现运行条件变化。 |
| [app/evaluation/run_evaluation.py](../backend/app/evaluation/run_evaluation.py) | 兼容评测启动入口，委托统一命令行流程。 |
| [app/evaluation/runner.py](../backend/app/evaluation/runner.py) | 运行不同配置与题目，处理信号量、单题超时、指标重试、进度及汇总。 |
| [app/evaluation/scope.py](../backend/app/evaluation/scope.py) | 固定实验可访问的文档范围、索引版本和语料快照。 |
| [app/evaluation/web_checkpoint.py](../backend/app/evaluation/web_checkpoint.py) | 管理管理员 Web 实验的独占运行锁、检查点与落盘产物。 |
| [app/evaluation/README.md](../backend/app/evaluation/README.md) | 后端评测使用说明。 |
| [app/evaluation/reference_contexts_todo.md](../backend/app/evaluation/reference_contexts_todo.md) | 记录题集参考上下文相关的待办和核对说明。 |
| [app/evaluation/example_config.json](../backend/app/evaluation/example_config.json) | 评测运行与对照组配置示例。 |
| [app/evaluation/hybrid_80_lc12_config.json](../backend/app/evaluation/hybrid_80_lc12_config.json) | 指向历史 LangChain 80 题样本的实验配置。 |
| [app/evaluation/public_holdout_60.json](../backend/app/evaluation/public_holdout_60.json) | 公共知识库 60 道留出题，含参考答案和原文证据。 |
| [app/evaluation/public_regression_20.json](../backend/app/evaluation/public_regression_20.json) | 用于检索开发调试与策略对照的 20 题公共资料集。 |
| [app/evaluation/public_regression_3.json](../backend/app/evaluation/public_regression_3.json) | 用于短流程试跑的 3 题公共资料集。 |
| [app/evaluation/test_dataset_30.json](../backend/app/evaluation/test_dataset_30.json) | 覆盖简历、岗位等场景的 30 条回归样本。 |
| [app/evaluation/test_dataset_hybrid_80_lc12.json](../backend/app/evaluation/test_dataset_hybrid_80_lc12.json) | 历史 LangChain 概述单文档评测题集，共 80 题。 |
| [app/evaluation/start_evaluation.sh](../backend/app/evaluation/start_evaluation.sh) | Unix 环境的评测运行脚本。 |
| [app/evaluation/start_evaluation.bat](../backend/app/evaluation/start_evaluation.bat) | Windows 环境的评测运行脚本。 |

### 应用 Skills

| 文件 | 职责和关键入口 |
| --- | --- |
| [app/skills/__init__.py](../backend/app/skills/__init__.py) | 标记 Skill 加载与管理包。 |
| [app/skills/acceptance.py](../backend/app/skills/acceptance.py) | 执行 Skill 交付的确定性检查、有限语义审计和必要修正。 |
| [app/skills/context.py](../backend/app/skills/context.py) | 加载该回合可用的岗位匹配、面试等业务材料，限制上下文大小。 |
| [app/skills/contracts.py](../backend/app/skills/contracts.py) | 定义验收数据类型、结构条件、引用锚点和材料完整性规则。 |
| [app/skills/quality.py](../backend/app/skills/quality.py) | 以人工标注对照验收判断，统计误判和拒判，支持合成开发样例。 |
| [app/skills/registry.py](../backend/app/skills/registry.py) | 发现内置 Skill，解析元数据、加载说明并校验验收合同。 |
| [app/skills/routing.py](../backend/app/skills/routing.py) | 对明确任务和续问匹配 Skill，接续当前意图筛选。 |
| [app/skills/sources.py](../backend/app/skills/sources.py) | 选择实际提供给本回合的有界材料，供引用和验收。 |
| [app/skills/benchmarks/development_v1.json](../backend/app/skills/benchmarks/development_v1.json) | 七项 Skill 的合成开发样例，覆盖有证据、无证据和缺材料场景。 |
| [app/skills/benchmarks/annotations.template.json](../backend/app/skills/benchmarks/annotations.template.json) | 人工复核模板，保存样例哈希、标签、复核人和备注字段。 |
| [app/skills/catalog/behavioral-interview-stories/SKILL.md](../backend/app/skills/catalog/behavioral-interview-stories/SKILL.md) | 用 STAR 组织真实经历，生成行为面试故事与待补信息。 |
| [app/skills/catalog/company-research/SKILL.md](../backend/app/skills/catalog/company-research/SKILL.md) | 整理企业与岗位的公开资料，标记来源和待核实事项。 |
| [app/skills/catalog/interview-retrospective/SKILL.md](../backend/app/skills/catalog/interview-retrospective/SKILL.md) | 结合本人模拟面试记录分析反复出现的问题并设计练习。 |
| [app/skills/catalog/project-interview/SKILL.md](../backend/app/skills/catalog/project-interview/SKILL.md) | 根据项目和岗位要求组织递进追问、取舍和评测问题。 |
| [app/skills/catalog/resume-evidence-check/SKILL.md](../backend/app/skills/catalog/resume-evidence-check/SKILL.md) | 核对简历中的职责、指标和成果是否有材料支撑。 |
| [app/skills/catalog/tailor-resume/SKILL.md](../backend/app/skills/catalog/tailor-resume/SKILL.md) | 结合本人经历与 JD 调整简历重点和表述，要求有证据支撑。 |
| [app/skills/catalog/technical-fact-check/SKILL.md](../backend/app/skills/catalog/technical-fact-check/SKILL.md) | 核查技术陈述并区分原文支持、推断和待验证项。 |

### 启动、维护和基准脚本

| 文件 | 职责和关键入口 |
| --- | --- |
| [scripts/README.md](../backend/scripts/README.md) | 说明维护脚本入口和本地检索模型运行方式，附历史实验。 |
| [scripts/batch_upload_knowledge.py](../backend/scripts/batch_upload_knowledge.py) | 管理员批量导入指定范围的 Markdown 知识资料。 |
| [scripts/benchmark_bm25_postings.py](../backend/scripts/benchmark_bm25_postings.py) | 以同一公共语料对比 BM25 旧扫描与倒排实现的耗时和排序一致性。 |
| [scripts/benchmark_context_projection.py](../backend/scripts/benchmark_context_projection.py) | 对照完整解析数据与命中投影的数据量和读取表现。 |
| [scripts/benchmark_document_projection.py](../backend/scripts/benchmark_document_projection.py) | 测量完整解析结果、完整分块与仅分块正文的传输和读取差异。 |
| [scripts/benchmark_embedding_batches.py](../backend/scripts/benchmark_embedding_batches.py) | 使用公共分块比较本地 Embedding 的批处理大小。 |
| [scripts/benchmark_local_rerankers.py](../backend/scripts/benchmark_local_rerankers.py) | 用相同候选和标签对照本地重排器的时延、内存和排序。 |
| [scripts/benchmark_milvus_layouts.py](../backend/scripts/benchmark_milvus_layouts.py) | 保存历史 Milvus 三容器与内嵌单容器布局的对照测量逻辑。 |
| [scripts/benchmark_qwen_microbatch.py](../backend/scripts/benchmark_qwen_microbatch.py) | 对比本地 Qwen 重排的不同微批配置。 |
| [scripts/build_public_eval_dataset.py](../backend/scripts/build_public_eval_dataset.py) | 从公共资料证据构造开发回归集。 |
| [scripts/calibrate_chat_relevance.py](../backend/scripts/calibrate_chat_relevance.py) | 用本地 Qwen 重排和正负例校准聊天弱相关过滤。 |
| [scripts/check_public_evaluation.py](../backend/scripts/check_public_evaluation.py) | 预检公共题集对应的原文、文档范围和索引。 |
| [scripts/check_skill_quality.py](../backend/scripts/check_skill_quality.py) | 校验 Skill 样例、准备人工标注或统计保存的验收判断。 |
| [scripts/document_worker.py](../backend/scripts/document_worker.py) | 独立运行 RabbitMQ 文档解析或索引消费者，由 kind 参数选择。 |
| [scripts/local_reranker.py](../backend/scripts/local_reranker.py) | 启动本机 Qwen GGUF 重排 HTTP 服务，复用 Ollama 下载权重。 |
| [scripts/manage_security.py](../backend/scripts/manage_security.py) | 提供管理员初始化和显式触发的历史数据清理命令。 |
| [scripts/model_cache_stats.py](../backend/scripts/model_cache_stats.py) | 从脱敏模型调用日志汇总缓存、Token 和响应耗时。 |
| [scripts/reindex_local_documents.py](../backend/scripts/reindex_local_documents.py) | 从 PostgreSQL 分块重建 Milvus 向量集合，核验后可选择切换。 |
| [scripts/rerank_pool_ablation.py](../backend/scripts/rerank_pool_ablation.py) | 对比不同本地重排候选池大小，记录检索时延和证据命中。 |
| [scripts/run_ragas_document.py](../backend/scripts/run_ragas_document.py) | 评测本人可访问的已索引文档，支持语料与配置绑定的续跑。 |
| [scripts/setup_rabbitmq.py](../backend/scripts/setup_rabbitmq.py) | 为本机启动准备 RabbitMQ 登录配置，支持安全复用。 |
| [scripts/setup_redis.py](../backend/scripts/setup_redis.py) | 为本机启动准备持久的 Redis 访问配置。 |
| [scripts/task_worker.py](../backend/scripts/task_worker.py) | 运行独立求职任务 Worker，领取任务、执行恢复并推进组合流程。 |

### 测试

以下文件均位于 `backend/tests/`。测试的覆盖行为以用例中的断言为准。

| 文件 | 核心验证内容 |
| --- | --- |
| [conftest.py](../backend/tests/conftest.py) | 创建共享测试夹具，准备隔离的 PostgreSQL schema、账号和替身服务。 |
| [fixtures/worker_faults.py](../backend/tests/fixtures/worker_faults.py) | 独立子进程故障夹具，生成可核对的模拟计费和检查点，用于强杀恢复测试。 |
| [test_ablation_policy.py](../backend/tests/test_ablation_policy.py) | 验证四组消融实验、配置对齐和各组检索及反思选项的约束。 |
| [test_access_log_transport.py](../backend/tests/test_access_log_transport.py) | 在真实 Uvicorn 请求下确认签名票据等字段经访问日志脱敏。 |
| [test_asr_resident.py](../backend/tests/test_asr_resident.py) | 验证常驻 ASR 的复用、预热、卸载、空闲回收与调度。 |
| [test_audit_hardening.py](../backend/tests/test_audit_hardening.py) | 覆盖积分限制、并发计费、任务继续条件与审计边界。 |
| [test_background_capacity.py](../backend/tests/test_background_capacity.py) | 验证任务和文档队列的全局与单用户容量、并发和候选公平性。 |
| [test_bm25_postings.py](../backend/tests/test_bm25_postings.py) | 验证倒排搜索与原打分实现的结果、分数及排序等价，覆盖索引更新和快照一致性。 |
| [test_chat_evaluation.py](../backend/tests/test_chat_evaluation.py) | 验证评测和聊天实际收到的引用一致，以及问题窗口、相对过滤和续跑行为。 |
| [test_chat_prefetch_routing.py](../backend/tests/test_chat_prefetch_routing.py) | 验证已具备证据时直接回答，缺材料的 Skill 在模型执行前返回提示。 |
| [test_chunk_projection.py](../backend/tests/test_chunk_projection.py) | 验证 PostgreSQL 定向投影能重建正确的片段及父段窗口。 |
| [test_container_pool.py](../backend/tests/test_container_pool.py) | 验证容器公用容量池的用户公平、并发上限和取消后的释放。 |
| [test_document_dispatch.py](../backend/tests/test_document_dispatch.py) | 验证待投递记录、RabbitMQ 发布确认、竞争与过期恢复。 |
| [test_document_paste.py](../backend/tests/test_document_paste.py) | 验证自动识别、粘贴预览及保存后的分块一致性。 |
| [test_document_projection.py](../backend/tests/test_document_projection.py) | 验证索引仅加载必要正文，保持分块与向量顺序。 |
| [test_evaluation_resume.py](../backend/tests/test_evaluation_resume.py) | 验证 RAGAS 评分的续跑、已完成指标复用和评分解析校验。 |
| [test_evaluation_snapshots.py](../backend/tests/test_evaluation_snapshots.py) | 验证评测前识别语料、索引、代码与运行配置变化。 |
| [test_execution_timing.py](../backend/tests/test_execution_timing.py) | 核对执行耗时汇总、任务等待时间和检索跨度的归属。 |
| [test_executions.py](../backend/tests/test_executions.py) | 覆盖执行历史分页、归属、状态排序、详情和历史兼容。 |
| [test_experiment_store.py](../backend/tests/test_experiment_store.py) | 覆盖 Redis 与磁盘归档的恢复、读写降级和完整性。 |
| [test_frontend_launcher.py](../backend/tests/test_frontend_launcher.py) | 覆盖启动器识别前端进程、切换模式和停止自管服务的行为。 |
| [test_glm_match_reasoning.py](../backend/tests/test_glm_match_reasoning.py) | 核对 GLM 推理强度传递、模型输出预算以及变更对缓存和快照的影响。 |
| [test_harness_runtime.py](../backend/tests/test_harness_runtime.py) | 验证版本采用、目标跨上下文压缩保留、续跑收据和所有者隔离。 |
| [test_jev_intent.py](../backend/tests/test_jev_intent.py) | 验证规则优先、Jev 适用条件、置信筛选和模型兜底。 |
| [test_job_status_projection.py](../backend/tests/test_job_status_projection.py) | 验证任务状态查询的轻量投影、报告读取时机与历史任务过期状态。 |
| [test_job_web_search.py](../backend/tests/test_job_web_search.py) | 覆盖联网提供方选择、岗位关键词、网页验证、抓取超时和候选切换。 |
| [test_live_asr.py](../backend/tests/test_live_asr.py) | 覆盖临时字幕票据、音频缓冲、滑窗并发与断开清理。 |
| [test_live_captions.mjs](../backend/tests/test_live_captions.mjs) | 验证浏览器的 300 ms 音频包、字幕序号更新和网络背压。 |
| [test_local_inference.py](../backend/tests/test_local_inference.py) | 验证本地模型共用 FIFO、执行租约、排队取消与过期恢复。 |
| [test_mcp_admission.py](../backend/tests/test_mcp_admission.py) | 覆盖工具容器启动、取消清理和名额归还。 |
| [test_mock_interview_flow.py](../backend/tests/test_mock_interview_flow.py) | 验证逐题流式评分、提交幂等、断开清理及部分结果保护。 |
| [test_preparations.py](../backend/tests/test_preparations.py) | 验证一站式准备的固定阶段顺序、幂等、崩溃衔接和人工确认。 |
| [test_public_evaluation.py](../backend/tests/test_public_evaluation.py) | 校验公共语料范围、参考证据、候选参数及四组实验流程。 |
| [test_relevance_calibration.py](../backend/tests/test_relevance_calibration.py) | 验证聊天相关度阈值校准、留出证据和可拒绝结果的行为。 |
| [test_rerank_cache.py](../backend/tests/test_rerank_cache.py) | 覆盖重排缓存的键、过期、部分命中与重复窗口分数聚合。 |
| [test_rerank_pool.py](../backend/tests/test_rerank_pool.py) | 覆盖 Qwen 重排连接池、并发共享和取消时的资源收尾。 |
| [test_retrieval_context.py](../backend/tests/test_retrieval_context.py) | 覆盖原文窗口、Unicode、引用偏移、父段验证及回退。 |
| [test_retrieval_pipeline.py](../backend/tests/test_retrieval_pipeline.py) | 验证标题保护、有效候选回填、弱相关过滤和重叠去重。 |
| [test_run_summaries.py](../backend/tests/test_run_summaries.py) | 验证列表可轻量查询公司、岗位和分数。 |
| [test_skill_acceptance.py](../backend/tests/test_skill_acceptance.py) | 核对七项 Skill 的验收合同、引用锚点和来源白名单。 |
| [test_skill_acceptance_api.py](../backend/tests/test_skill_acceptance_api.py) | 验证验收收据流式返回、历史复现、归属隔离与取消。 |
| [test_skill_quality.py](../backend/tests/test_skill_quality.py) | 验证合成样本、人工标签约束及误判统计。 |
| [test_skill_routing.py](../backend/tests/test_skill_routing.py) | 验证明确选择、续问、风险决策与 Skill 自动匹配。 |
| [test_skills.py](../backend/tests/test_skills.py) | 验证内置目录发现、选中说明注入、上下文预算和工具范围。 |
| [test_stream_download.py](../backend/tests/test_stream_download.py) | 验证 MinIO 分块下载、提前关闭与接口资源释放，也检查工作流可以构建。 |
| [test_task_brief_api.py](../backend/tests/test_task_brief_api.py) | 验证目标在真实上下文压缩后保留，支持清除和版本化重试。 |
| [test_task_worker.py](../backend/tests/test_task_worker.py) | 覆盖独立 Worker 的幂等提交、节点收据、取消、恢复和未确认费用处理。 |
| [test_task_workspace.py](../backend/tests/test_task_workspace.py) | 覆盖工作区产物约束、大小配额、归属、完整性和重试。 |
| [test_tts_admission.py](../backend/tests/test_tts_admission.py) | 验证语音签名票据、聚合限流、并发和取消释放。 |
| [test_tts_safety.py](../backend/tests/test_tts_safety.py) | 覆盖语音 PCM 产物、超长文本分段、合成共享和取消。 |
| [test_web_bridge.py](../backend/tests/test_web_bridge.py) | 验证同源 Web 的认证恢复、CSRF 和管理员权限。 |
| [test_web_evaluation_checkpoints.py](../backend/tests/test_web_evaluation_checkpoints.py) | 验证 Web 评测的续跑、检查点压缩、版本检查和报告删除。 |
| [test_worker_faults.py](../backend/tests/test_worker_faults.py) | 使用独立进程验证强杀后的节点复用、费用不确定、取消和组合任务重接。 |
| [test_workspace_docker.py](../backend/tests/test_workspace_docker.py) | 通过真实 Docker 容器验证离线导出、重启后下载和并行调度。 |

## 部署侧运行入口

这些文件位于项目根目录和 `deploy/`。它们连接 API、独立 Worker、Docker 依赖、网关和本机推理进程。

| 文件 | 职责 |
| --- | --- |
| [start.sh](../start.sh) | 项目根目录的一键启动入口，将启动、停止和开发选项交给部署启动器。 |
| [start.command](../start.command) | macOS 可双击的本机启动入口。 |
| [deploy/LOCAL_START.md](../deploy/LOCAL_START.md) | 说明本机启动、联调和主要运行选项。 |
| [deploy/.env.example](../deploy/.env.example) | 部署配置示例，说明 Compose 和启动器所需变量。 |
| [deploy/local_stack.py](../deploy/local_stack.py) | 启动和停止 Docker 依赖、FastAPI、前端、Worker、模型服务和可选隧道。 |
| [deploy/migrate_database.py](../deploy/migrate_database.py) | 使用本机管理权限启动数据库迁移，维护运行账号与管理操作的分离。 |
| [deploy/harden_local_storage.py](../deploy/harden_local_storage.py) | 执行本机存储和网络暴露面加固。 |
| [deploy/docker-compose.gateway.yml](../deploy/docker-compose.gateway.yml) | 定义对外服务的同域网关容器。 |
| [deploy/docker-compose.mcp.yml](../deploy/docker-compose.mcp.yml) | 定义受限 MCP 搜索运行所需容器与连接。 |
| [deploy/docker-compose.milvus.yml](../deploy/docker-compose.milvus.yml) | 声明本机 Milvus 容器及持久数据。 |
| [deploy/docker-compose.rabbitmq.yml](../deploy/docker-compose.rabbitmq.yml) | 定义 RabbitMQ 消息服务。 |
| [deploy/docker-compose.redis.yml](../deploy/docker-compose.redis.yml) | 定义 Redis 缓存服务。 |
| [deploy/gateway/README.md](../deploy/gateway/README.md) | 说明统一入口的部署和转发方式。 |
| [deploy/gateway/configure_origin.py](../deploy/gateway/configure_origin.py) | 规范单个浏览器来源并维护允许的来源配置。 |
| [deploy/gateway/nginx.conf](../deploy/gateway/nginx.conf) | 配置前端、API 和实时连接的统一转发。 |
| [deploy/milvus/embedEtcd.yaml](../deploy/milvus/embedEtcd.yaml) | 配置当前 Milvus 的内嵌 etcd。 |
| [deploy/asr/README.md](../deploy/asr/README.md) | 说明 ASR 与 TTS 所需模型和本地 Worker 启动方式。 |
| [deploy/asr/requirements.txt](../deploy/asr/requirements.txt) | 语音运行环境依赖。 |
| [deploy/asr/qwen_tts_loader.py](../deploy/asr/qwen_tts_loader.py) | 加载 Qwen3-TTS CustomVoice 的精简本地运行模型。 |
| [deploy/asr/resident.py](../deploy/asr/resident.py) | ASR 常驻模型子进程，加载 Qwen3-ASR 并重复识别 WAV。 |
| [deploy/asr/synthesize.py](../deploy/asr/synthesize.py) | 执行离线 Qwen3-TTS 合成，提供持续运行与流式音频生成入口。 |
| [deploy/asr/transcribe.py](../deploy/asr/transcribe.py) | 单次离线 ASR 转写入口。 |
| [deploy/asr/worker_server.py](../deploy/asr/worker_server.py) | ASR Unix Socket 服务，管理模型子进程、加载和请求。 |
| [deploy/ocr/recognize.py](../deploy/ocr/recognize.py) | 单图本地 OCR 子进程入口。 |
| [deploy/ocr/requirements.txt](../deploy/ocr/requirements.txt) | 本地 OCR 模型运行依赖。 |
| [deploy/ocr/resident.py](../deploy/ocr/resident.py) | OCR 常驻模型子进程，复用已加载权重。 |
| [deploy/ocr/worker_server.py](../deploy/ocr/worker_server.py) | OCR Unix Socket 服务，驱动识别、预热和卸载。 |
| [deploy/mcp/Dockerfile](../deploy/mcp/Dockerfile) | 构建受限 MCP 服务镜像。 |
| [deploy/mcp/README.md](../deploy/mcp/README.md) | 说明 MCP 服务、授权和部署边界。 |
| [deploy/mcp/broker.py](../deploy/mcp/broker.py) | 通过固定上游访问公开搜索，规范并按查询过滤搜索结果。 |
| [deploy/mcp/db_guard.py](../deploy/mcp/db_guard.py) | 检查数据库读取账号的实际授权。 |
| [deploy/mcp/entrypoint.py](../deploy/mcp/entrypoint.py) | 初始化受限容器的出站规则并降权。 |
| [deploy/mcp/policy.py](../deploy/mcp/policy.py) | 校验公开地址、搜索词与结果链接。 |
| [deploy/mcp/provision_db.py](../deploy/mcp/provision_db.py) | 初始化受限数据库读取账号。 |
| [deploy/mcp/requirements.txt](../deploy/mcp/requirements.txt) | MCP 运行依赖。 |
| [deploy/mcp/search_config.py](../deploy/mcp/search_config.py) | 定义受支持的搜索服务和上游主机。 |
| [deploy/mcp/secrets/.gitignore](../deploy/mcp/secrets/.gitignore) | 约束部署凭据文件进入 Git 的范围。 |
| [deploy/mcp/server.py](../deploy/mcp/server.py) | 提供受限的 search_web MCP 工具。 |
| [deploy/sandbox/Dockerfile](../deploy/sandbox/Dockerfile) | 构建一次性文档解析容器。 |
| [deploy/sandbox/Dockerfile.workspace](../deploy/sandbox/Dockerfile.workspace) | 构建离线工作区导出容器。 |
| [deploy/sandbox/README.md](../deploy/sandbox/README.md) | 说明 Runner、解析、MCP 与导出的运行边界。 |
| [deploy/sandbox/admission.py](../deploy/sandbox/admission.py) | 协调解析、受限工具和导出容器的有界队列及名额。 |
| [deploy/sandbox/audit.py](../deploy/sandbox/audit.py) | 记录沙箱生命周期与使用元数据，供排查。 |
| [deploy/sandbox/mcp_bridge.py](../deploy/sandbox/mcp_bridge.py) | 把 MCP stdio 请求转交到 Runner 的 Unix Socket。 |
| [deploy/sandbox/runner.py](../deploy/sandbox/runner.py) | 负责 Docker 受信控制，处理解析、OCR 回传、取消和受限 MCP 请求。 |
| [deploy/sandbox/sandbox-runner.service](../deploy/sandbox/sandbox-runner.service) | 托管 Runner 进程的 systemd 单元。 |
| [deploy/sandbox/setup.sh](../deploy/sandbox/setup.sh) | 准备沙箱启动所需环境。 |
| [deploy/sandbox/start.py](../deploy/sandbox/start.py) | 启动监听私有 Unix Socket 的 Runner。 |
| [deploy/sandbox/worker.py](../deploy/sandbox/worker.py) | 在一次性容器里解析单个文档，通过标准输入输出传输结果。 |
| [deploy/sandbox/workspace.py](../deploy/sandbox/workspace.py) | 在 Runner 上注册固定协议的工作区渲染接口。 |
| [deploy/sandbox/workspace_worker.py](../deploy/sandbox/workspace_worker.py) | 在离线容器内把结构化报告渲染为固定集合的文件。 |
