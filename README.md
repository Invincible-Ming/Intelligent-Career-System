# 智能求职 Multi-Agent 系统

基于 LangGraph Multi-Agent 与 RAG 的智能求职辅助平台：简历与岗位多维匹配、工具增强型 RAG 智能对话（联网搜索 + 百度地图）、面试真题预测、定制学习计划，并内置管理员专属的 RAG 评测模块。

当前使用积分制：初始赠送 100 分，每日签到领取 10 分；模型输入与输出每 1000 Token 消耗 1 分，
按 0.001 分累计。调用前预留，结束后按用量结算；缓存命中的步骤不重复扣分。
积分余额、签到和流水由后端 PostgreSQL 校验，管理员同样扣分。

默认启用本地 `KNOWLEDGE_PROVIDER=milvus`（Milvus + BM25 + RRF + BGE/Qwen 重排），检索管理员发布的公共知识资料与当前用户的私有文件，详见 [公共知识库说明](docs/public_knowledge.md)，积分规则见 [积分与用量说明](docs/subscriptions.md)。
cpolar 内网穿透与公网登录见 [同域网关启动说明](deploy/gateway/README.md)。

## 功能总览

对话支持 7 个可选求职 Skill：岗位定向简历优化、项目深挖面试、面试复盘与补强、企业与岗位调研、技术知识核查、简历经历证据检查、行为面试故事整理。七项均有服务端验收合同。 原始草稿验收的样本、人工复核与误判统计见 [Skill 质量对照](docs/skill-quality.md)。入口、执行边界和目录职责见 [Skills 与代码组织](docs/skills.md)。

本机已有 `career-agent` 环境和项目 Docker 容器时，可以在项目根目录执行：

```bash
./start.sh
```

也可在 macOS Finder 中双击 `start.command`。启动器依次检查 Docker 和容器、沙箱、前端、网关，
自动复用或取得 cpolar 公网地址，更新登录允许列表和小程序开发地址，再启动后端，完成后输出访问地址。
查看状态用 `./start.sh status`，停止脚本管理的服务用 `./start.sh stop`。
完整选项、日志和首次准备要求见 [一键启动说明](deploy/LOCAL_START.md)。

数据库结构变更由独立管理进程执行，API 和 Worker 使用受限业务账号；存储端口只绑定本机。
现有部署的加固迁移、凭证保管、注册及积分预算限制见 [部署安全加固说明](docs/security-hardening.md)。
后台任务的全局／个人限额、跨 Worker 文档并发和共用容器队列见 [并发配置说明](docs/background-concurrency.md)。

文档上传通过 RabbitMQ 独立 Worker 异步解析和索引，上传后可关闭页面；任务状态持久化，异常自动重试。部署、配置和验证见 [文档后台队列](docs/document_queue.md)。

聊天与岗位调研支持有界计划、失败重试与替代来源，并通过统一工具执行层进行权限、持久化预算和审计检查，见 [调研与工具执行说明](docs/tool_research.md)。

Web 的“我的账户 → 执行记录”集中查看匹配、题库、学习计划与模拟面试，关联投递、恢复和工具审计；这是一层只读视图，说明与边界见 [统一执行记录](docs/execution-center.md)。

“求职 → 一站式准备”按固定阶段安排岗位匹配、面试题库与学习计划；聊天目标独立于上下文摘要保存。运行快照、版本采用、调用用量与 CI 验证见 [Harness 实施说明](docs/harness-runtime.md)。

岗位匹配、题库和学习计划通过独立 `task_worker` 执行；任务目标、约束、人工确认与节点结果持久化，API 重载不结束后台执行。已完成节点在恢复时复用；调用结果不明时要求确认可能重复计费后再继续。聊天历史摘要继续独立控制上下文长度。

| 页面 | 说明 |
|------|------|
| 智能对话 | 工具增强型 ReAct Agent：受限联网搜索 + 百度地图（定位 / POI 检索 / 路线规划 / 天气 / 通勤矩阵），流式回答并展示工具调用进度 |
| 知识库 | 文档上传（PDF / DOCX / XLSX / TXT / MD）、沙箱解析、切块、向量化入库与本地混合检索 |
| 岗位匹配 | 并发分析简历和 JD，五维加权打分；校验异常时标注未复核并继续展示，已确认未解决的问题转人工；支持删除历史记录 |
| 面试准备 | 基于匹配任务的岗位要求与能力缺口，生成专属面试预测题与要点 |
| 学习计划 | 基于匹配任务中的缺失技能，定制分周学习路径 |
| 我的积分 | 签到、余额与逐次 Token 消耗明细 |
| 评测（管理员） | RAG 检索与回答质量的 A/B 对比评测，自动生成 HTML 报告 |

