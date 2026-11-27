# 本地语音与 Web 模拟面试

Web「求职 → 面试准备」包含模拟面试和面试题库。先根据已完成的岗位匹配生成题库，再开始逐题练习；支持文字作答和录音转写。练习进度、回答和反馈保存在 PostgreSQL 的 `mock_interview_sessions`，按登录用户隔离。

模拟面试入口先选择题库和题数，文字面试直接进入练习视图，语音面试等待首题音频准备成功后进入。语音入口直接准备首题，不再经过第二层「开始」配置页；作答时不显示模式切换。首页直接列出最近的练习，每页 5 条，可以继续练习或查看报告。返回入口不会结束已保存的练习；从记录继续时可重新选择作答方式。语音视图将面试官与题目放在同一区域，朗读仍需用户主动点击开始。

**逐题反馈与记录管理**：入口字段为「本次面试题数」。「我的练习」支持删除单次记录，先在页面确认；接口只允许删除本人记录，点评租约尚有效时返回 409。练习时始终展开最近完成的一题的反馈，下一题点评后替换，结束后展示汇总与逐题回顾。

**文字点评真实流式输出**：Web 使用 `POST /api/interview-sessions/{id}/answers/stream`，沿用原有用户鉴权、调用配额、积分计量、请求编号幂等和执行租约。模型以 JSON 模式流式生成，服务端增量解析并通过 SSE 推送可读点评，最终严格校验完整结构后再写入分数和面试进度；截断或断连不保存半份反馈，重试会复用已提交的同一回答。原 `/answers` JSON 接口仍保留。文字流与 TTS 音频流是两层：文字点评可边生成边显示，校验并保存后再生成朗读；本地 TTS 的后续题目仍按 PCM 片段生成和播放，不把尚未校验的分数/JSON 直接送入语音。

**进入语音面试前准备声音**：本地 `qwen` 模式下，点击入口先创建（或读取）面试记录，在入口显示「正在准备语音面试」的加载状态，调用现有签名 `/speech` 接口，等待真实首题音频生成成功并校验 PCM WAV 后，才进入练习视图。准备失败留在入口并提示重试；保留创建请求编号，重试复用同一记录。使用账户保存的音色，复用现有鉴权、朗读限流、全局本地推理调度和有界音频缓存，不新增提交/点评路径。TTS 完成后子进程仍退出，服务端随后在后台准备 ASR；这是提前准备可播放音频，不是同时常驻 TTS/ASR。进入视图后组件可从同一后端进程的音频缓存取回首题，保存在最多 16 MiB 的浏览器 Blob 中；用户点击开始后播放，再自动录音，后续连续问答继续使用 PCM 流式播放。云端 MiMo 与浏览器朗读维持原策略，不在入口预生成，避免增加云端费用。入口准备不播放音频、不请求麦克风、不扣点评积分。

**TTS → ASR 接力预备**：`ASR_PRELOAD_AFTER_TTS=True` 时，成功的朗读生成完成、TTS 子进程退出及推理租约释放后，后台任务通过同一 FIFO 获取 ASR 名额，加载本机 ASR 权重；不会在 TTS 仍生成时同时加载。加载使用 `mx.eval(model.parameters())` 实际分配权重，不用虚构录音跑一次转写。听题/作答时只保留权重，不长期占用推理租约；提交时直接复用。ASR 服务只有一份模型实例，API 多进程也不会每用户复制。新的 TTS/Embedding/Qwen 重排任务会先强制回收 ASR，再加载自己的模型；若被抢占、加载尚未完成或闲置回收，提交时按需重载，因此繁忙时仍可能等待。

