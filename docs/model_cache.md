# 百炼上下文缓存与调用观测

系统规则与 JSON Schema 放在提示词前部；可信日期、意图、可用工具、摘要等动态数据置后，仍保持原来的权限与数据边界。工具按名称排序，发送前规范化工具定义字段顺序。日期仍来自服务端，历史摘要和资料不能覆盖它。

## 配置

配置来源为 `backend/.env`，默认值：

```dotenv
BAILIAN_EXPLICIT_CACHE_ENABLED=true
BAILIAN_EXPLICIT_CACHE_MODELS=qwen3.8-flash,qwen3.7-flash,qwen-flash,qwen-plus
BAILIAN_CACHE_MIN_PREFIX_CHARS=8192
```

- 仅允许名单中的模型，以及百炼官方 DashScope / maas 域名使用显式缓存。小米 OCR、自定义兼容服务和未列入名单的模型不会被自动插入缓存参数。
- 普通聊天在有历史时考虑缓存；MCP 模型也支持。缓存边界放在本轮新问题之前，优先复用已有历史。结构化简历、岗位分析、匹配、校验、面试与学习计划按服务器端场景标记可复用输入；短输入仍按普通请求发送。
- 8192 字符是保守筛选阈值，不是精确 Token 数。百炼当前最低缓存长度为 1024 Token，最终以模型判断为准，不为凑长度增加文本。
- 显式缓存添加 `cache_control: {type: ephemeral}`，最多两个边界。有效期、缓存支持和地域价格以[百炼文档](https://help.aliyun.com/zh/model-studio/context-cache)为准；创建有成本，不保证每个场景都省钱。
- 缓存格式在 HTTP 请求构造时添加，原始消息不变；输入预算和积分预留仍校验完整原文。Redis 分析结果缓存继续优先避免重复模型调用。
- 若服务返回明确的缓存参数 400/422 错误，最多降级一次到普通请求，并消耗一次调用预算。鉴权错误、超时等不会触发缓存降级；流已经产生内容后不重新发起生成。关闭显式缓存不会关闭供应商自身的隐式缓存。
- 没有额外调用 LLM 来预热/保活缓存，也不会缓存或共用用户的回答结果。各请求仍从当前用户有权访问的文档、历史构造上下文。

## 观测与汇总

`app.services.model_metrics` 的“模型调用观测”结构化事件包含：

| 字段 | 含义 |
|---|---|
| model / transport | 模型及 SDK、SDK 流式、LangChain 路径；bailian_web_search 表示百炼原生搜索子调用 |
| input_tokens / output_tokens | 供应商返回的输入、输出用量；未返回为 null |
| cached_input_tokens | 命中的输入 Token；null 表示未知，与 0 不同 |
| cache_creation_input_tokens | 创建显式缓存的 Token，未返回为 null |
| cache_hit_ratio | 命中 Token / 输入 Token |
| ttft_ms | 从开始模型请求到第一段可见文本的时间；非流式为 null |
| duration_ms | 调用耗时；不含积分预留和最终积分结算 |
| status | completed、interrupted，SDK 还记录 cache_fallback |
| finish_reason | 供应商结束原因；length 表示达到输出上限，stop 表示正常结束；旧日志可能没有此字段 |
| cache_mode | explicit 表示 SDK 发了标记；default 为供应商默认行为；LangChain 为 auto |
| request_id | 关联 HTTP 请求 |
| web_search_requests | 供应商返回或实际工具事件确定的搜索次数；非搜索调用或未获得计数为 null |

SDK 每次请求尝试记录事件。LangChain 以一次模型逻辑调用记录事件，内部缓存降级时间计入该调用。TTFT 是首段可见文本的时间，不等于网络连接延迟、隐藏推理首 Token 或整个接口端到端耗时。缓存由供应商负责，日志中的模式不表示必然命中。

日志不含提示词、简历、岗位正文、回答、密钥和供应商原始报错。建议 `LOG_JSON=true`；后端与文档 Worker 均使用统一日志格式。

从项目根目录汇总当前受管后端和 Worker 的日志：

```bash
conda activate career-agent
python backend/scripts/model_cache_stats.py --current
```

也可提供多个历史 JSON 日志文件路径。脚本按模型与调用路径汇总用量、缓存命中比例、TTFT P50/P95，以及 `truncated_calls`（有 length 结束原因的调用数）；未知缓存用量不按零命中处理。`completed_calls` 表示调用已返回，不保证内容未被截断。无事件时输出 `[]`。需分别积累优化前后可比请求才能判断收益，模拟测试通过不表示真实 API 已命中。

积分规则仍为输入与输出 Token 的用量规则，没有将百炼的金额折扣自动转换成积分折扣，也没有将缓存命中 Token 从输入量里重复扣减。
百炼原生搜索的模型 Token 会单独计入同一请求的用量。统计脚本新增 `web_search_requests` 汇总；搜索来源增加的输入上下文也在供应商用量中。
