# 受限 MCP 部署

调研 Agent 仅获得 `search_web`，没有任意 URL、网页 JavaScript、Shell、SQL 或文件工具。
普通聊天通过服务端绑定的受限搜索与网页读取工具联网，知识检索另由当前账号的权限控制，不开放任意文件或数据库操作。
聊天的“联网搜索”默认关闭。使用 GLM 系列时，联网聊天和岗位调研直接使用本地搜索 MCP。
其他模型按 `CHAT_WEB_SEARCH_PROVIDER` 选择百炼内置搜索或本地 MCP，默认使用百炼。

## 启动

从项目根目录执行（Mac 先启动 Docker Desktop）：

```bash
docker compose --env-file backend/.env -f deploy/docker-compose.mcp.yml up -d --build --wait
```

先按照 [Runner 启动说明](../sandbox/README.md) 构建并启动沙箱 Runner。后端通过权限受限的本机 Unix socket 请求 Runner 启动
MCP 容器；每次工具连接结束，容器即删除。
搜索服务常驻，使用 Unix socket 通信，无宿主机端口。离线或镜像未构建时禁用对应工具，
绝不回退到本机 `npx`、宽权限 Puppeteer 或业务数据库账号。

## 数据库只读账号（当前 MCP 未启用）

`deploy/mcp/provision_db.py` 保留用于初始化只读统计账号和 `mcp_safe` 视图；
当前 Runner 只放行 `search` 模式，`postgres` 工具分支已移除，这些视图暂不通过 MCP 暴露。

## 容器和网络边界

- 搜索 MCP：UID/GID 10001、只读根文件系统、只读搜索 socket 卷、`--network=none`、无 capabilities。
- 搜索服务：只允许当前来源的固定域名（`www.bing.com` 或 `api.bocha.cn`）启动时解析出的公网 IPv4 的 TCP 443；拒绝私网、
  环回、链路本地、组播、保留地址和 IPv6，运行时不允许 DNS。
  HTTPS 固定 Host/SNI 并校验证书，直接连接已验证 IP，不跟随重定向，不访问搜索结果链接。
  无通用浏览器，因此网页 JavaScript 不会执行。
- 搜索服务初始化时短暂使用 root/NET_ADMIN 安装 OUTPUT 默认 DROP 规则；
  防火墙失败立即退出。启动服务前 setpriv 永久切换 UID/GID 10001，清除 capabilities/bounding set，开启 no-new-privileges。
- 不注入百炼、MinIO、管理员数据库等无关凭据；不挂载项目根目录或 Docker socket；
  无 privileged/host networking；限制 CPU、内存、进程数，tmpfs 为 noexec/nosuid。

Docker CLI 由可信 Runner 发起，参数来自固定应用配置；模型和用户无法选择镜像、挂载或 Docker 参数。生产环境的后端账号不得直接访问
Docker socket。
`app/requirements.txt` 统一引用 `backend/requirements.txt`；LangGraph/MCP 依赖已对齐到此次验证的 API 系列。
这些是工具执行隔离，不能替代业务接口登录/数据归属校验，也不能保证模型不受提示词注入影响。

## 可用性与配置

搜索默认使用固定 Bing HTML 搜索页，无需额外 API 密钥。页面结构变化、验证码、IP 变更或网络不通
会导致搜索不可用并退回基础匹配；不会扩大权限或伪造搜索结果。IP 更新后重启搜索服务刷新白名单。
默认设置中文市场 `mkt=zh-CN` 和中文界面 `setlang=zh-Hans`，不依赖出口 IP 自动选择语言；这不能保证每条结果都是中文或相关。
返回候选先做基础关键词筛选，年份不能单独证明相关。岗位检索同时核对技术主题和招聘或职位线索，优先保留标题命中，并过滤重复链接。调研读取原网页后保留可用正文和出处。
网络、限流、访问拒绝、页面格式变化分别返回安全的错误码；日志只记录错误分类、数量和耗时，不记录查询、来源全文或密钥。

可在 `backend/.env` 配置独立搜索来源；一键启动只把这两个变量传入搜索 broker，不向 MCP 工具容器注入密钥：

```dotenv
MCP_SEARCH_PROVIDER=bing_html
MCP_SEARCH_API_KEY=
```

未来获得独立博查搜索 Key 后，将来源改为 `bocha` 并填入 `MCP_SEARCH_API_KEY`，重建/启动命令同上。
正式接口固定使用 `https://api.bocha.cn/v1/web-search`（[供应商接口规范](https://github.com/Bocha-Labs/bocha-skills/blob/main/bocha-web-search/SKILL.md)），不接受模型指定地址。
未配置 Key 时不会请求该 API，也不会偷偷回退到其他来源；API POST 网络异常不自动重放，避免重复计费。

聊天每轮共享最多 4 次真实的搜索/网页读取；并发相同查询、大小写/空白差异以及重复失败查询均复用本轮返回，
调整结果数量不能绕过去重，超过预算后返回 `tool_limit_reached`。额度按单次回答隔离，不跨用户复用检索内容。
若全局代理把 `www.bing.com` 解析成 `198.18.0.0/15` 等虚拟映射地址，搜索代理会按非公网地址拒绝启动；应在梯子中为该域名配置真实
DNS/直连路由，而不是放宽内网访问规则。

后端支持：`MCP_ENABLED`、`MCP_STARTUP_TIMEOUT`、`MCP_RESEARCH_TIMEOUT`、`MCP_RESEARCH_MAX_STEPS`。
默认调研最多 6 个图步骤、总耗时 45 秒；输入最多 300 字符、结果最多 5 条。

## 验证

```bash
cd backend
python -m unittest discover -s tests -v
```

部署后需要验证真实容器中的 UID、capabilities、只读挂载和网络拒绝，不能只看 Compose 配置。
一次性容器验证脚本已清理。部署后可使用 Docker 的容器状态、受限工具清单和当前服务日志核对配置。
不要读取/输出 `docker inspect` 的完整环境变量或凭据文件内容。