`ASR_RESIDENT_ENABLED=True`、`ASR_RESIDENT_IDLE_SECONDS=300`（30–900 秒）、`ASR_RESIDENT_LOAD_TIMEOUT=60` 控制驻留与加载。TTS 会按本题音频时长加最长回答时间延长预备保留窗口，最高 900 秒；久置后仍会回收。`start.sh` 自动管理轻量 `asr_worker`，通过权限 0600 的 `ASR_WORKER_SOCKET` 与后端通信，不开放网络端口、不传入 `.env`、API Key 或数据库凭证。模型子进程没有应用凭证，临时 WAV 在转写后删除，模型中不保留用户转写上下文。加载/转写超时、取消、服务停止都会杀死并回收模型子进程；broker 意外退出时子进程也有父进程监测。`./start.sh stop` 会停止托管的 ASR 服务。未启动 broker 的手工后端仍可按原有一次性子进程转写，但无法提前保留模型。

本机已经在 `deploy/.local/asr/venv` 安装专用 MLX Audio 环境。新机器可从项目根目录执行：

```bash
uv venv --python python3.11 deploy/.local/asr/venv
uv pip install --python deploy/.local/asr/venv/bin/python -r deploy/asr/requirements.txt
```

模型复用 `~/.lmstudio/models/mlx-community/Qwen3-ASR-0.6B-8bit`，不会自动下载。可在 `backend/.env` 设置 `ASR_PYTHON`、`ASR_MODEL_PATH`、`ASR_TIMEOUT`（默认 90 秒）、`ASR_MAX_AUDIO_SECONDS`（120 秒）、`ASR_MAX_UPLOAD_MB`（8 MB）、`MOCK_INTERVIEW_TIMEOUT`（150 秒）。依赖或模型缺失时可继续文字练习。

ASR 仅接收完整 PCM WAV。浏览器录音组件提供 WAV；录音经已鉴权后端转交本机子进程，处理后临时音频立即删除，仅提交的回答文字持久化。ASR、本地 Qwen3-TTS、Ollama Embedding 和 Qwen 重排现在共用同一个 PostgreSQL 推理租约（`local-mlx`）及 `local_inference_waiters` FIFO 队列，API 与文档索引 Worker 同时生效。默认最多 16 个等待者、排队上限 30 秒；缓存命中不入队。一次只执行一种本地推理，排队期间不长期占用数据库连接；超限或超时明确返回忙碌错误，不无限等待。进程异常退出后的过期租约会回收，回收后先确认旧模型已卸载再执行新任务。麦克风要求 localhost 或 HTTPS，并需用户授权。

**驻留与内存交接**：Embedding 空闲驻留默认从 15 分钟缩短为 `LOCAL_EMBED_KEEP_ALIVE=5m`，重排闲时休眠为 `QWEN_RERANK_IDLE_SECONDS=300`。默认 `LOCAL_INFERENCE_KEEP_RETRIEVAL_WARM=False`：切换模型前，在执行名额内卸载其他检索模型并确认状态，同一检索模型连续调用时复用其权重。进入 ASR/TTS 前两个检索模型都会卸载。5 分钟是无人争用时的空闲驻留上限，换模型会提前释放；TTS 完成后退出子进程；ASR 可以短时保留权重，过期或其他模型需要内存时退出。队列配置为 `LOCAL_INFERENCE_MAX_WAITERS`、`LOCAL_INFERENCE_QUEUE_TIMEOUT`、`LOCAL_INFERENCE_HANDOFF_TIMEOUT`。代价是 Embedding → 重排等切换仍需冷加载；内存充裕时可把 `LOCAL_INFERENCE_KEEP_RETRIEVAL_WARM=True`，允许两个检索模型保留权重、交替推理，但语音任务仍会先卸载二者。8 GB 机器测试中双检索模型驻留仍造成明显压力，因此默认关闭。这不是系统级内存上限，绕过项目直接访问 Ollama/llama.cpp 的调用不受此队列控制。

