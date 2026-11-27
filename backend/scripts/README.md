# 保留的运行和维护脚本

这些脚本用于启动、管理和评测，不是 AI 专用文件。日常从项目根目录运行
`./start.sh`，会自动调用所需的部署脚本和文档 Worker。

| 文件 | 用途 |
| --- | --- |
| `document_worker.py` | 消费 RabbitMQ 的解析和索引队列，上传处理必需 |
| `task_worker.py` | 独立执行岗位匹配、审核后继续、题库和学习计划；复用 PostgreSQL 节点检查点 |
| `setup_redis.py` | 一键启动时准备 Redis 配置 |
| `setup_rabbitmq.py` | 一键启动时准备 RabbitMQ 配置 |
| `manage_security.py` | 初始化管理员和账号安全管理 |
| `batch_upload_knowledge.py` | 管理员批量上传指定目录的 Markdown |
| `reindex_local_documents.py` | 从 PostgreSQL 分块重建新的 Milvus 索引；默认仅预检 |
| `model_cache_stats.py` | 查看模型 Token、缓存命中和响应耗时统计 |
| `run_ragas_document.py` | 对已入库文档进行可恢复的 RAGAS 评测 |
| `local_reranker.py` | 复用 Ollama 已下载的 Qwen GGUF，启动本机 llama.cpp 重排服务 |
| `benchmark_local_rerankers.py` | 使用相同候选和参考标签对比 Qwen/BGE 延迟、内存和排序指标，不调用云端 |
| `benchmark_qwen_microbatch.py` | 独立端口按 512→1024→1024→512 顺序对比 Qwen 微批，保持正式配置不变 |
| `benchmark_embedding_batches.py` | 从公共资料抽样，对比 Embedding 批大小 4/8/16 的吞吐量、内存和向量/检索一致性 |
| `benchmark_context_projection.py` | 只读对照完整 JSON 与命中上下文投影的返回数据量和数据库耗时，不调用模型 |
| `benchmark_document_projection.py` | 只读对照完整解析结果、完整分块和正文投影的数据量，核对正文顺序 |
| `calibrate_chat_relevance.py` | 仅调用本机 Qwen 重排，核对公共参考原文并做受控正负例的阈值校准/留出检查；不调用云端、不自动修改配置 |
| `benchmark_bm25_postings.py` | 用公共语料和 20 个开发问题对照 BM25 扫描与倒排实现，核对结果并测 CPU 耗时与辅助容器大小 |
| `benchmark_milvus_layouts.py` | 历史三容器/单容器对比实验；需要原三容器，当前已迁移，日常无需运行 |

2026-11-03 已移除代码单元测试、一次性迁移、旧版语料替换、设备测速和冒烟脚本。
CI 保留语法、静态检查与小程序类型检查；RAGAS 功能、配置和数据集保留。
RAGAS 及索引重建仍可能调用真实模型，产生服务商费用。

## 本地检索模型

在 `backend/.env` 配置 `EMBEDDING_PROVIDER=ollama`、`RERANKER_PROVIDER=qwen`。
当前本机使用 `qwen3-embedding:0.6b` 与
`pdurugyan/qwen3-reranker-0.6b-q8_0:latest`，复用 `~/.ollama/models` 的权重。
Qwen GGUF 通过 `brew install llama.cpp` 安装的运行时提供 `/rerank`，
不是把 Ollama 的普通向量输出当重排分数。运行项目根目录 `./start.sh` 会管理这些服务。
手工启动后端时，另开终端执行 `python scripts/local_reranker.py`。
服务仅监听 `127.0.0.1:8091`，内部密钥自动保存在 `deploy/.local/qwen_reranker.key`，不传前端。

更换 Embedding 模型必须重新生成文档向量。停止后端和文档 Worker 后，从 backend 目录运行：

```bash
python scripts/reindex_local_documents.py --embedding-provider ollama
python scripts/reindex_local_documents.py --embedding-provider ollama --execute --activate
```

会先写新的 Milvus Collection，校验数量后切换 `.env` 和数据库索引签名；旧索引保留。
回退元数据位于 `backend/.local/embedding_migrations/`。
本地 Embedding 不调用百炼、不扣 Token 积分；聊天和 OCR 仍由各自配置决定。
切回 BGE 只需 `RERANKER_PROVIDER=bge` 并重启后端，不需要重新 Embedding。

本地 Embedding 的 HTTP 连接池按进程/事件循环复用，最多 16 条连接、8 条空闲连接，
空闲 HTTP 连接 60 秒后过期（与模型驻留时间是不同设置）。
模型驻留由 `.env` 的 `LOCAL_EMBED_KEEP_ALIVE=15m` 控制，支持 `5m`、`30m`、`1h` 等时长，
`0` 表示调用完成后卸载。每次真实 Embedding 请求会刷新驻留时间；缓存命中不会发送请求或续期。
仍按需加载模型，不增加启动预热或定时调用；Ollama 内存不足时可能提前卸载。
缓存全部命中时不创建客户端；同一进程内，同模型、同维度、同文本的并发未命中请求共享计算，
部分重叠的批次也只计算缺失文本。取消一个等待者不取消其他等待者使用的计算，
共享计算受 LOCAL_MODEL_TIMEOUT 总时限约束，失败会清理占位，后续请求可重试。
后端、文档 Worker、评测与重建 CLI 退出时会取消未完成计算并关闭连接池。
不同后端/Worker 进程各自维护连接池和进行中的任务表，已完成向量通过 Redis 共享；
此处没有跨进程的分布式锁，同一文本在不同进程同时首次未命中时仍可能各算一次。

