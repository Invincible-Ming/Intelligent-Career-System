# 本地语音与 Web 模拟面试

Web「求职 → 面试准备」包含模拟面试和面试题库。先根据已完成的岗位匹配生成题库，再开始逐题练习；支持文字作答和录音转写。练习进度、回答和反馈保存在 PostgreSQL 的 `mock_interview_sessions`，按登录用户隔离。

模拟面试入口先选择文字面试或语音面试，再进入对应的练习视图，作答时不显示模式切换。首页直接列出最近的练习，每页 5 条，可以继续练习或查看报告。返回入口不会结束已保存的练习；从记录继续时可重新选择作答方式。语音视图将面试官与题目放在同一区域，朗读仍需用户主动点击开始。

本机已经在 `deploy/.local/asr/venv` 安装专用 MLX Audio 环境。新机器可从项目根目录执行：

```bash
uv venv --python python3.11 deploy/.local/asr/venv
uv pip install --python deploy/.local/asr/venv/bin/python -r deploy/asr/requirements.txt
```

模型复用 `~/.lmstudio/models/mlx-community/Qwen3-ASR-0.6B-8bit`，不会自动下载。可在 `backend/.env` 设置 `ASR_PYTHON`、`ASR_MODEL_PATH`、`ASR_TIMEOUT`（默认 90 秒）、`ASR_MAX_AUDIO_SECONDS`（120 秒）、`ASR_MAX_UPLOAD_MB`（8 MB）、`MOCK_INTERVIEW_TIMEOUT`（150 秒）。依赖或模型缺失时可继续文字练习。

ASR 仅接收完整 PCM WAV。浏览器录音组件提供 WAV；录音经已鉴权后端转交本机子进程，处理后临时音频立即删除，仅提交的回答文字持久化。ASR、本地 Qwen3-TTS、Ollama Embedding 和 Qwen 重排现在共用同一个 PostgreSQL 推理租约（`local-mlx`）及 `local_inference_waiters` FIFO 队列，API 与文档索引 Worker 同时生效。默认最多 16 个等待者、排队上限 30 秒；缓存命中不入队。一次只执行一种本地推理，排队期间不长期占用数据库连接；超限或超时明确返回忙碌错误，不无限等待。进程异常退出后的过期租约会回收，回收后先确认旧模型已卸载再执行新任务。麦克风要求 localhost 或 HTTPS，并需用户授权。

**驻留与内存交接**：Embedding 空闲驻留默认从 15 分钟缩短为 `LOCAL_EMBED_KEEP_ALIVE=5m`，重排闲时休眠为 `QWEN_RERANK_IDLE_SECONDS=300`。默认 `LOCAL_INFERENCE_KEEP_RETRIEVAL_WARM=False`：切换模型前，在执行名额内卸载其他检索模型并确认状态，同一检索模型连续调用时复用其权重。进入 ASR/TTS 前两个检索模型都会卸载。5 分钟是无人争用时的空闲驻留上限，换模型会提前释放；ASR/TTS 完成后退出子进程。队列配置为 `LOCAL_INFERENCE_MAX_WAITERS`、`LOCAL_INFERENCE_QUEUE_TIMEOUT`、`LOCAL_INFERENCE_HANDOFF_TIMEOUT`。代价是 Embedding → 重排等切换仍需冷加载；内存充裕时可把 `LOCAL_INFERENCE_KEEP_RETRIEVAL_WARM=True`，允许两个检索模型保留权重、交替推理，但语音任务仍会先卸载二者。8 GB 机器测试中双检索模型驻留仍造成明显压力，因此默认关闭。这不是系统级内存上限，绕过项目直接访问 Ollama/llama.cpp 的调用不受此队列控制。

**本地模型服务启动**：`start.sh` 会复用已有 Ollama 服务，并按需启动轻量 llama.cpp 路由服务（只绑定回环地址、API Key 文件鉴权），启动时不加载重排权重。`backend/scripts/local_reranker.py` 生成单模型 preset，使用已下载的 GGUF；调度器通过 `/models/unload` 显式卸载它，不用 `SIGSTOP` 暂停冒充释放内存，也不删除模型。旧版单模型重排服务需停止后使用新版启动；项目停止命令仅停止其托管的服务，手工启动的 Ollama 保留。

首次启动更新后的后端会自动创建新增的面试会话表。所有接口使用当前登录用户身份，不接收客户端 `user_id`。同一题使用版本号、提交编号和执行租约防止并发覆盖及成功后的重复点评。中断后可以刷新进度再继续；请求尚未成功落库时的重试可能再次调用模型。