**本地模型服务启动**：`start.sh` 会复用已有 Ollama 服务，并按需启动轻量 llama.cpp 路由服务（只绑定回环地址、API Key 文件鉴权），启动时不加载重排权重。`backend/scripts/local_reranker.py` 生成单模型 preset，使用已下载的 GGUF；调度器通过 `/models/unload` 显式卸载它，不用 `SIGSTOP` 暂停冒充释放内存，也不删除模型。旧版单模型重排服务需停止后使用新版启动；项目停止命令仅停止其托管的服务，手工启动的 Ollama 保留。

**Qwen 重排缓存与去重**：`RERANK_CACHE_ENABLED=True` 默认启用精确问题/文本对的分数缓存，Redis TTL 为 `RERANK_CACHE_TTL=3600` 秒，进程内最多 `RERANK_CACHE_LOCAL_ENTRIES=512` 项。只存 SHA-256 指纹键和标量分数，不保存文件正文、文件清单或权限。每次仍先执行当前用户可见范围的召回，最终仍复核资料权限与索引版本；命中缓存只给当前候选打分，不会复活已删除或不可访问的资料。正文、问题、模型名称、模型文件 stat/preset 变化都会隔离旧分数，手工替换远端同名模型可递增 `RERANK_CACHE_REVISION`。Redis 读取/写入各最多等待 250 毫秒，失败熔断 30 秒、继续正常重排。相同评分窗口跨候选只计算一次，再映射回各自原始资料；不按同一父块粗暴丢弃不同子块，不下调原有召回数量、不做近似语义缓存。

首次启动更新后的后端会自动创建新增的面试会话表。所有接口使用当前登录用户身份，不接收客户端 `user_id`。同一题使用版本号、提交编号和执行租约防止并发覆盖及成功后的重复点评。中断后可以刷新进度再继续；请求尚未成功落库时的重试可能再次调用模型。

开始练习复用已有题库不再调用模型；每次答案点评最多发起一次结构化模型请求，沿用现有积分与用量统计。总评由已完成题目的分数和反馈汇总，不额外调用模型；语音转写不使用百炼。

选择「语音对话」后，点击「开始语音面试」激活面试官朗读。题目读完会自动收音：检测到说话后约 1.8 秒的停顿即结束，也可以手动结束回答。连续 15 秒没有检测到讲话时暂停收音，不发送无声录音。录音自动在本机转写，再使用已有的带版本与提交编号的接口自动点评，随后朗读反馈和下一题。失败后保留已转写的文字，由用户手动重试，避免反复扣费。可以随时暂停自动流程；当前正在处理的请求会完成。

朗读由后端 `app.services.tts` 统一调度，`TTS_PROVIDER` 在 `backend/.env` 里决定用哪一种（都有代码默认值，可覆盖）：

- **`qwen`（默认）**：本机 `Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit`，MLX 子进程离线合成，题目文字不出本机，公网访问者听到的音色也一致。
- **`mimo`**：小米 `mimo-v2.5-tts` 云端合成，延迟低。官方文档标注「限时免费」，是否仍在免费期需在控制台账单明细确认。
- **`local`**：不调用服务端 TTS，直接回退浏览器 `SpeechSynthesis`。

两种服务端 provider 都将整段题目/反馈传给模型，由模型处理韵律停顿，不手工切句或插入静音。Qwen 网页朗读支持边生成边播放：组件通过 `Accept: application/x-ndjson;version=2` 协商，收到 PCM16 片段后直接填入 24 kHz AudioBuffer 并按 Web Audio 时钟连续调度，不再逐块调用 WAV 解码；其他客户端仍可获取完整 WAV，MiMo 保留原有完整音频响应。共用配置：`TTS_TICKET_SECRET`、`TTS_TICKET_TTL`。本地配置：`QWEN_TTS_MODEL_PATH`、`QWEN_TTS_PYTHON`、`QWEN_TTS_VOICE`、`QWEN_TTS_INSTRUCTION`、`QWEN_TTS_LANG_CODE`、`QWEN_TTS_MAX_CHARS`、`QWEN_TTS_TIMEOUT`、`QWEN_TTS_LOW_MEMORY`、`QWEN_TTS_STREAMING_INTERVAL`。云端配置：`MIMO_API_KEY`（复用现有 MiMo 凭证）、`MIMO_BASE_URL`、`MIMO_TTS_MODEL`、`MIMO_TTS_VOICE`、`MIMO_TTS_INSTRUCTION`、`MIMO_TTS_MAX_CHARS`、`MIMO_TTS_TIMEOUT`。