## 系统架构

```
浏览器（Vue Web :8501）
        │ cookie 会话 + REST / SSE
        ▼
FastAPI 后端 :8000 ──── Redis（分析缓存）
        │
        ├── PostgreSQL      业务数据、会话、LangGraph 检查点
        ├── MinIO           原始文档存储
        ├── Milvus + BM25   向量 + 倒排双索引
        ├── 阿里云百炼       对话与摘要（当前默认 deepseek-v4.1-flash；可选云端向量）
        ├── 本机推理服务     Ollama 向量化 / Qwen 重排 / MLX 本地 OCR、ASR 与 TTS
        ├── 小米 MiMo       离线 RAG 评测（及可选备用 OCR 接口）
        └── 百度地图 MCP     定位 / POI / 路线 / 天气（远程 Streamable HTTP）

安全沙箱：沙箱 Runner（持有 Docker 权限，Unix socket 通信）
        └── 临时容器：文档解析（含 OCR）/ MCP 联网搜索（无网络、只读、用后即删）
```

MCP 工具按信任等级分两条接入路径：

- **沙箱路径**：本机执行的联网搜索工具，经 Runner 在一次性容器中运行（无网络、只读、用后即删）
- **直连路径**：可信官方远程服务（百度地图 MCP），后端进程经 Streamable HTTP 直连，AK 由 `backend/.env` 提供

- 所有模型调用统一由后端执行，密钥不进入沙箱容器
- 业务数据按用户 `owner_id` 强制隔离；配置唯一来源为 `backend/.env`

### 文档处理、评分与评测边界

- **提示词管理**：自有提示词集中在 `backend/app/core/prompts.py`，覆盖简历/JD 抽取、
  匹配评分、事实校验、面试、学习计划、聊天、摘要、OCR、RAG 问答/反思和 JSON 修复。
  统一原文证据、能力程度、条件逻辑及简短输出要求，业务材料按 JSON 字段传入。
  版本及维护边界见 [提示词说明](backend/PROMPTS.md)；提示词不替代程序鉴权、工具限制和预算控制。
- **文档复用**：同一用户、格式、类型、解析版本和分块配置指纹下按整文件 SHA-256 去重；变更文件仍完整
  解析和分块，Embedding 按模型、维度和分块文本复用缓存，仅未命中的分块调用向量模型。
  这属于向量计算复用，不是 PDF/DOCX 的二进制增量解析。
- **按类型分块**：简历按经历/项目、JD 按职责/必备项/优先项，技术资料按章节；无明显结构时递归切分。
  Markdown 表格和代码、Excel/Word 记录独立处理，长段落再切为有界子块。父正文保存于
  `document_parses.parents` 一次，子块只保留引用与位置；`chunking_config` 记录策略、预算和独立版本。
  旧块与旧向量继续可用，不自动调用模型重建。存储去重与升级说明见 [文档处理说明](backend/DOCUMENT_PIPELINE.md)。
- **PDF 阅读顺序**：根据文本块坐标做递归空白分割，优先按栏阅读，并分隔跨栏标题；
  模糊或重叠版面回退到几何顺序，低质量文本继续走 OCR。复杂表格、无明显栏间空白等版面
  不保证正确恢复；当前解析版本为 `structure-v5-pdf-headings`。
  PDF 的章节编号、常见章节名和相对较大的短标题会标记为 `heading`，正文为 `paragraph`，
  章节路径跨页保留。标题识别采用规则与字号启发式，不代表完整的表格、代码或版式识别。
- **Markdown 上传**：支持 `.md`，识别 `#` 标题及下划线式标题，按标题层级记录章节路径；
  保留列表、表格和行内标记原文，围栏代码块中的标题符号不参与章节识别。
  接入现有父子分块、缓存与向量入库流程，不执行文档代码、不渲染 HTML，也不下载远程图片。
  升级后须重新构建 `career-document-sandbox:1` 镜像，并重启 Runner、后端和前端；命令见
  [文档处理说明](backend/DOCUMENT_PIPELINE.md)。
