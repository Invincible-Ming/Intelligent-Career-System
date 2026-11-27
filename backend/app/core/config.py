"""
应用配置。

从 backend/.env 读取 PostgreSQL、百炼、Milvus 和 MinIO 配置。
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """项目统一配置。

    配置唯一来源是 backend/.env（加上代码默认值）。
    刻意排除了操作系统环境变量来源：启动终端 export 的旧值（如失效的
    DASHSCOPE_API_KEY、代理地址）不应覆盖 .env，否则行为随启动环境漂移。
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
            cls,
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
    ):
        # 去掉 env_settings：不读取操作系统环境变量，只认 .env 文件。
        return (init_settings, dotenv_settings, file_secret_settings)

    # FastAPI
    APP_NAME: str = "智能求职 Multi-Agent 系统"
    APP_HOST: str = "0.0.0.0"  # noqa: S104 -- 容器需监听所有接口，端口暴露由部署控制
    APP_PORT: int = 8000
    DEBUG: bool = True
    API_PREFIX: str = "/api"

    # Local speech runs in its own Python process and reuses downloaded MLX weights.
    ASR_PYTHON: str = str(Path(__file__).resolve().parents[3] / "deploy/.local/asr/venv/bin/python")
    ASR_MODEL_PATH: str = str(Path.home() / ".lmstudio/models/mlx-community/Qwen3-ASR-0.6B-8bit")
    ASR_MAX_UPLOAD_MB: int = Field(default=8, ge=1, le=20)
    ASR_MAX_AUDIO_SECONDS: int = Field(default=120, ge=5, le=300)
    ASR_TIMEOUT: float = Field(default=90, ge=10, le=300)
    ASR_RESIDENT_ENABLED: bool = True
    ASR_WORKER_SOCKET: str = str(Path(__file__).resolve().parents[3] / 'deploy/.local/asr-worker.sock')
    ASR_RESIDENT_IDLE_SECONDS: int = Field(default=300, ge=30, le=900)
    ASR_RESIDENT_LOAD_TIMEOUT: float = Field(default=60, ge=10, le=180)
    ASR_PRELOAD_AFTER_TTS: bool = True
    ASR_LIVE_ENABLED: bool = True
    ASR_LIVE_PACKET_MS: int = Field(default=300, ge=100, le=1000)
    ASR_LIVE_WINDOW_SECONDS: float = Field(default=8, ge=3, le=15)
    ASR_LIVE_MIN_AUDIO_SECONDS: float = Field(default=1.2, ge=.6, le=3)
    ASR_LIVE_DECODE_TIMEOUT: float = Field(default=15, ge=3, le=30)
    ASR_LIVE_MAX_SESSIONS: int = Field(default=4, ge=1, le=16)
    MOCK_INTERVIEW_TIMEOUT: float = Field(default=150, ge=30, le=600)

    # 日志：text 便于人读，json 便于采集；级别过低会丢掉慢请求诊断信息。
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool = False
    LOG_ACCESS_ENABLED: bool = True

    # 身份与资源预算，由后端强制执行。
    AUTH_REGISTRATION_ENABLED: bool = True
    AUTH_REGISTRATIONS_PER_IP_DAY: int = Field(default=5, ge=1, le=10000)
    AUTH_REGISTRATIONS_PER_DAY: int = Field(default=100, ge=1, le=100000)
    # Safety ceilings in application points, not provider currency. Offline
    # maintenance without billing_scope remains explicitly outside this budget.
    CREDITS_INITIAL_GLOBAL_DAILY_POINTS: int = Field(default=10000, ge=0)
    CREDITS_GLOBAL_DAILY_SPEND_POINTS: int = Field(default=1000, ge=1)
    AUTH_SESSION_HOURS: int = 12
    AUTH_COOKIE_NAME: str = "career_session"
    AUTH_COOKIE_SECURE: bool = False  # HTTPS 请求自动启用；反向代理部署时显式设为 True。
    CREDITS_INITIAL_POINTS: int = Field(default=100, ge=0, le=1000000)
    CREDITS_DAILY_CHECKIN_POINTS: int = Field(default=10, ge=0, le=1000000)
    # 1000 单位 = 1 积分；默认每 Token 扣 1 单位，避免逐次向上取整多扣分。
    CREDITS_UNITS_PER_TOKEN: int = Field(default=1, ge=1, le=1000000)
    # 积分结算（含钱包行锁）的独立预算：超时保留 pending 记录，由过期回收补偿，
    # 既不能让请求无限等待，也不能把失败当成功扣费。
    CREDIT_SETTLE_TIMEOUT: float = Field(default=15.0, gt=0, le=120)
    API_REQUESTS_PER_MINUTE: int = 120
    AUTH_REQUESTS_PER_MINUTE: int = 30
    GENERATION_REQUESTS_PER_MINUTE: int = 10
    GENERATION_REQUESTS_PER_DAY: int = 200
    GLOBAL_GENERATION_REQUESTS_PER_DAY: int = 1000
    MAX_CONCURRENT_OPERATIONS: int = 2
    # Shared by all backend workers; independent from each user's operation limit.
    MOBILE_JOB_MAX_WORKERS: int = Field(default=16, ge=1, le=128)
    TASK_WORKER_CONCURRENCY: int = Field(default=4, ge=1, le=32)
    TASK_MAX_OUTSTANDING: int = Field(default=128, ge=1, le=10000)
    TASK_MAX_OUTSTANDING_PER_USER: int = Field(default=8, ge=1, le=1000)
    TASK_WORKER_POLL_SECONDS: float = Field(default=2, ge=.2, le=30)
    TASK_RECOVERY_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=10)
    CHAT_MAX_CONCURRENT_GENERATIONS: int = Field(default=16, ge=1, le=128)
    CHAT_LEASE_SECONDS: float = Field(default=60.0, ge=6, le=300)
    CHAT_MAX_INPUT_CHARS: int = 4000
    CHAT_CONTEXT_BUDGET: int = 18000
    CHAT_HISTORY_MESSAGES: int = 40
    CHAT_SUMMARY_TRIGGER_MESSAGES: int = 24
    CHAT_SUMMARY_TRIGGER_BYTES: int = 10000
    CHAT_SUMMARY_KEEP_MESSAGES: int = 8
    CHAT_SUMMARY_MAX_OUTPUT_TOKENS: int = 800
    CHAT_INTENT_LLM_ENABLED: bool = True
    CHAT_INTENT_MODEL: str = ""  # 空值复用对话模型；只对规则无法判断的请求调用。
    CHAT_INTENT_TIMEOUT: float = Field(default=3.0, gt=0, le=15)
    CHAT_INTENT_PROVIDER: Literal["bailian", "bocha_jev"] = "bailian"
    BOCHA_JEV_API_KEY: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("BOCHA_JEV_API_KEY", "MCP_SEARCH_API_KEY"),
    )
    CHAT_MAX_OUTPUT_TOKENS: int = 8192
    SKILL_ACCEPTANCE_ENABLED: bool = True
    SKILL_ACCEPTANCE_TIMEOUT: float = Field(default=25, ge=2, le=45)
    SKILL_ACCEPTANCE_MAX_OUTPUT_TOKENS: int = Field(default=1800, ge=512, le=4096)
    CHAT_WEB_SEARCH_PROVIDER: Literal['bailian', 'mcp'] = 'bailian'
    # 对话前确定性检索：只注入分数达标的片段，降低对模型自觉调用工具的依赖。
    CHAT_PREFETCH_ENABLED: bool = True
    CHAT_PREFETCH_TOP_K: int = Field(default=4, ge=1, le=8)
    CHAT_PREFETCH_MIN_SCORE: float = Field(default=0.01, ge=0.0, le=1.0)
    CHAT_PREFETCH_KEEP_RATIO: float = Field(default=0.15, ge=0.0, le=1.0)
    CHAT_WEB_SEARCH_MAX_OUTPUT_TOKENS: int = Field(default=768, ge=128, le=2048)
    # Native search adds provider-side context, beyond the user's short query.
    CHAT_WEB_SEARCH_INPUT_RESERVE: int = Field(default=8192, ge=1024, le=64000)
    MODEL_MAX_OUTPUT_TOKENS: int = 8192
    MODEL_INPUT_BUDGET: int = 200000
    MAX_MODEL_CALLS_PER_OPERATION: int = 24
    CHAT_TOTAL_TIMEOUT: float = 120.0
    ANALYSIS_TOTAL_TIMEOUT: float = 180.0
    PLAN_TOTAL_TIMEOUT: float = Field(default=420.0, gt=0, le=1200)
    PLAN_MODEL_TIMEOUT: float = Field(default=180.0, gt=0, le=600)
    PLAN_MODEL_MAX_RETRIES: int = Field(default=1, ge=0, le=1)
    INTERVIEW_MODEL_MAX_OUTPUT_TOKENS: int = Field(default=12288, gt=0, le=32768)
    PLAN_REASONING_EFFORT: Literal["none", "low", "medium", "xhigh"] = "none"
    PLAN_ENABLE_THINKING: bool = False
    MATCH_TOTAL_TIMEOUT: float = 600.0
    MATCH_MODEL_TIMEOUT: float = 120.0
    MATCH_REPORT_TIMEOUT: float = 75.0
    MATCH_VERIFY_TIMEOUT: float = 60.0
    MATCH_VERIFY_MAX_ROUNDS: int = 2
    MATCH_VERIFY_MAX_OUTPUT_TOKENS: int = 3072
    EVALUATION_METRIC_MAX_CALLS: int = 16
    EVALUATION_METRIC_MAX_OUTPUT_TOKENS: int = 8192
    # 指标请求只对临时网络/上游故障重试；每次尝试仍占用上面的调用预算。
    EVALUATION_METRIC_MAX_RETRIES: int = Field(default=1, ge=0, le=2)
    MATCH_REASONING_EFFORT: Literal["none", "low", "medium", "xhigh"] = "none"
    MATCH_ENABLE_THINKING: bool = False
    # GLM-5.3 always thinks and uses a different effort vocabulary from Qwen.
    GLM_MATCH_REASONING_EFFORT: Literal["low", "high", "max"] = "low"
    ANALYSIS_CACHE_ENABLED: bool = True
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    ANALYSIS_CACHE_TTL: int = 86400
    # Redis 读写与建连超时（秒），需按部署网络延迟调整。
    REDIS_SOCKET_TIMEOUT: float = 0.2
    # 三个缓存服务共享的进程内连接池容量；池满时报错，不排队等待。
    REDIS_POOL_MAX_CONNECTIONS: int = 32
    # Embedding 向量缓存：同一文本在 TTL 内只调用一次模型。
    EMBED_CACHE_ENABLED: bool = True
    EMBED_CACHE_TTL: int = 604800  # 7 天
    # 评测实验状态：Redis 共享以便多 worker 一致、重启后仍可查。
    EVALUATION_STORE_REDIS_ENABLED: bool = True
    UPLOAD_TOTAL_TIMEOUT: float = 120.0
    API_TOTAL_TIMEOUT: float = 30.0
    JSON_BODY_MAX_BYTES: int = 160000
    MAX_DOCUMENTS_PER_USER: int = 200
    MAX_CHUNKS_PER_DOCUMENT: int = 256
    MAX_DOCUMENT_TEXT_CHARS: int = 30000
    MAX_PARSED_DOCUMENT_CHARS: int = 200000
    SANDBOX_DOCUMENTS_ENABLED: bool = True
    SANDBOX_MAX_CONCURRENT: int = Field(default=8, ge=1, le=64)
    SANDBOX_MAX_CONCURRENT_PER_USER: int = Field(default=2, ge=1, le=64)
    SANDBOX_MAX_WAITERS: int = Field(default=64, ge=1, le=1024)
    SANDBOX_MAX_WAITERS_PER_USER: int = Field(default=8, ge=1, le=128)
    SANDBOX_QUEUE_SECONDS: float = Field(default=15, gt=0, le=120)
    TASK_WORKSPACE_ENABLED: bool = True
    WORKSPACE_EXPORT_TIMEOUT: float = Field(default=20, ge=3, le=45)
    SANDBOX_RUNNER_SOCKET: str = str(Path(__file__).resolve().parents[3] / "deploy/.local/sandbox.sock")

    # PostgreSQL
    DATABASE_AUTO_MIGRATE: bool = False  # Only the separate administrative migration process enables DDL.
    DATABASE_URL: str = (
        "postgresql+asyncpg://career_app:REPLACE_WITH_RANDOM_PASSWORD"
        "@127.0.0.1:5432/career_db"
    )

    # 阿里云百炼
    DASHSCOPE_API_KEY: str = ""

    # 聊天模型继续使用百炼 OpenAI 兼容接口。
    BAILIAN_BASE_URL: str = (
        "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    BAILIAN_CHAT_MODEL: str = "deepseek-v4.1-flash"
    BAILIAN_SUMMARY_MODEL: str = "deepseek-v4.1-flash"
    BAILIAN_EXPLICIT_CACHE_ENABLED: bool = True
    BAILIAN_EXPLICIT_CACHE_MODELS: str = "qwen3.8-flash,qwen3.7-flash,qwen-flash,qwen-plus"
    # Character heuristic; provider's >=1024-token requirement remains authoritative.
    BAILIAN_CACHE_MIN_PREFIX_CHARS: int = Field(default=8192, ge=1024, le=200000)

    # 文档解析 OCR 使用的视觉模型；qwen-vl-ocr 系列为文档文字提取专精。
    BAILIAN_OCR_MODEL: str = "qwen-vl-ocr-2025-11-20"

    # OCR 可独立使用小米，不复用百炼凭证；旧部署默认继续使用百炼。
    OCR_PROVIDER: Literal["bailian", "mimo", "openai", "local"] = "bailian"
    MIMO_API_KEY: str = Field(default="", repr=False)
    MIMO_BASE_URL: str = "https://api.xiaomimimo.com/v1"
    MIMO_OCR_MODEL: str = "mimo-v2.6-flash"
    # Any OpenAI-compatible OCR endpoint: LM Studio, Ollama, vLLM, etc.
    # OCR_API_KEY may stay empty for local servers that do not authenticate.
    OCR_BASE_URL: str = "http://127.0.0.1:1234/v1"
    OCR_MODEL: str = ""
    OCR_API_KEY: str = Field(default="", repr=False)
    # Dedicated OCR models often expect a bare trigger word instead of the
    # detailed natural-language prompt used by hosted chat models.
    # Empty means: use "OCR" for the openai provider, OCR_PROMPT otherwise.
    OCR_PROMPT_OVERRIDE: str = ""
    # local = short-lived mlx-vlm subprocess (same pattern as ASR/TTS), no
    # resident server and no port. Shares the speech venv so there is only one
    # MLX environment to keep up to date.
    OCR_PYTHON: str = str(
        Path(__file__).resolve().parents[3] / "deploy/.local/asr/venv/bin/python"
    )
    OCR_MODEL_PATH: str = ""
    OCR_TIMEOUT: float = Field(default=180, ge=10, le=600)
    # Resident broker (deploy/ocr/worker_server.py) keeps the MLX child warm so
    # a page costs inference only. Falls back to the subprocess path when the
    # socket is absent.
    OCR_RESIDENT_ENABLED: bool = True
    OCR_WORKER_SOCKET: str = str(
        Path(__file__).resolve().parents[3] / "deploy/.local/ocr-worker.sock"
    )
    OCR_RESIDENT_IDLE_SECONDS: int = Field(default=300, ge=30, le=900)
    OCR_RESIDENT_LOAD_TIMEOUT: float = Field(default=120, ge=10, le=300)
    OCR_MAX_IMAGE_MB: int = Field(default=8, ge=1, le=50)
    # Warm the resident model when a PDF starts parsing, so the first scanned
    # page does not pay the load cost. Turn off to avoid loading it for
    # text-layer PDFs that never need OCR.
    OCR_PRELOAD_ON_PARSE: bool = True

    # 语音面试官朗读。qwen = 本机 MLX 模型（离线、跨设备音色一致但慢）；
    # mimo = 云端 mimo-v2.5-tts；local = 不调用服务端，回退浏览器 speechSynthesis。
    # 整段文本一次合成，韵律与段落停顿由模型自己处理，服务端不拼接静音。
    TTS_PROVIDER: Literal["qwen", "mimo", "local"] = "qwen"
    # 能力票据的 HMAC 密钥。留空时依次回退 MIMO_API_KEY、DATABASE_URL，
    # 因此纯本地离线部署不需要额外配置密钥。
    TTS_TICKET_SECRET: str = Field(default="", repr=False)
    TTS_TICKET_TTL: int = Field(default=3600, ge=60, le=86400)
    TTS_REQUESTS_PER_MINUTE: int = Field(default=60, ge=1, le=600)
    TTS_REQUESTS_PER_DAY: int = Field(default=1000, ge=1, le=100000)
    TTS_MAX_CONCURRENT_REQUESTS: int = Field(default=4, ge=1, le=32)

    # Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit（MLX）。完整模型需要两组文件：
    # 根目录 model.safetensors + speech_tokenizer/ 子目录；LM Studio 只下前者。
    # 预设音色默认使用分段解码、FP16 解码器且不加载克隆用编码器；与 ASR 共用租约。
    QWEN_TTS_PYTHON: str = str(Path(__file__).resolve().parents[3] / "deploy/.local/asr/venv/bin/python")
    QWEN_TTS_MODEL_PATH: str = str(
        Path.home() / ".lmstudio/models/mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit")
    QWEN_TTS_VOICE: str = "uncle_fu"  # 默认值；前端音色选择器按会话覆盖
    QWEN_TTS_INSTRUCTION: str = "语气平和稳定，吐字清晰干脆，句间衔接紧凑流畅。"
    QWEN_TTS_LANG_CODE: str = "auto"  # 原生中英混合；仅纯中文时也会保持中文音色，避免把英文技术词硬按中文拼音念歪
    QWEN_TTS_MAX_CHARS: int = Field(default=600, ge=50, le=2000)
    QWEN_TTS_TIMEOUT: float = Field(default=300, ge=30, le=600)
    QWEN_TTS_LOW_MEMORY: bool = True
    QWEN_TTS_STREAMING_INTERVAL: float = Field(default=.48, ge=.32, le=2.0)
    # 试听音频落盘缓存：内存缓存重启即失，落盘后每个音色只需冷启动一次。
    TTS_CACHE_DIR: str = str(Path(__file__).resolve().parents[3] / "deploy/.local/cache/tts")
    # 常驻语音合成进程：模型只加载一次，像 ASR 一样走 unix socket。
    TTS_RESIDENT_ENABLED: bool = True
    TTS_WORKER_SOCKET: str = str(Path(__file__).resolve().parents[3] / "deploy/.local/tts-worker.sock")
    TTS_RESIDENT_IDLE_SECONDS: int = Field(default=7200, ge=60, le=86400)
    TTS_RESIDENT_TIMEOUT: float = Field(default=180, ge=10, le=600)

    # 云端朗读。MIMO_TTS_MODEL 留空时 TTS_PROVIDER=mimo 会自动降级到浏览器本机语音，
    # 不影响同一把密钥的文档 OCR 与 RAGAS 评测。
    MIMO_TTS_MODEL: str = "mimo-v2.5-tts"
    MIMO_TTS_VOICE: str = "冰糖"  # 默认值；前端音色选择器按会话覆盖
    MIMO_TTS_INSTRUCTION: str = (
        "用专业、自然、沉稳的中文面试官语气朗读，语速适中，吐字清楚。"
        "文本中的换行表示段落切换，段落之间自然停顿约半秒；不要读出换行或括号里的提示。")
    MIMO_TTS_MAX_CHARS: int = Field(default=2000, ge=100, le=8000)
    MIMO_TTS_TIMEOUT: float = Field(default=60.0, ge=10, le=180)

    # RAGAS 的回答、反思和指标评判可独立切换，不影响业务聊天与 Embedding。
    EVALUATION_LLM_PROVIDER: Literal["bailian", "mimo"] = "bailian"
    # 留空时，百炼使用 BAILIAN_CHAT_MODEL，小米使用 mimo-v2.6-flash。
    EVALUATION_LLM_MODEL: str = ""
    EVALUATION_LLM_REQUEST_TIMEOUT: float = Field(default=180.0, ge=1, le=300)
    EVALUATION_LLM_MAX_RETRIES: int = Field(default=1, ge=0, le=2)

    # Embedding 使用 DashScope SDK。
    # 可选：qwen3.7-text-embedding（256~2560 维）
    #       qwen3.7-text-embedding-flash（256~1024 维，成本与吞吐更优，默认 1024）
    # 换模型后维度必须与 Milvus Collection 的 dim 一致，否则需要重建 Collection。
    BAILIAN_EMBEDDING_MODEL: str = "qwen3.7-text-embedding"
    EMBEDDING_DIMENSION: int = 1024
    EMBEDDING_PROVIDER: Literal['bailian', 'ollama'] = 'bailian'
    OLLAMA_BASE_URL: str = 'http://127.0.0.1:11434'
    OLLAMA_EMBEDDING_MODEL: str = 'qwen3-embedding:0.6b'
    LOCAL_MODEL_TIMEOUT: float = Field(default=120, gt=0, le=600)
    LOCAL_EMBED_BATCH_SIZE: int = Field(default=4, ge=1, le=32)
    LOCAL_EMBED_KEEP_ALIVE: str = Field(default='5m', pattern=r'^(?:0|[1-9]\d*(?:ms|s|m|h))$')
    LOCAL_INFERENCE_MAX_WAITERS: int = Field(default=16, ge=1, le=128)
    LOCAL_INFERENCE_QUEUE_TIMEOUT: float = Field(default=30, ge=1, le=120)
    LOCAL_INFERENCE_HANDOFF_TIMEOUT: float = Field(default=15, ge=1, le=60)
    LOCAL_INFERENCE_KEEP_RETRIEVAL_WARM: bool = False
    QWEN_RERANK_URL: str = 'http://127.0.0.1:8091'
    QWEN_RERANK_MODEL: str = 'pdurugyan/qwen3-reranker-0.6b-q8_0:latest'
    QWEN_RERANK_CHARS: int = Field(default=800, ge=128, le=4000)
    QWEN_RERANK_IDLE_SECONDS: int = Field(default=300, ge=1, le=3600)
    RERANK_CACHE_ENABLED: bool = True
    RERANK_CACHE_TTL: int = Field(default=3600, ge=1, le=86400)
    RERANK_CACHE_LOCAL_ENTRIES: int = Field(default=512, ge=1, le=4096)
    RERANK_CACHE_REVISION: str = '1'

    MODEL_TIMEOUT: float = 60.0
    MODEL_MAX_RETRIES: int = 2

    # Milvus
    MILVUS_URI: str = "http://localhost:19530"
    MILVUS_TOKEN: str = ""
    MILVUS_COLLECTION: str = "career_documents"

    # MinIO
    MINIO_ENDPOINT: str = "localhost:9000"
    MINIO_ACCESS_KEY: str = "career_minio"
    MINIO_SECRET_KEY: str = "career_minio_password"
    MINIO_SECURE: bool = False
    MINIO_BUCKET: str = "career-documents"

    # 文档处理
    MAX_UPLOAD_SIZE_MB: int = 20
    DOCUMENT_BATCH_MAX_FILES: int = Field(default=200, ge=1, le=200)
    DOCUMENT_BATCH_FILE_MAX_MB: int = Field(default=10, ge=1, le=10)
    DOCUMENT_BATCH_TOTAL_MAX_MB: int = Field(default=100, ge=1, le=100)
    ADMIN_MAX_DOCUMENTS: int = Field(default=1000, ge=200, le=10000)
    CHUNK_SIZE: int = 800
    CHUNK_OVERLAP: int = 100
    DOCUMENT_QUEUE_ENABLED: bool = True
    RABBITMQ_URL: str = ""
    DOCUMENT_QUEUE_NAME: str = "career.documents.v1"
    DOCUMENT_PARSE_CONCURRENCY: int = 2
    DOCUMENT_INDEX_CONCURRENCY: int = 2
    DOCUMENT_PARSE_MAX_ACTIVE: int = Field(default=4, ge=1, le=64)
    DOCUMENT_INDEX_MAX_ACTIVE: int = Field(default=4, ge=1, le=64)
    DOCUMENT_MAX_ACTIVE_PER_USER: int = Field(default=4, ge=1, le=64)
    DOCUMENT_JOB_MAX_ATTEMPTS: int = 3
    DOCUMENT_JOB_LEASE_SECONDS: float = 60.0
    DOCUMENT_JOB_POLL_SECONDS: float = 2.0
    DOCUMENT_JOB_REPUBLISH_SECONDS: float = 30.0
    DOCUMENT_JOB_RETRY_SECONDS: float = 5.0
    RESUME_CHUNK_SIZE: int = 600
    RESUME_CHUNK_OVERLAP: int = 60
    JD_CHUNK_SIZE: int = 600
    JD_CHUNK_OVERLAP: int = 60

    # 检索
    RETRIEVAL_TOP_K: int = 5
    HYBRID_RECALL_K: int = Field(default=20, ge=1, le=100)
    HYBRID_RRF_DENSE_WEIGHT: float = Field(default=1.0, ge=0, le=10, allow_inf_nan=False)
    HYBRID_RRF_BM25_WEIGHT: float = Field(default=1.0, ge=0, le=10, allow_inf_nan=False)
    HYBRID_OVERLAP_FILTER: bool = True
    HYBRID_OVERLAP_THRESHOLD: float = Field(default=0.9, ge=0.5, le=1.0)
    # 单次检索交给模型的正文总预算（字符）。命中条目按剩余预算均摊正文，
    # 超出部分截断并在元数据标注，避免 top_k × 单份上限一次性挤占上下文。
    KNOWLEDGE_TOTAL_CONTENT_CHARS: int = 12000

    # 知识检索统一使用本地 Milvus + BM25 混合检索
    KNOWLEDGE_PROVIDER: Literal["milvus"] = "milvus"
    KNOWLEDGE_INDEX_TIMEOUT: float = 300.0
    KNOWLEDGE_INDEX_MAX_CALLS: int = 200

    # MCP：仅允许经过加固的本地镜像；绝不回退到本机 npx。
    MCP_ENABLED: bool = True
    MCP_IMAGE: str = "career-mcp:1"
    MCP_SEARCH_SOCKET_VOLUME: str = "career-mcp-search-socket"
    # 百度地图 MCP（远程 Streamable HTTP，AK 在地址中携带）；留空则不加载
    BAIDU_MAP_MCP_URL: str = ""
    MCP_STARTUP_TIMEOUT: float = 30.0
    MCP_RESEARCH_TIMEOUT: float = 45.0
    MATCH_SEARCH_TIMEOUT: float = 20.0
    MCP_RESEARCH_MAX_STEPS: int = 6
    TOOL_MAX_ATTEMPTS: int = Field(default=12, ge=1, le=64)
    TOOL_WEB_MAX_ATTEMPTS: int = Field(default=4, ge=1, le=12)
    TOOL_CALL_TIMEOUT: float = Field(default=15, gt=0, le=60)
    TOOL_LOCAL_SEARCH_TIMEOUT: float = Field(default=45, gt=0, le=90)
    TOOL_RETRY_LIMIT: int = Field(default=1, ge=0, le=2)
    TOOL_RESULT_MAX_BYTES: int = Field(default=12000, ge=2048, le=32000)
    TOOL_OFFLOAD_INLINE_BYTES: int = Field(default=3600, ge=1024, le=12000)
    TOOL_OFFLOAD_SLICE_CHARS: int = Field(default=3600, ge=500, le=6000)
    RESEARCH_MAX_STEPS: int = Field(default=6, ge=3, le=10)
    SUBAGENT_MAX_TASKS: int = Field(default=3, ge=1, le=4)
    SUBAGENT_MAX_TOOL_STEPS: int = Field(default=4, ge=2, le=8)
    TASK_WORKSPACE_RICH_FORMATS: bool = True

    # BGE CrossEncoder 重排
    RERANKER_ENABLED: bool = True
    RERANKER_PROVIDER: Literal['bge', 'qwen'] = 'bge'
    RERANKER_PRELOAD_ON_STARTUP: bool = False
    RERANKER_STARTUP_TIMEOUT: float = Field(default=120.0, gt=0, le=900)
    RERANKER_MAX_WAITERS: int = Field(default=8, ge=0, le=64)
    RERANKER_QUEUE_TIMEOUT: float = Field(default=10.0, gt=0, le=60)
    RERANKER_MODEL: str = (
        "BAAI/bge-reranker-v2-m3"
    )
    RERANKER_DEVICE: str = "auto"
    RERANKER_DTYPE: Literal['float32', 'float16'] = 'float32'
    RERANKER_CANDIDATE_K: int = Field(default=20, ge=1, le=100)
    RERANKER_TOP_K: int = 5
    RERANKER_BATCH_SIZE: int = 1
    RERANKER_MAX_LENGTH: int = 256

    # Streamlit 跨域地址，多个地址使用英文逗号分隔。
    CORS_ORIGINS: str = (
        "http://localhost:8501,"
        "http://127.0.0.1:8501"
    )

    @model_validator(mode="after")
    def validate_settings(self) -> "Settings":
        """校验配置之间的约束。"""
        if (self.SANDBOX_MAX_CONCURRENT_PER_USER > self.SANDBOX_MAX_CONCURRENT
                or self.SANDBOX_MAX_WAITERS_PER_USER > self.SANDBOX_MAX_WAITERS
                or self.TASK_MAX_OUTSTANDING_PER_USER > self.TASK_MAX_OUTSTANDING):
            raise ValueError("单用户并发或排队上限不能超过全局上限")
        if (not 1 <= self.DOCUMENT_PARSE_CONCURRENCY <= 32 or not 1 <= self.DOCUMENT_INDEX_CONCURRENCY <= 32 or self.DOCUMENT_JOB_MAX_ATTEMPTS < 1
                or self.DOCUMENT_JOB_LEASE_SECONDS < 3 or self.DOCUMENT_JOB_POLL_SECONDS <= 0
                or self.DOCUMENT_JOB_REPUBLISH_SECONDS <= 0 or self.DOCUMENT_JOB_RETRY_SECONDS <= 0):
            raise ValueError("文档队列并发、租约、重试和轮询配置无效")

        if self.KNOWLEDGE_INDEX_TIMEOUT <= 0 or self.KNOWLEDGE_INDEX_MAX_CALLS < 1:
            raise ValueError("文件索引耗时和调用次数预算必须为正数")
        if not 1000 <= self.KNOWLEDGE_TOTAL_CONTENT_CHARS <= self.CHAT_CONTEXT_BUDGET:
            raise ValueError("检索正文总预算应在 1000 字符到聊天上下文预算之间")

        if not Path(self.SANDBOX_RUNNER_SOCKET).is_absolute():
            raise ValueError("SANDBOX_RUNNER_SOCKET 必须是绝对路径")

        if self.MCP_STARTUP_TIMEOUT <= 0 or self.MCP_RESEARCH_TIMEOUT <= 0 or self.MCP_RESEARCH_MAX_STEPS < 1:
            raise ValueError("MCP 超时和步骤限制必须为正数")

        limits = (self.AUTH_SESSION_HOURS, self.API_REQUESTS_PER_MINUTE, self.AUTH_REQUESTS_PER_MINUTE,
                  self.GENERATION_REQUESTS_PER_MINUTE, self.GENERATION_REQUESTS_PER_DAY,
                  self.GLOBAL_GENERATION_REQUESTS_PER_DAY, self.MAX_CONCURRENT_OPERATIONS,
                  self.CHAT_MAX_INPUT_CHARS, self.CHAT_CONTEXT_BUDGET, self.CHAT_HISTORY_MESSAGES,
                  self.CHAT_SUMMARY_TRIGGER_MESSAGES, self.CHAT_SUMMARY_TRIGGER_BYTES,
                  self.CHAT_SUMMARY_KEEP_MESSAGES, self.CHAT_SUMMARY_MAX_OUTPUT_TOKENS,
                  self.CHAT_MAX_OUTPUT_TOKENS, self.MODEL_MAX_OUTPUT_TOKENS, self.MODEL_INPUT_BUDGET,
                  self.MAX_MODEL_CALLS_PER_OPERATION, self.CHAT_TOTAL_TIMEOUT, self.ANALYSIS_TOTAL_TIMEOUT,
                  self.MATCH_TOTAL_TIMEOUT, self.MATCH_MODEL_TIMEOUT,
                  self.MATCH_REPORT_TIMEOUT, self.MATCH_VERIFY_TIMEOUT, self.MATCH_SEARCH_TIMEOUT,
                  self.ANALYSIS_CACHE_TTL, self.REDIS_SOCKET_TIMEOUT, self.EMBED_CACHE_TTL,
                  self.UPLOAD_TOTAL_TIMEOUT, self.API_TOTAL_TIMEOUT, self.JSON_BODY_MAX_BYTES,
                  self.MAX_DOCUMENTS_PER_USER, self.MAX_CHUNKS_PER_DOCUMENT, self.MAX_DOCUMENT_TEXT_CHARS,
                  self.MAX_PARSED_DOCUMENT_CHARS)
        if any(value <= 0 for value in limits):
            raise ValueError("认证与资源限制必须为正数")
        if self.CHAT_CONTEXT_BUDGET < self.CHAT_MAX_INPUT_CHARS * 4 + 1024:
            raise ValueError("聊天上下文预算必须容纳最大输入及系统提示")
        if self.CHAT_SUMMARY_KEEP_MESSAGES < 2 or self.CHAT_SUMMARY_KEEP_MESSAGES >= self.CHAT_SUMMARY_TRIGGER_MESSAGES:
            raise ValueError("摘要保留消息数必须至少为 2 且小于摘要触发消息数")

        if self.CHUNK_SIZE < 64 or not 0 <= self.CHUNK_OVERLAP < self.CHUNK_SIZE:
            raise ValueError(
                "CHUNK_OVERLAP 必须小于 CHUNK_SIZE"
            )
        for size, overlap in ((self.RESUME_CHUNK_SIZE, self.RESUME_CHUNK_OVERLAP),
                              (self.JD_CHUNK_SIZE, self.JD_CHUNK_OVERLAP)):
            if size < 64 or not 0 <= overlap < size:
                raise ValueError("简历/JD 分块大小至少为 64，重叠必须小于分块大小")

        if not 1 <= self.MATCH_VERIFY_MAX_ROUNDS <= 4:
            raise ValueError("MATCH_VERIFY_MAX_ROUNDS 必须在 1 到 4 之间")
        if not 256 <= self.MATCH_VERIFY_MAX_OUTPUT_TOKENS <= 8192:
            raise ValueError("校验输出预算须在 256 到 8192 之间，实际值还受全局输出上限约束")
        if not 1 <= self.EVALUATION_METRIC_MAX_CALLS <= 64:
            raise ValueError("EVALUATION_METRIC_MAX_CALLS 必须在 1 到 64 之间")
        if not 256 <= self.EVALUATION_METRIC_MAX_OUTPUT_TOKENS <= 8192:
            raise ValueError("评测输出预算须在 256 到 8192 之间，实际值还受全局输出上限约束")

        if not 256 <= self.EMBEDDING_DIMENSION <= 2560:
            raise ValueError(
                "qwen3.7-text-embedding 的向量维度"
                "必须在 256～2560 之间"
            )

        # flash 版维度上限是 1024，与标准版不同。
        # 不在启动时拦住的话，要等到调用模型返回维度不符才会报错。
        if (
                self.EMBEDDING_PROVIDER == 'bailian'
                and
                "flash" in self.BAILIAN_EMBEDDING_MODEL.lower()
                and self.EMBEDDING_DIMENSION > 1024
        ):
            raise ValueError(
                f"{self.BAILIAN_EMBEDDING_MODEL} 的向量维度上限为 1024，"
                f"当前配置 EMBEDDING_DIMENSION={self.EMBEDDING_DIMENSION}。"
                "如需更大维度请改用 qwen3.7-text-embedding，"
                "并重建 Milvus Collection 以匹配新维度"
            )

        if self.EMBEDDING_PROVIDER == 'ollama' and self.EMBEDDING_DIMENSION != 1024:
            raise ValueError('当前本地 qwen3-embedding:0.6b 接入使用 1024 维，请重建匹配维度的索引')

        if self.MODEL_MAX_RETRIES < 0:
            raise ValueError(
                "MODEL_MAX_RETRIES 不能小于 0"
            )
        if self.RERANKER_MAX_LENGTH < 32:
            raise ValueError("RERANKER_MAX_LENGTH 不能小于 32")

        if self.RERANKER_DEVICE not in {
            "auto",
            "mps",
            "cpu",
        }:
            raise ValueError(
                "RERANKER_DEVICE 必须是 auto、mps 或 cpu"
            )

        if self.RERANKER_CANDIDATE_K < self.RERANKER_TOP_K:
            raise ValueError(
                "RERANKER_CANDIDATE_K 不能小于 "
                "RERANKER_TOP_K"
            )

        if self.HYBRID_RRF_DENSE_WEIGHT + self.HYBRID_RRF_BM25_WEIGHT <= 0:
            raise ValueError('RRF 两路权重不能同时为 0')

        return self

    @property
    def cors_origin_list(self) -> list[str]:
        """将 CORS 字符串转换为地址列表。"""

        return [
            item.strip()
            for item in self.CORS_ORIGINS.split(",")
            if item.strip()
        ]

    @property
    def max_upload_size_bytes(self) -> int:
        """最大上传文件字节数。"""

        return self.MAX_UPLOAD_SIZE_MB * 1024 * 1024

    @property
    def web_search_provider(self) -> Literal['bailian', 'mcp']:
        # Bailian's GLM chat endpoint supports tool calling but has no native web_search tool.
        model = self.BAILIAN_CHAT_MODEL.strip().casefold().removeprefix('zhipu/')
        return 'mcp' if model.startswith('glm-') else self.CHAT_WEB_SEARCH_PROVIDER

    @property
    def chat_model_options(self) -> dict:
        model = self.BAILIAN_CHAT_MODEL.strip().casefold().removeprefix('zhipu/')
        return {'reasoning_effort': 'low'} if model == 'glm-5.3' else {}

    @property
    def match_model_options(self) -> dict:
        # Only pass this option to models with documented provider support.
        if self.BAILIAN_CHAT_MODEL.lower() in ("glm-5.3", "zhipu/glm-5.3"):
            return {"reasoning_effort": self.GLM_MATCH_REASONING_EFFORT}
        if self.BAILIAN_CHAT_MODEL.startswith("qwen3.8-flash"):
            return {"reasoning_effort": self.MATCH_REASONING_EFFORT}
        if self.BAILIAN_CHAT_MODEL.startswith("qwen3.7-flash"):
            return {"enable_thinking": self.MATCH_ENABLE_THINKING}
        return {}

    @property
    def plan_model_options(self) -> dict:
        if self.BAILIAN_CHAT_MODEL.strip().casefold().removeprefix("zhipu/") == "glm-5.3":
            return {"reasoning_effort": "low"}
        if self.BAILIAN_CHAT_MODEL.startswith("qwen3.8-flash"):
            return {"reasoning_effort": self.PLAN_REASONING_EFFORT}
        if self.BAILIAN_CHAT_MODEL.startswith("qwen3.7-flash"):
            return {"enable_thinking": self.PLAN_ENABLE_THINKING}
        return {}


@lru_cache
def get_settings() -> Settings:
    """创建并缓存配置对象。"""

    return Settings()


settings = get_settings()