新版流式协议为逐行 JSON：`start(version=2, encoding=pcm_s16le, sample_rate=24000, channels=1)` → `audio(seq, offset, samples, data=Base64 PCM16)` → `done(chunks, samples)`。前端校验每个片段的顺序、采样偏移、数据长度和最终总采样数，缺失、重复、乱序或提前结束不会自动收音。旧客户端不带 version=2 时仍返回 v1 独立 WAV 片段；等待时每 10 秒发送 `ping`，失败发送 `error`，失败后不发送 `done`。每个片段的 PCM 与最终缓存 WAV 一致。并发限额在发送 HTTP 200 前获取并保持到整条流结束/取消，鉴权票据与所属用户校验沿用原接口。播放开始观察使用音频时钟，迟到的墙钟回调不会在音频结束后触发嘴部动画；设备挂起/关闭会终止等待，浏览器解码/播放无进展的等待也有上限。前端只有在收到 `done` 且全部缓冲音频播放结束后才自动收音；中途断开会暂停，避免重复朗读整句或提前打开麦克风。浏览器等待解码音频最多提前约 8 秒，后端单次音频最多 16 MiB，缓存同时受 24 项和 32 MiB 总字节限制。未支持 Web Audio 的浏览器继续使用完整 WAV 路径。

**本地模型完整性**：Qwen3-TTS 是两组权重——根目录 `model.safetensors`（1.51 GiB）和 `speech_tokenizer/` 子目录（codec，`model.safetensors` 682 MB + 3 个配置）。LM Studio 的下载器只抓根目录，缺 codec 时 `mlx_audio` 报 `Speech tokenizer not loaded`。补齐命令（补齐后不要再在 LM Studio 里点「重新下载」，会再次把子目录冲掉）：

```bash
M=~/.lmstudio/models/mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit
R=https://huggingface.co/mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit/resolve/main/speech_tokenizer
mkdir -p "$M/speech_tokenizer"
for f in config.json configuration.json preprocessor_config.json model.safetensors; do
  curl -fL -o "$M/speech_tokenizer/$f" "$R/$f"
done
```

**默认内存优化**：`QWEN_TTS_LOW_MEMORY=True` 开启分段解码、FP16 音频解码器，以及不加载用于参考声音克隆的闲置音频编码器。主模型仍是原有 4-bit，文字嵌入层与预设音色不变。加载适配放在项目自己的 `deploy/asr/qwen_tts_loader.py`，只作用于一次性 CustomVoice 子进程，不修改安装包、原始权重或 ASR；需要 `mlx-audio==0.6.4` 的现有加载接口，未来升级应重新验证。解码器权重进行严格匹配，加载失败会停止合成，不静默使用缺失权重。`QWEN_TTS_STREAMING_INTERVAL=0.48` 表示默认约每 0.48 秒音频解码一块，可设 0.32–2.0 秒。将 `QWEN_TTS_LOW_MEMORY=False` 可回到原始完整 codec；完整 WAV 客户端可用于非分段解码回归，网页流式请求仍会分段输出。