开始练习复用已有题库不再调用模型；每次答案点评最多发起一次结构化模型请求，沿用现有积分与用量统计。总评由已完成题目的分数和反馈汇总，不额外调用模型；语音转写不使用百炼。

选择「语音对话」后，点击「开始语音面试」激活面试官朗读。题目读完会自动收音：检测到说话后约 1.8 秒的停顿即结束，也可以手动结束回答。连续 15 秒没有检测到讲话时暂停收音，不发送无声录音。录音自动在本机转写，再使用已有的带版本与提交编号的接口自动点评，随后朗读反馈和下一题。失败后保留已转写的文字，由用户手动重试，避免反复扣费。可以随时暂停自动流程；当前正在处理的请求会完成。

朗读由后端 `app.services.tts` 统一调度，`TTS_PROVIDER` 在 `backend/.env` 里决定用哪一种（都有代码默认值，可覆盖）：

- **`qwen`（默认）**：本机 `Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit`，MLX 子进程离线合成，题目文字不出本机，公网访问者听到的音色也一致。
- **`mimo`**：小米 `mimo-v2.5-tts` 云端合成，延迟低。官方文档标注「限时免费」，是否仍在免费期需在控制台账单明细确认。
- **`local`**：不调用服务端 TTS，直接回退浏览器 `SpeechSynthesis`。

两种服务端 provider 都将整段题目/反馈传给模型，由模型处理韵律停顿，不手工切句或插入静音。Qwen 内部按音频 token 分段解码，逐块写入 PCM，最终仍返回完整 WAV；网页尚未边生成边播放。共用配置：`TTS_TICKET_SECRET`、`TTS_TICKET_TTL`。本地配置：`QWEN_TTS_MODEL_PATH`、`QWEN_TTS_PYTHON`、`QWEN_TTS_VOICE`、`QWEN_TTS_INSTRUCTION`、`QWEN_TTS_LANG_CODE`、`QWEN_TTS_MAX_CHARS`、`QWEN_TTS_TIMEOUT`、`QWEN_TTS_LOW_MEMORY`、`QWEN_TTS_STREAMING_INTERVAL`。云端配置：`MIMO_API_KEY`（复用现有 MiMo 凭证）、`MIMO_BASE_URL`、`MIMO_TTS_MODEL`、`MIMO_TTS_VOICE`、`MIMO_TTS_INSTRUCTION`、`MIMO_TTS_MAX_CHARS`、`MIMO_TTS_TIMEOUT`。

**本地模型完整性**：Qwen3-TTS 是两组权重——根目录 `model.safetensors`（1.51 GiB）和 `speech_tokenizer/` 子目录（codec，`model.safetensors` 682 MB + 3 个配置）。LM Studio 的下载器只抓根目录，缺 codec 时 `mlx_audio` 报 `Speech tokenizer not loaded`。补齐命令（补齐后不要再在 LM Studio 里点「重新下载」，会再次把子目录冲掉）：

```bash
M=~/.lmstudio/models/mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit
R=https://huggingface.co/mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit/resolve/main/speech_tokenizer
mkdir -p "$M/speech_tokenizer"
for f in config.json configuration.json preprocessor_config.json model.safetensors; do
  curl -fL -o "$M/speech_tokenizer/$f" "$R/$f"
done
```

**默认内存优化**：`QWEN_TTS_LOW_MEMORY=True` 开启分段解码、FP16 音频解码器，以及不加载用于参考声音克隆的闲置音频编码器。主模型仍是原有 4-bit，文字嵌入层与预设音色不变。加载适配放在项目自己的 `deploy/asr/qwen_tts_loader.py`，只作用于一次性 CustomVoice 子进程，不修改安装包、原始权重或 ASR；需要 `mlx-audio==0.6.4` 的现有加载接口，未来升级应重新验证。解码器权重进行严格匹配，加载失败会停止合成，不静默使用缺失权重。`QWEN_TTS_STREAMING_INTERVAL=1.0` 表示约每秒音频解码一块，可设 0.32–2.0 秒。将 `QWEN_TTS_LOW_MEMORY=False` 可回到原始完整 codec 与非分段解码，用于回归对比。

**8 GB M2 实测（2026-11-09）**：25/45 字、同一随机种子的对比中，45 字生成约 13.44 秒语音的计算耗时约 7.6–7.9 秒（不含加载）；原始模式峰值进程物理内存约 5.0–5.6 GiB，默认优化方案约 3.0 GiB。数值取决于文本、采样与系统内存压力，并非所有请求的上限；新进程测试保留系统文件缓存。真实后端链路另测傅叔与 Serena 两种音色，均正确返回 24 kHz 单声道 PCM16 WAV，分段解码生效且没有音频编码器；MLX 分配器峰值约 2772 MiB（约 2.71 GiB，不等于整个进程的物理内存）。本地模式仍用 `QWEN_TTS_LANG_CODE=chinese`、`QWEN_TTS_MAX_CHARS=600`、`QWEN_TTS_TIMEOUT=300`，超长或超时会失败并由前端回退浏览器语音。ASR 和 TTS 保持按需加载，处理结束后退出子进程释放内存。

