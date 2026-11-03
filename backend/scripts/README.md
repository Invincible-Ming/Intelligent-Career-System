# 保留的运行和维护脚本

这些脚本用于启动、管理和评测，不是 AI 专用文件。日常从项目根目录运行
`./start.sh`，会自动调用所需的部署脚本和文档 Worker。

| 文件 | 用途 |
| --- | --- |
| `document_worker.py` | 消费 RabbitMQ 的解析和索引队列，上传处理必需 |
| `setup_redis.py` | 一键启动时准备 Redis 配置 |
| `setup_rabbitmq.py` | 一键启动时准备 RabbitMQ 配置 |
| `manage_security.py` | 初始化管理员和账号安全管理 |
| `batch_upload_knowledge.py` | 管理员批量上传指定目录的 Markdown |
| `reindex_local_documents.py` | 从 PostgreSQL 分块重建新的 Milvus 索引；默认仅预检 |
| `model_cache_stats.py` | 查看模型 Token、缓存命中和响应耗时统计 |
| `run_ragas_document.py` | 对已入库文档进行可恢复的 RAGAS 评测 |

2026-11-03 已移除代码单元测试、一次性迁移、旧版语料替换、设备测速和冒烟脚本。
CI 保留语法、静态检查与小程序类型检查；RAGAS 功能、配置和数据集保留。
RAGAS 及索引重建仍可能调用真实模型，产生服务商费用。