**8 GB M2 实测（2026-11-09）**：25/45 字、同一随机种子的对比中，45 字生成约 13.44 秒语音的计算耗时约 7.6–7.9 秒（不含加载）；原始模式峰值进程物理内存约 5.0–5.6 GiB，默认优化方案约 3.0 GiB。数值取决于文本、采样与系统内存压力，并非所有请求的上限；新进程测试保留系统文件缓存。真实后端链路另测傅叔与 Serena 两种音色，均正确返回 24 kHz 单声道 PCM16 WAV，分段解码生效且没有音频编码器；MLX 分配器峰值约 2772 MiB（约 2.71 GiB，不等于整个进程的物理内存）。本地模式仍用 `QWEN_TTS_LANG_CODE=chinese`、`QWEN_TTS_MAX_CHARS=600`、`QWEN_TTS_TIMEOUT=300`，超长或超时会失败并由前端回退浏览器语音。TTS 按需加载并在处理结束后退出；ASR 的新驻留策略见前文。

**切换音色**：语音面试练习页在录音组件上方有一行「面试官音色」，列表由 `/options` 按当前 provider 下发，前端不硬编码。`qwen` 提供 `uncle_fu`（沉稳男声）、`vivian`（明亮女声）、`serena`（温柔女声）、`dylan`（北京话男声）、`eric`（四川话男声）；`mimo` 提供 `冰糖`、`茉莉`、`苏打`、`白桦`。旁边「试听」会走同一条票据链路合成一句样例并自动播放。选择写入 `st.session_state` 与 URL 参数 `tts_voice`，刷新后仍保留；更换音色后下一次朗读（点「重听题目」或进入下一题）生效，正在播放的旧音频不会打断。后端把音色按 provider 白名单校验后连同 provider 一起签进 HMAC 票据，音频缓存 key 也包含 provider 和音色，因此切换 provider 或串音色都不会串音频；`QWEN_TTS_VOICE` / `MIMO_TTS_VOICE` 只是对应 provider 未选择时的默认值。

**隐私边界**：`qwen` 模式下题目文字只在本机后端处理，用户录音也只在本机 MLX ASR 转写；答案点评仍调用配置的大语言模型。`mimo` 模式下题目与反馈文字会离开本机发往小米 API，但用户原始录音仍不上传。`TTS_PROVIDER=local` 则完全不调用服务端 TTS，直接用浏览器 `SpeechSynthesis`（只用 `localService=true` 的中文声音，优先 macOS「黎潋（高音质）」）。**不要清空 `MIMO_API_KEY`**：同一把密钥还被 `OCR_PROVIDER=mimo` 的文档图片识别和 `EVALUATION_LLM_PROVIDER=mimo` 的 RAGAS 评测共用，清空会连带把这两处也关掉；关闭云端朗读请用 `TTS_PROVIDER`。首段播放前合成失败或超时会回退浏览器本机语音；流式播放中途失败则暂停，等待用户重听，避免重复播放和误收音。凭证过期先自动续期重试一次，失败再回退。

为避免把登录令牌交给组件 iframe，`/api/interview-sessions/{id}/speech-ticket` 签发一枚 HMAC 签名的短时能力票据，绑定用户、练习、**确切文本**、provider 和音色；组件凭票据 URL POST 文本换取 WAV，票据被篡改、换场次、换文本、跨 provider 重放或过期都返回 401。票据密钥取自 `TTS_TICKET_SECRET`，留空时回退 `MIMO_API_KEY`、`DATABASE_URL`。浏览器使用公网入口地址，Python 内部地址不下发到远程浏览器；前端提前 30 秒刷新临近过期的凭证，页面长时间停留后朗读收到 401 时也会重新获取凭证并重试一次，失败才回退浏览器声音。

音频按 provider + 模型 + 音色 + 朗读指令/语言 + 文本缓存，同一后端进程还会合并正在进行的相同合成请求；多个监听者共享结果，取消一个不影响其他人，最后一个监听者离开才取消合成并等待本地子进程清理。缓存与请求合并是进程内的；多个 API worker 之间由 PostgreSQL 共享并发租约限制资源，不共享音频缓存。朗读响应为 `Cache-Control: no-store`，不使用项目积分，也不计入原有生成配额，但有独立的资源限制：`TTS_REQUESTS_PER_MINUTE=60`、`TTS_REQUESTS_PER_DAY=1000`（每用户，缓存命中和重放请求也计数），`TTS_MAX_CONCURRENT_REQUESTS=4`（全局跨 worker），并与 ASR、点评共用用户级 `MAX_CONCURRENT_OPERATIONS` 限额；超限返回 429。上述数值均可在 `backend/.env` 覆盖。