**切换音色**：语音面试练习页在录音组件上方有一行「面试官音色」，列表由 `/options` 按当前 provider 下发，前端不硬编码。`qwen` 提供 `uncle_fu`（沉稳男声）、`vivian`（明亮女声）、`serena`（温柔女声）、`dylan`（北京话男声）、`eric`（四川话男声）；`mimo` 提供 `冰糖`、`茉莉`、`苏打`、`白桦`。旁边「试听」会走同一条票据链路合成一句样例并自动播放。选择写入 `st.session_state` 与 URL 参数 `tts_voice`，刷新后仍保留；更换音色后下一次朗读（点「重听题目」或进入下一题）生效，正在播放的旧音频不会打断。后端把音色按 provider 白名单校验后连同 provider 一起签进 HMAC 票据，音频缓存 key 也包含 provider 和音色，因此切换 provider 或串音色都不会串音频；`QWEN_TTS_VOICE` / `MIMO_TTS_VOICE` 只是对应 provider 未选择时的默认值。

**隐私边界**：`qwen` 模式下题目文字只在本机后端处理，用户录音也只在本机 MLX ASR 转写；答案点评仍调用配置的大语言模型。`mimo` 模式下题目与反馈文字会离开本机发往小米 API，但用户原始录音仍不上传。`TTS_PROVIDER=local` 则完全不调用服务端 TTS，直接用浏览器 `SpeechSynthesis`（只用 `localService=true` 的中文声音，优先 macOS「黎潋（高音质）」）。**不要清空 `MIMO_API_KEY`**：同一把密钥还被 `OCR_PROVIDER=mimo` 的文档图片识别和 `EVALUATION_LLM_PROVIDER=mimo` 的 RAGAS 评测共用，清空会连带把这两处也关掉；关闭云端朗读请用 `TTS_PROVIDER`。服务端合成失败或超时会回退浏览器本机语音；凭证过期则先自动续期重试一次，失败再回退。

为避免把登录令牌交给组件 iframe，`/api/interview-sessions/{id}/speech-ticket` 签发一枚 HMAC 签名的短时能力票据，绑定用户、练习、**确切文本**、provider 和音色；组件凭票据 URL POST 文本换取 WAV，票据被篡改、换场次、换文本、跨 provider 重放或过期都返回 401。票据密钥取自 `TTS_TICKET_SECRET`，留空时回退 `MIMO_API_KEY`、`DATABASE_URL`。浏览器使用公网入口地址，Python 内部地址不下发到远程浏览器；前端提前 30 秒刷新临近过期的凭证，页面长时间停留后朗读收到 401 时也会重新获取凭证并重试一次，失败才回退浏览器声音。

音频按 provider + 音色 + 文本缓存，同一后端进程还会合并正在进行的相同合成请求；多个监听者共享结果，取消一个不影响其他人，最后一个监听者离开才取消合成并等待本地子进程清理。缓存与请求合并是进程内的；多个 API worker 之间由 PostgreSQL 共享并发租约限制资源，不共享音频缓存。朗读响应为 `Cache-Control: no-store`，不使用项目积分，也不计入原有生成配额，但有独立的资源限制：`TTS_REQUESTS_PER_MINUTE=60`、`TTS_REQUESTS_PER_DAY=1000`（每用户，缓存命中和重放请求也计数），`TTS_MAX_CONCURRENT_REQUESTS=4`（全局跨 worker），并与 ASR、点评共用用户级 `MAX_CONCURRENT_OPERATIONS` 限额；超限返回 429。上述数值均可在 `backend/.env` 覆盖。

TTS 使用独立的接口总超时：本地 `QWEN_TTS_TIMEOUT + 15` 秒，云端 `MIMO_TTS_TIMEOUT + 15` 秒，不再受点评的 150 秒限制。合成等待时显示「正在准备面试官的声音」并禁用收音，实际播放开始后才动嘴。暂停会中止浏览器音频请求，后端检测断连后清理不再被监听的合成任务。

组件在题目切换时保持同一实例以延续声音激活，离开页面或暂停会停止朗读和麦克风。此功能为轮流说话的语音面试，当前转写和点评完成后才播放下一轮，不是实时双工音频通话。
