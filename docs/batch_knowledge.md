# 批量上传公共知识资料

管理员在 Web「资料库 → 添加资料 → 批量上传公共资料」选择多份文件。
每篇最多 10 MiB，每批最多 200 篇、文件合计最多 100 MiB；普通单文件上传仍默认私有。

接口 `POST /api/documents/batch-upload` 使用 Bearer 登录凭证，要求管理员权限、Milvus 模式和文档队列开启。
multipart 表单重复使用 `files` 字段；`publish_when_ready=true` 表示索引就绪后发布，false 仅上传私有资料。
支持 Markdown、TXT、PDF、DOCX、XLSX。服务端先检查整批文件，再逐篇持久化，HTTP 202 返回：

```json
{"total":200,"accepted":200,"failed":0,"total_bytes":206968,"items":[{"filename":"example.md","document":{"id":"...","publication_requested":true,"visibility":"private"},"deduplicated":false,"error":null}]}
```

`accepted` 是已接收数量，不代表已经完成索引。解析、分块、索引使用已有 RabbitMQ 队列；索引成功后再次校验发布管理员身份，在同一数据库事务中公开文档。失败资料不公开。
可通过 `GET /api/documents/status?document_ids=...` 查询状态（每次最多 100 个 ID）。管理员取消发布会清除待发布意图，迟到的 Worker 不会重新公开。

整批文件格式/大小校验失败不创建文档。接收中的单篇失败会返回该项错误，其余文件继续；重新提交复用已有待处理或就绪文档。同一个请求不是跨全部文件的原子事务；客户端超时后应重试并检查返回结果。

从项目根目录执行（密码交互输入，不进入命令行历史）：

```bash
python backend/scripts/batch_upload_knowledge.py /你的资料目录 --username career_admin --wait
```

默认结果保存在 `/tmp/knowledge_batch_manifest.json`，包含文档 ID，不含登录凭证。`--credentials-file` 可读取本机受保护的登录 JSON（username/password），不要上传或提交此文件。

配置项 `DOCUMENT_BATCH_MAX_FILES`、`DOCUMENT_BATCH_FILE_MAX_MB`、`DOCUMENT_BATCH_TOTAL_MAX_MB` 可降低限制，上限分别为 200、10、100。管理员文件总量由 `ADMIN_MAX_DOCUMENTS` 控制，默认 1000；普通用户仍由 `MAX_DOCUMENTS_PER_USER` 控制，默认 200。超过 200 篇分批提交，可用 `--exclude-name 00-事实库.md` 跳过说明文件。网关 `/mini-api/documents/batch-upload` 仅放宽该路径至 101 MiB（含 multipart 开销），仍由服务端鉴权；其他路径的请求体限制保持原样。

## 当前公共资料

2026-11-03 已完成 340 篇公共资料、2710 个分块的替换，旧 300 篇记录、原文件和向量已清理。
本次一次性替换脚本及本地 `knowledge_packs` 副本已移除。在线原文件仍在 MinIO，
解析正文与分块在 PostgreSQL，向量在 Milvus；日常检索、下载与索引重建不依赖本地副本。

后续新资料使用 Web 批量上传入口，或对指定资料目录运行上述批量脚本。
不要将 questions、QC 报告或目录说明作为知识正文上传。
`knowledge_packs_drafts` 保留正文编辑稿与开发检查题，检查题不等于独立评测集。