TTS 使用独立的接口总超时：本地 `QWEN_TTS_TIMEOUT + LOCAL_INFERENCE_QUEUE_TIMEOUT + LOCAL_INFERENCE_HANDOFF_TIMEOUT + 15` 秒，云端 `MIMO_TTS_TIMEOUT + 15` 秒，不再受点评的 150 秒限制。合成等待时显示「正在准备面试官的声音」并禁用收音，实际播放开始后才动嘴。暂停会中止浏览器音频请求、清空待播片段，后端检测断连后清理不再被监听的合成任务。TTS 任务结束即退出；ASR 采用前文的短时、可抢占驻留。

组件在题目切换时保持同一实例以延续声音激活，离开页面或暂停会停止朗读和麦克风。此功能为轮流说话的语音面试，当前转写和点评完成后才播放下一轮，不是实时双工音频通话。

**2026-11-10 流式优化验证**：独立进程、同一文本与随机种子的 1.0/0.48 秒间隔对比中，不含模型加载的首块生成分别约 0.936/0.572 秒，整段生成约 5.018/5.205 秒，音频均为 8.32 秒。另在同一已加载模型中对比，最大浮点波形差约 1.6e-6；这不是完整音质评测。代价是片段数量增加、解码调用更频繁，冷加载本身仍约数秒。真实浏览器静音验证通过 24 kHz PCM 连续调度到 48 kHz 音频设备、零 WAV 解码调用和设备挂起清理；听感仍需人工确认。

**2026-11-10 ASR 接力验证**：同一段录音一次性子进程约 7.039 秒，后台预载约 2.792 秒后，复用同一 PID 转写约 1.679 秒，文字一致；另测真实 TTS 完成后自动准备 ASR，随后转写约 1.235 秒且 `model_reused=True`。验证其他模型获取名额时 ASR 已被回收。均为本机单样本，不代表所有录音的速度，转写计算本身及首次算子初始化仍需时间。

### 边说边显示字幕

语音面试录音时，通过同域 WebSocket 每 **300 毫秒**发送一包 16 kHz、单声道 PCM16 音频。积累至少 1.2 秒有效音频后，本机 ASR 对最多 8 秒的滑动窗口识别；窗口保留 1 秒重叠。字幕是允许修正的预览，**300 毫秒是发送间隔，不是首字延迟保证**。它复用现有本机模型，不调用百炼或新增点评；录音结束仍通过原有完整 WAV 转写作为最终回答，再按原流程点评。

每个连接只运行一次识别，期间收到的音频合并处理，不为每包音频创建推理任务。所有识别仍走全局本地模型调度；每个账号最多一个字幕连接，全局默认 4 个，限制音频包大小、速率、录音时长和等待时间。签名短期凭证绑定登录会话、面试归属与题目版本，iframe 不接收登录 Token。原始预览音频只保存在受限内存缓冲区，断开后清除。

`ASR_LIVE_ENABLED` 控制启用；`ASR_LIVE_PACKET_MS=300`、`ASR_LIVE_MIN_AUDIO_SECONDS=1.2`、`ASR_LIVE_WINDOW_SECONDS=8`、`ASR_LIVE_DECODE_TIMEOUT=15` 和 `ASR_LIVE_MAX_SESSIONS=4` 可调整。服务未启动、超时或网络积压时，字幕降级并提示，录音和最终完整转写继续。启动需要 `start.sh` 托管的 ASR broker；使用统一入口时，nginx 需允许 `/api/interview-sessions/{id}/live` WebSocket 与 `/speech` 路径。