- **同名文档与预览**：文件名不作为候选人或版本归属依据；内容改变时保留独立文档，不自动合并或覆盖。
  列表按上传时间倒序展示，北京时间精确到秒；同名记录标注“同名最新/同名历史”，页面不展示文档 ID。
  选择器以文档 ID 为值，首次默认最近上传的已就绪记录，手动选择会保留；上传后选中本次返回的记录。
  相同 ID 在接口响应中重复出现时仅展示一次，不隐藏不同 ID 的同名文件；不同文件名同样独立区分。
  匹配历史显示当时所选文档的文件名和上传时间，不替换为新上传的简历。
  文档列表及匹配页可按需查看解析原文，`GET /api/documents/{document_id}/text` 先校验当前用户归属，
  仅读取已有解析文本，不触发 OCR/模型调用；预览以白底黑字展示正文，支持滚动、选择和复制，
  只保留文件名、上传时间及必要的状态提示；无解析缓存的旧文档会提示重新上传。无需数据库结构迁移。
- **五维匹配**：技能 40%、经验 25%、职责 20%、学历 10%、加分项 5%，总分由代码计算。
- **匹配记录删除**：历史列表和当前报告提供删除入口，确认后通过 `DELETE /api/runs/{run_id}`
  清理当前账号的匹配记录、分析报告、派生面试/学习任务及各自检查点；已上传文档与索引保留。
  已完成、失败、待审核记录可删除；父任务或关联计划正在运行时返回 409。
  删除与恢复、派生任务创建通过父记录行锁协调，业务数据和检查点在同一 PostgreSQL 事务内清理。
  删除后同步清除前端对应结果，刷新历史列表；没有数据库结构迁移。
- **评估日期**：后端按北京时间生成 `assessment_date`，保存在任务检查点和报告中；
  报告生成及全部校验轮次使用同一日期，禁止模型猜测当前年份或以文档中的日期代替。
  在读学历、预计毕业日期在未来本身不构成冲突，只有确实矛盾的原文日期才提示核实。
  简历抽取只保留日期事实，已升级抽取缓存版本；填写修改意见重新评估时刷新日期，
  直接人工接受仍保留原报告日期，旧报告不自动改写。时间语义仍由模型判断，不是完整的日期规则引擎。
- **原文与要求逻辑**：匹配生成与校验均读取简历、JD 原文，摘要仅供定位；JD 保留技能组的
  `any`（至少一项）与 `all`（全部满足）关系。能力程度沿用原文，不把“熟悉/掌握”提升为“精通”。
  抽取提示词版本已更新，旧版分析缓存不会直接用于新的抽取请求。
- **有限纠错**：默认最多 2 轮 Verify 调用（允许修正后再复核），全部轮次共用 60 秒；
  单轮输出上限 3072 Token，实际还受全局模型输出上限约束。校验关闭 Schema 与网络隐式重试，
  自动通过后直接输出最终报告。达到上限或调用异常但没有已确认且仍存在的问题时，
  任务完成并展示报告，同时保留“自动校验未完成”标识；已确认的错误原句仍存在、无法修正或修正无效时暂停人工审核。
  人工审核可接受当前报告，或填写意见重新生成与校验；重新校验不通过会再次暂停。
  人工接受、AI 校验通过及未复核完成分别记录，修正后不直接视为校验通过。
- **校验展示**：只接受简短结论及最多 3 项结构化问题，检查引文是否来自指定原文。
  通过/未通过结论与问题列表矛盾、引文不可定位或输出超长时保留错误诊断；
  没有已确认未解决问题时继续展示报告，不把技术失败伪装成校验通过。
  校验摘要、问题与修正记录保存在报告的 `verification` 字段，页面单独展示，不再追加到候选人风险。
  已生成但尚未复核的修正版有单独状态，历史报告中的旧版校验长文仅在展示时隔离，不改写历史数据。
- **公开检索授权**：开始匹配时可选“补充检索公开岗位资料”（API 字段 `research_approved`，
  默认 false）。仅明确授权后使用受限搜索工具，AI 校验通过和人工审核本身均不会授予该权限。