2026-11-04 实测结果位于 `backend/evaluation_reports/local_models/`。
20 道不同参考段落的课件题，每题同样的 1 个参考正例 + 4 个干扰段落：
Qwen 平均 0.728 秒，BGE（MPS/FP16）平均 0.509 秒；两者 Hit@1 为 19/20、MRR@5 为 0.975。
Qwen 调用进程与服务的 macOS 峰值物理占用分别为 47 MB、552 MB，合计约 599 MB；
BGE 所在进程峰值物理占用为 2851 MB（含 Python/PyTorch/MPS，不等于纯权重大小）。
两个模型分开运行，另一模型先卸载，计时前都完成一轮推理；Qwen 服务冷加载时间未计入。
BGE 使用 256 Token 窗口，Qwen 使用 800 字符窗口，各自重叠切窗并保留最大分数，
因此这些是当前部署配置的对比，不是完全相同 Token 预算下的模型架构对比。
这不是完整 RAGAS 或全库准确率评测；参考标签不是穷尽的人工相关性标注。
Qwen 与 BGE 的分数不可直接横比，也不能当正确概率；聊天引用阈值需用领域数据进一步校准。

微批对比：先确保没有其他重排服务驻留，然后从 backend 目录执行
`python scripts/benchmark_qwen_microbatch.py --cases 20`。
结果写入 `evaluation_reports/qwen_microbatch/`；每个配置 20 题、每题 5 个相同候选、两轮，
平均耗时 512 为 0.759 秒、1024 为 0.744 秒；服务峰值物理内存分别为 544～550 MB 和 551～552 MB。
完整排序一致率 100%，Hit@1 都为 95%，MRR@5 都为 0.975；最大评分差约 0.000522。
平均只减少约 16 毫秒（2%），本次实验保留正式服务原来的 512。
运行时会将 rank 服务的逻辑批大小自动收紧至微批，因此实际比较的是 512/512 与 1024/1024。

Embedding 批大小实验：从 backend 目录执行
`python scripts/benchmark_embedding_batches.py --samples 96`。
从公共资料按长度分布选 96 个不同分块，按 4→8→16→16→8→4 测试，禁用向量缓存，
每轮先用完整样本预热；各轮间卸载模型，使用独立运行进程的峰值物理内存。
不修改 `.env`、文档、索引或缓存，结果保存于 `evaluation_reports/embedding_batches/`。
2026-11-04 的整批平均耗时分别为 22.75 / 22.39 / 22.03 秒，模型运行进程峰值为
552 / 552 / 553 MB；归一化向量最大差为 0，10 个问题的 Top10 排序一致。
现有上游每次最多传 10 个分块，因此另测了该调用方式，平均为 31.31 / 22.78 / 19.76 秒。
测试期间后台虚拟机、IDE 和浏览器负载较高，尤其批大小 4 的这一场景两轮为 38.43 与 24.19 秒，
不应将这种波动解读为批大小带来的稳定提速。本次保留正式配置 LOCAL_EMBED_BATCH_SIZE=4。
检索一致性评估不等于有标准答案的召回率评测；该批大小主要影响批量入库，不改变单问题的输入条数。

Milvus 已于 2026-11-04 切换到单容器 `career-milvus`，一键启动/停止脚本同步更新。
正式数据卷为 `career_milvus_embedded_data`，接口仍是 19530；无需重新 Embedding。
迁移备份与验证记录保存在 `deploy/.local/milvus_migration/20261104_single/`。
原三容器与 benchmark 容器已删除，旧正式数据卷保留用于回退。

以下是迁移前的历史实验说明（依赖现已移除的原三容器，日常不运行）：
Milvus 部署对比：先停止后端和 Worker，从 backend 目录执行
`python scripts/benchmark_milvus_layouts.py`。实验会顺序启停现有 Milvus 三件套和独立克隆，
结束后全部停止，保留原数据卷和配置；复用已验证克隆时加 `--reuse-clone`。
克隆名称为 `career-milvus-embedded-benchmark`，仅绑定回环端口 19531/9092，使用新数据卷、
同一 Milvus v2.5.14 镜像、内嵌 etcd、本地存储和 RocksMQ。
运行时将数据导出及报告写入 `deploy/.local/milvus_ab/comparison_20261104/`（含私有分块，目录限制当前账号访问）；历史实验临时产物已清理，正式迁移备份仍在 `deploy/.local/milvus_migration/20261104_single/`。
2026-11-04 复测：347 份文档、2740 个 1024 维向量，完整数据/向量校验和相同。
三容器加载集合后的空闲工作内存中位数为 649.33 MiB，单容器为 392.40 MiB；
检索期间采样峰值分别为 670.50 / 397.20 MiB。20 组带 owner_id 过滤的向量查询 Top5 顺序一致。
使用 Docker stats 排除 inactive file cache 的统计口径，不代表 macOS 整个虚拟机的物理内存，
也不包含导入、建索引或启动峰值。仅加载当前集合，历史集合按原先请求的加载状态恢复。
