# 任务沙箱工作区

本阶段面向已有的岗位匹配、面试题库、学习计划任务，提供独立、可恢复的文件交付。它补充现有检查点，不替代业务数据库，也不把整个模型工作流搬入容器。

## 执行链路

1. Task Worker 保存报告的同一个租约事务中，写入 `task_workspaces` 导出请求。
2. Worker 独立领取导出请求，保存 60 秒执行租约。默认每个 Worker 同时执行一个导出，与付费模型任务分开调度。
3. 通过私有 Unix socket，将当前任务结果快照交给 Sandbox Runner。无需把简历原文件、项目目录、数据库账号或模型密钥放入容器。
4. Runner 按固定参数启动 `career-task-workspace:1` 临时容器。容器在私有 `/tmp` 工作目录写出文件，再通过 stdio 返回字节及 SHA-256。
5. 后端重新校验路径白名单、大小、UTF-8、校验和，以及 JSON 内容是否对应这次报告、清单与任务记忆。再次校验 owner、报告指纹、generation 与有效租约，原子发布文件。
6. 发布后删除临时容器。文件字节长期保存在 PostgreSQL，容器删除、Worker/Runner 重启不会丢失已发布文件。

导出不调用模型、不扣模型积分。失败最多自动尝试 3 次，并带退避；进程异常退出后等租约到期安全重做导出。报告本身保持原有完成状态，不重新执行付费模型节点。用户在执行详情可单独重试文件导出。

## 产物与持久化

固定四个逻辑路径：

| 路径 | 内容 |
|---|---|
| `reports/report.md` | 可阅读的报告，暂停任务带阶段报告标记 |
| `reports/report.json` | 已保存的结构化结果 |
| `task/manifest.json` | 任务编号、导出版本、类型、状态与来源文档编号 |
| `task/memory.json` | 当前任务的目标、约束、确认记录等已有任务记忆 |

这些是逻辑文件名，不是可由模型拼接的宿主路径。当前仅支持固定报告导出动作；没有开放任意命令、脚本运行、任意文件上传、任意目录读写或包安装。后续若需要 CSV/文档转换，按固定操作白名单扩展，并分别设验收与预算。

`task_workspaces` 保存导出状态、报告指纹、generation、ready_generation、尝试次数和执行租约。`workspace_files` 保存当前已发布版本的字节、路径、大小、SHA-256。没有为每个用户常驻 Docker 容器，也没有给后端新增 Docker socket 挂载。

单文件最多 512 KiB，单任务文件合计最多 2 MiB、固定 4 份。仅保留最新成功版本，刷新失败时保留上次文件，页面明确标注旧版本。整体存储随任务数增加，当前未增加自动保留期限；删除业务任务通过外键级联删除工作区及文件。未重复存储原始简历、文档分块或父块正文。

## 并发、归属与安全

- API 从登录身份取得 owner；即使管理员，也不能读取其他用户的任务文件。下载同时校验 owner、run_id 与 file_id，不返回持久化存储路径或租约 Token。
- 新报告生成/人工审核继续会使旧导出失效。过期 Worker、旧 generation 和来源报告已变化的响应均不能覆盖新文件。旧版接口修改报告也会通过指纹检查显示过期。
- 模型结果是数据。文件导出不执行 Markdown、HTML、代码片段或文件名中的指令，不请求其中的远程资源。下载使用 attachment、no-store、nosniff。
- 容器使用非 root UID 10001、只读根文件系统、`network=none`、全部 capabilities 移除、no-new-privileges、128 MiB 内存、0.5 CPU、32 PID 和 16 MiB noexec tmpfs。没有宿主目录、Docker socket 或其他用户目录挂载。
- 与文档解析共享 Runner 容器并发名额，包含排队的单次 Runner 请求最长 25 秒，客户端默认 20 秒；过期结果不发布。退出时清理容器，Runner 重启按 workspace 标签回收遗留容器。
- 生产仍需让 Runner 与 FastAPI 使用不同 OS 身份；本机同一 macOS 账号只验证容器和任务数据隔离，不等于 Docker 控制面权限已经隔离。
- 审计仅记录任务编号、用户哈希、版本、耗时和错误类型，不记录报告正文或密钥。

## 使用与启动

镜像与表结构已在本次本机验证中准备。其他部署环境需先构建镜像：

```bash
docker build -f deploy/sandbox/Dockerfile.workspace -t career-task-workspace:1 .
```

后端启动时通过现有表初始化创建两个新增表；再重启 Runner 与 Task Worker，使新代码生效。本地一键启动可在项目根目录执行 `./start.sh restart --reload`，沿用原有穿透配置；仅本地使用则 `./start.sh restart --local --reload`。仅刷新前端或只让 Uvicorn reload，不会更新独立 Runner/Worker 的代码。

进入“我的 → 执行记录”，打开匹配/题库/计划任务，在“任务文件”下载。新 Worker 完成的报告自动导出；已有报告点击“准备任务文件”按需导出，不自动批量重跑历史任务。

接口：

- `GET /api/executions/run:<UUID>`：包含 workspace 状态、文件元数据，不装载文件正文。
- `POST /api/executions/run:<UUID>/workspace`：为已有完成/暂停报告排队导出；同一版本已就绪或处理中时幂等返回。未完成任务不能导出为最终报告。
- `GET /api/executions/run:<UUID>/workspace/files/<UUID>`：所属用户下载。

当前 Skill 聊天、模拟面试录音和评测不进入此文件工作区，继续使用各自原有存储。

## 验证

后端隔离 PostgreSQL schema 测试覆盖幂等领取、并发、版本与租约失效、来源变化、原子替换、失败重试上限、级联删除、归属和下载响应头。真实 Docker 测试覆盖固定容器参数、实际写文件、发布持久化、重启不重复导出及容器删除。前端测试覆盖下载、导出入口、旧版标记与导出结束后停止轮询。测试不调用真实大模型。

```bash
cd backend
RUN_WORKSPACE_DOCKER_TEST=1 python -m pytest tests/test_task_workspace.py tests/test_workspace_docker.py tests/test_task_worker.py tests/test_executions.py -q
```