- **官方 RAGAS**：评测模块可选安装 `backend/requirements-evaluation.txt`，固定使用 `ragas==0.3.9`
  四指标实现，并通过现有百炼服务调用模型。评测异常不补默认分，真实零分参与平均值；
  报告记录评测引擎和模型。旧版自定义指标报告与新 RAGAS 分数不可直接横向比较。

## 项目结构

```
backend/
├── app/
│   ├── main.py              # FastAPI 入口
│   ├── core/                # 配置、数据库、限流、数据模型、日志与链路追踪
│   ├── security/            # 认证（密码哈希、会话校验、角色注入）
│   ├── api/                 # 业务 / 对话 / 认证路由
│   ├── services/            # 文档、MinIO、Milvus、BM25、Reranker、
│   │                        # 混合检索、百炼、缓存、MCP、沙箱客户端等服务
│   ├── agents/              # LangGraph Multi-Agent 工作流与对话 Agent
│   └── evaluation/          # 评测模块（数据集 / 运行器 / 报告）
└── scripts/                 # 启动依赖、管理员维护和 RAGAS 评测脚本
frontend/
├── src/views/              # Vue 业务页面
├── src/components/         # 通用视图与报告、引用组件
├── src/composables/        # 登录状态和持久化任务交互
├── src/lib/                # API、SSE、音频和类型
├── src/style.css           # 统一主题与响应式样式
├── public/brand/           # 品牌素材
└── tests/                  # Vue 回归测试
deploy/
├── sandbox/                 # 文档解析沙箱（Runner / Worker / 审计）
└── docker-compose.*.yml     # Milvus / Redis / MCP 中间件编排
docs/                        # 安全设计文档
```

## 可观测性

每个请求都会分配 `trace_id`（或沿用上游 `X-Request-ID`），并回写到响应头：

```bash
curl -i http://localhost:8000/api/documents -H "X-Request-ID: my-trace-001"
# 响应头含X-Request-ID: my-trace-001，日志中同一 trace 下可看到全部节点
```

日志行尾统一带 `[trace=...]`；用户报障时提供该 ID 即可检索完整链路。
`LOG_JSON=true` 切换为单行 JSON 输出，便于接入日志采集系统。

## 快速开始

### 环境要求

- Python 3.11+，Docker Desktop
- 阿里云百炼 API Key（模型广场领取各模型免费额度）
- 百度地图开放平台 AK（可选，用于对话 Agent 的地图能力）

### 1. 启动中间件（Docker）

```bash
docker compose -f deploy/docker-compose.milvus.yml up -d
docker compose -f deploy/docker-compose.redis.yml up -d
```

Milvus 现在使用单容器 `career-milvus`：内嵌 etcd、RocksMQ 与本地文件存储，
向量和元数据统一持久化在 `career_milvus_embedded_data` 卷，仍通过
`http://127.0.0.1:19530` 访问。业务文件的 `career-minio` 继续保留。
这是单机部署，不提供高可用；不要执行 `down -v` 删除正式数据卷。
原三容器部署必须先导出/迁移向量，不能直接将原 MinIO 或 etcd 卷挂到新容器。
本机 2026-11-04 的迁移备份与校验报告位于
`deploy/.local/milvus_migration/20261104_single/`，旧三份卷保留用于回退。

### 2. 配置后端

```bash
cd backend
cp .env.example .env   # 若无模板则按 .env 内字段说明手动创建
```

所有配置**仅从 `backend/.env` 读取**，不受终端环境变量影响。

### 3. 初始化管理员账号

```bash
python scripts/manage_security.py --bootstrap-admin
# 凭据生成于 backend/.local/initial_login.json（0600 权限）
```

### 4. 启动文档解析沙箱（必须先于后端）

```bash
docker build -f deploy/sandbox/Dockerfile -t career-document-sandbox:1 .
cd backend
python ../deploy/sandbox/start.py
```

### 5. 启动后端与前端

```bash
# 后端（backend/ 目录下）
uvicorn app.main:app --reload

# 前端（frontend/ 目录下）
npm ci
npm run dev
```

访问 `http://localhost:8501`，API 文档见 `http://localhost:8000/docs`。

## 关键配置项（backend/.env）

| 配置 | 说明 | 当前值 |
|------|------|--------|
| `MAX_UPLOAD_SIZE_MB` | 单文件上传上限 | 50 |
| `MAX_CHUNKS_PER_DOCUMENT` | 单文档分块数上限 | 512 |
| `MAX_MODEL_CALLS_PER_OPERATION` | 单次操作模型调用上限（**管理员不限**） | 200 |
| `MATCH_VERIFY_MAX_ROUNDS` | 所有用户的校验轮数上限（可设 1～4） | 2 |
| `MATCH_VERIFY_TIMEOUT` | 整个校验阶段耗时上限（秒） | 60 |
| `MATCH_VERIFY_MAX_OUTPUT_TOKENS` | 单轮校验输出上限 | 3072 |
| `MATCH_ENABLE_THINKING` | Qwen3.7 Flash 的匹配链路思考开关，通过 `extra_body.enable_thinking` 传入 | false |
| `MATCH_REASONING_EFFORT` | Qwen3.8 Flash 的匹配链路推理强度，none 表示关闭思考 | none |
| `EVALUATION_METRIC_MAX_CALLS` | 每个样本四项指标合计的 LLM 调用上限，管理员也生效 | 16 |
| `EVALUATION_METRIC_MAX_OUTPUT_TOKENS` | 每次指标 LLM 调用输出上限 | 2048 |
| `UPLOAD_TOTAL_TIMEOUT` | 上传解析总耗时上限（秒） | 600 |
| `OCR_PROVIDER` | 文档 OCR 服务；bailian 或 mimo，旧部署默认 bailian | mimo |
| `MIMO_BASE_URL` | 小米 OpenAI 兼容接口 | https://api.xiaomimimo.com/v1 |
| `MIMO_OCR_MODEL` | 小米 OCR 使用的视觉模型，关闭深度思考 | mimo-v2.6-flash |
| `MIMO_API_KEY` | 小米密钥，仅保存在后端 .env，不传入沙箱 | 见 .env |
| `BAILIAN_OCR_MODEL` | OCR_PROVIDER=bailian 时使用 | qwen-vl-ocr-2025-11-20 |
| `BAIDU_MAP_MCP_URL` | 百度地图 MCP 接入地址（含 AK），留空则不加载 | 见 .env |
| `CHUNK_SIZE` / `CHUNK_OVERLAP` | 切块长度与重叠 | 800 / 100 |
| `RESUME_CHUNK_SIZE` / `RESUME_CHUNK_OVERLAP` | 简历子块长度与重叠（字符） | 600 / 60 |
| `JD_CHUNK_SIZE` / `JD_CHUNK_OVERLAP` | JD 子块长度与重叠（字符） | 600 / 60 |
| `EMBED_CACHE_TTL` | Embedding 向量缓存时长（秒） | 604800（7 天） |
| `EVALUATION_STORE_REDIS_ENABLED` | 评测实验状态落 Redis | true |
| `LOG_LEVEL` | 日志级别 | INFO |
| `LOG_JSON` | 切换单行 JSON 日志 | false |
| `LOG_ACCESS_ENABLED` | 记录访问日志 | true |

OCR 切换到小米时，在 `backend/.env` 设置 `OCR_PROVIDER=mimo`、`MIMO_API_KEY`、
`MIMO_BASE_URL=https://api.xiaomimimo.com/v1` 和 `MIMO_OCR_MODEL=mimo-v2.6-flash`，
重启后端生效。对话、摘要和岗位匹配继续使用各自的百炼配置。
沙箱仅渲染文档页，后端把页面通过 Base64 交给 OCR；密钥不传入容器，无需重建沙箱镜像。
MiMo OCR 关闭深度思考，并继续受全局模型输出、调用次数及上传总耗时预算约束；
输出被截断时会明确报错，避免把残缺页面当成完整文档保存。
接口说明见[小米图片理解文档](https://mimo.mi.com/docs/en-US/quick-start/usage-guide/multimodal-understanding/image-understanding)。

## 缓存与状态存储

BGE 重排默认按需加载，避免在 8GB Mac 等资源紧张环境中提前占用统一内存。内存充足时可设置 `RERANKER_PRELOAD_ON_STARTUP=true`，在后端启动时加载并执行一次本地推理，完成后才开放 API；启动预热上限由 `RERANKER_STARTUP_TIMEOUT` 控制，默认 120 秒。开启后预热失败会停止启动；关闭重排时跳过。模型按后端进程各持有一份，现有单进程启动方式会在请求间复用。

本地重排同一时刻只允许一次推理，其余请求按先到先服务排队。每个后端进程默认最多等待 8 个请求（`RERANKER_MAX_WAITERS`，范围 0～64，0 表示不排队），排队上限 10 秒（`RERANKER_QUEUE_TIMEOUT`，范围大于 0 且不超过 60 秒）；队列满或等待超时明确报错，不伪装成零命中。入队发生在懒加载前，冷启动同样受限。排队时取消会移除请求；正在计算时取消不会中断 PyTorch 原生计算，执行位置保留到计算结束，防止推理叠加。关闭服务时拒绝新请求并清退等待者，等正在加载或计算的任务结束后释放模型。每次计算结束释放空闲 MPS 缓冲区，工具层不立即重试本地检索超时。排队耗时仍计入工具和请求总耗时预算，没有额外延长外层超时。

一键启动脚本在原有后端就绪等待时间上，额外预留该模型预热上限；不改变单次检索超时或其他服务的等待时间。

| 数据 | 存储位置 | 失效策略 |
|------|---------|---------|
| Embedding 向量 | Redis + 进程内 LRU | `EMBED_CACHE_TTL`（默认 7 天） |
| 分析结果 | Redis | `ANALYSIS_CACHE_TTL`（默认 1 天） |
| 评测实验状态 | Redis（按 `owner_id` 命名空间） | 终态 7 天TTL |
| BM25 倒排索引 | 进程内存 | 上传/删除串行更新语料，构建后整体发布 |

Redis 不可用时，Embedding 与评测状态会自动降级：缓存直接调用模型，评测状态暂存进程内，均不影响功能正确性。

三个缓存服务共用一个进程内 Redis 连接池。启动预热逐条建立并检查连接，
每条连接保持独占，全部检查后统一归还，避免将同一连接的多次 PING 当成多条连接。
预热数量不超过池容量；日志区分全部成功、部分成功和失败。预热中断时也会归还
已借出的连接，关闭临时客户端不会关闭共享池。预热只反映启动时的检查结果，
运行期间连接仍可能断开并按现有策略重连或降级。

BM25 使用独立的写入锁和快照锁：写入锁覆盖读取当前语料、后台构建和发布，
避免并发上传或删除覆盖其他操作；检索只短暂取得快照锁，构建期间继续读取旧索引。
构建失败时保留完整旧索引。`rebuild(rows)` 用于启动或独立维护时的全量替换，
在线文档更新使用 `add_document` / `delete_document`。索引与锁均为进程内状态，
多 worker 或多副本之间仍需额外的索引同步机制。

## 角色与限流

| 能力 | 管理员 | 普通用户 |
|------|--------|----------|
| 模型调用次数 | 不限 | 200 次 / 操作 |
| 生成频率 | 不限 | 10 次 / 分，200 次 / 天 |
| 评测模块 / 检索验证 / 知识资料维护 | ✅ | ❌ |
| 对话 / 简历上传 / 岗位匹配 | ✅ | ✅ |

限流报错会以具体原因透出至前端（如「本次操作已达到模型调用次数上限（200 次）」）。

## 安全设计

- **配置隔离**：配置只读 `backend/.env`，终端环境变量（代理、旧密钥）在启动时被主动清除
- **解析沙箱**：文档不在后端进程内解析，统一交给临时容器；容器无网络、UID 10001、只读、无 capabilities
- **数据隔离**：文档、会话、任务、向量全链路按 `owner_id` 过滤，管理员无跨用户数据权限
- **能力白名单**：MCP 工具按能力白名单校验；模型不可指定镜像、挂载或 Docker 参数
- **角色化限流**：模型调用计数与频率限制对普通用户生效，管理员豁免（总耗时上限仍生效）
- 敏感文件（`.env`、`.local/`）已在 `.gitignore` 中排除

## 切换 Embedding 模型

当前本机默认使用 `EMBEDDING_PROVIDER=ollama`（`OLLAMA_EMBEDDING_MODEL=qwen3-embedding:0.6b`，1024 维）；如需切换为阿里云百炼云端向量模型，可在 `backend/.env` 设置 `EMBEDDING_PROVIDER=bailian` 并配置：

```bash
# backend/.env
BAILIAN_EMBEDDING_MODEL=qwen3.7-text-embedding-flash
EMBEDDING_DIMENSION=1024
```

| 模型 | 支持维度 | 说明 |
|------|---------|------|
| `qwen3.7-text-embedding` | 256 ~ 2560（默认 1024） | 标准版，效果优先 |
| `qwen3.7-text-embedding-flash` | 256 ~ **1024**（默认 1024） | 成本与吞吐更优，单价 0.125 元/百万 Token |

两者都支持 201 种语言、128K 长文本；flash 在语义、跨语言及代码检索上与标准版基本持平，
AIRBench-zh 略优约 3%。**代码检索能力两者都支持**，换 flash 不会损失。

**换模型无需重建 Collection**（前提维度不变）。但注意：

- `EMBEDDING_DIMENSION` 必须与 Milvus Collection 的 `dim` 一致，否则向量写入失败；
- 向量缓存的 key 含模型名，换模型后旧缓存自动失效，不会返回另一模型的向量；
- flash 版维度上限是 1024，配成 1536+ 会在启动时报错（已加校验）。

## 已知边界

- 对话新增服务端意图识别：明确需求先走规则，模糊请求最多调用一次分类模型（默认复用对话模型，最多等待 3 秒）。
  `CHAT_INTENT_LLM_ENABLED` 可关闭模型补充分支，`CHAT_INTENT_MODEL` 可指定分类模型，
  `CHAT_INTENT_TIMEOUT` 控制分类耗时。业务意图和风险标签分开记录在消息现有 `meta_data.intent_analysis` 中，
  无需数据库迁移或新增前端输入；客户端不能提交或覆盖分类结果。流式回复的首个 SSE 数据帧及非流式响应带有
  `intent_analysis`，聊天界面不展示这些内部标签。
- 意图标签只帮助组织回答，不触发岗位匹配任务、不授予权限。明确的系统提示/凭证提取、跨用户读取请求返回固定说明，
  并从后续模型历史和摘要中排除；规则覆盖或分类故障时，本轮仅普通回答、不提供工具。
  自伤危机信号使用固定支持性回应，建议联系身边可信任的人及必要的当地紧急服务，不编造热线或执行联网搜索。
  该路由器只是常见风险的第一道识别，不是完整内容审核、所有越狱攻击的防线或专业临床危机评估，
  不替代服务端归属校验、工具参数外发检查和输出审核。支持性回应参考
  [WHO 关于自杀危机支持的说明](https://www.who.int/news-room/questions-and-answers/item/suicide)。

- 图片内绘制的文字（非页面文字层）不会进入知识库，OCR 不可靠的图片页将跳过并占位
- IP 定位仅精确到城市级别；知识库覆盖范围内的地点与路线查询不受影响
- 评测实验列表保存在 Redis，重启后仍可查询；已生成的 HTML 报告保留在 `backend/evaluation_reports/`
- 免费模型额度按系列各 100 万 Token、90 天有效，批量上传扫描版大文件前请留意控制台余量

## 索引重建与项目检查

日常上传、解析与检索不依赖本地知识资料目录；原文件存于 MinIO，正文和分块存于
PostgreSQL，向量存于 Milvus。重新建立索引时使用已有分块，不必重新上传：

```bash
cd backend
python scripts/reindex_local_documents.py
# 确认预检结果后才执行，真实调用 Embedding，创建新 Collection 并保留旧集合。
python scripts/reindex_local_documents.py --execute
```

按脚本输出配置目标 Collection 后再启动后端，不要直接清空线上集合。
旧集合若缺少 owner_id，不能继续用它提供多用户检索。

2026-11-03 按当前使用需求移除了代码测试与一次性实验脚本。CI 保留语法和静态检查，
小程序可以运行 `npm run check` 检查类型；RAGAS 业务评测、数据集与文档重建功能保留。
保留脚本的用途见 [脚本说明](backend/scripts/README.md)。

### Vue Web 前端（当前默认）

Web 已迁移至 `frontend/src`（Vue 3 + TypeScript）。一键启动仍使用 `./start.sh`，访问 8080 统一入口；前端独立开发在 `frontend` 运行 `npm ci && npm run dev`。详见 [Vue 前端说明](frontend/README.md)。旧 Streamlit 源码已移除，默认启动 Vue。

本轮代码分层与兼容入口见 [模块整理说明](docs/code-structure.md)。
