# 简面职说 · Vue Web

用户端采用 Vue 3、TypeScript、Vue Router 和 Vite；`src/views` 按业务拆分，`components` 为通用视图，`composables` 管理会话/后台任务，`lib` 管理 HTTP、SSE、音频和类型。旧 Streamlit 页面和组件已移除；前端仅使用 Vue。公共积分规则模板保存在 `backend/app/templates/credits_rules.html`，品牌素材统一在 `frontend/public/brand/`。

## 目录与文件用途

```text
frontend/
├── src/                       手写业务源码
│   ├── main.ts                创建 Vue 应用、注册路由、登录与管理员路由检查
│   ├── App.vue                全局外壳：导航、账户入口、页面容器、通知
│   ├── style.css              全局样式、浅色/深色主题、手机布局
│   ├── views/                 完整业务页面
│   │   ├── LoginView.vue      登录与注册
│   │   ├── ChatView.vue       聊天、历史、引用、工具过程与停止生成
│   │   ├── KnowledgeView.vue  文件管理、公共资料与知识检索
│   │   ├── CareerView.vue     岗位匹配、面试题库、学习计划及面试入口
│   │   ├── InterviewView.vue  文字/语音模拟面试与反馈
│   │   ├── AccountView.vue    积分、签到、偏好及管理员积分管理
│   │   └── EvaluationView.vue 管理员评测
│   ├── components/            页面间复用的显示组件
│   │   ├── Icon.vue           统一图标
│   │   ├── Markdown.vue       Markdown 安全渲染与引用浮窗
│   │   ├── Modal.vue          对话框
│   │   └── Report.vue         匹配、题库和学习计划报告
│   ├── composables/           带 Vue 响应式状态的可复用逻辑
│   │   ├── session.ts         登录用户、积分、主题与全局通知
│   │   └── job.ts             后台任务提交、查询、取消及请求编号复用
│   └── lib/                   底层功能，不负责完整页面布局
│       ├── api.ts             同域 HTTP、文件下载和 SSE 读取
│       ├── audio.ts           麦克风采集和音频播放
│       ├── live_captions.js   实时字幕 WebSocket
│       ├── wav.ts             WAV 音频编码
│       ├── format.ts          时间、状态、报告标题格式化
│       └── types.ts           TypeScript 公共类型
├── public/brand/              原样复制到构建目录的品牌图片
├── tests/                     回归测试和隔离的视觉测试数据服务
├── index.html                 浏览器入口，挂载 #app 并加载 src/main.ts
├── package.json               直接依赖清单与 npm 命令
├── package-lock.json          精确锁定安装版本及依赖树
├── vite.config.ts             Vue 构建、开发代理及健康检查
├── tsconfig.json              TypeScript 类型检查配置
├── README.md                  本说明
├── node_modules/              npm 安装的第三方依赖，可重新安装
└── dist/                      npm run build 生成的部署文件，可重新构建
```

`node_modules` 包含 Vue、Vue Router、图标、Markdown、安全过滤、Vite、TypeScript、测试工具，以及这些包自身的依赖。不要手工修改里面的文件；依赖变化通过 `package.json` 和 npm 管理。

日常修改页面看 `views`，统一界面看 `components` 和 `style.css`，修改请求与流式读取看 `lib/api.ts`，登录和任务状态看 `composables`。页面路由检查只是界面控制，真正的权限仍由后端校验。

Git 提交源码、图片、测试、配置和两个 package 文件；`node_modules`、`dist` 已加入忽略规则。它们占用的是磁盘空间，目录大小不等于运行内存。删除 `node_modules` 后用 `npm ci` 恢复；删除 `dist` 后用 `npm run build` 恢复。当前启动器的预览服务依赖 `dist`，运行时不要清空它。

## 启动

推荐从项目根目录运行 `./start.sh --local`（本地）或 `./start.sh`（包含已配置的穿透）。启动器安装依赖、构建 Vue、启动 8501 静态预览，并通过 8080 同域网关转发 API。原有 Docker、Worker 和模型服务继续由启动器管理。

首次从 Streamlit 切换时运行 `./start.sh restart --local`（保留穿透则使用 `./start.sh restart`），以便后端加载新增的 Cookie 代理。重启前等待正在运行的评测或生成任务结束。后续仅改 Vue 页面可运行 `./start.sh reload`。

前端开发：Node.js 22.18+ 或 24.12+，在本目录执行：

```bash
npm ci
npm run dev
```

后端单独在 `backend` 运行 `uvicorn app.main:app --reload`。默认前端端口 8501，后端 8000；不能同时在 8501 启动 Streamlit。Vue 开发模式自动热更新，使用启动器的静态构建则执行 `./start.sh reload` 重新构建并加载前端。`./start.sh --reload` 同时启用 Vue 热更新与后端自动重载；可加 `--local` 只在本地运行。真实评测时不要启用后端重载。

## 验证

```bash
npm run build
npm test
```

`npm test` 使用模拟网络，覆盖 Cookie 请求、中文 SSE 分包、流中断和付费操作不自动重试。
`tests/fixtures_server.py` 是显式启动的本机视觉测试服务，全部为合成资料，不连接项目数据库或模型；不会打包进 dist。

## 登录与部署

浏览器仅持有 HttpOnly Cookie，不在 localStorage/sessionStorage 存放登录 Token。`/web-api/` 经服务端同域检查后转换为现有 Bearer 鉴权，继续执行数据归属、额度、积分和租约检查；小程序原来的 `/mini-api/` 不变。语音通过已有的短期 ticket 调用朗读/实时字幕接口。

Cookie 登录与注册要求后端 `CORS_ORIGINS` 包含实际前端来源。8501 的开发代理与 8080 网关均保持同域；公网入口沿用启动脚本写入的来源。前端环境变量不能放模型 Key。`CAREER_API_TARGET` 仅用于本机代理测试，默认 http://127.0.0.1:8000。

上线运行由网关代理静态预览，源代码和测试目录不对外发布；构建产物 `dist`、依赖 `node_modules` 已忽略，`package-lock.json` 应提交。

当前启动器面向本机开发和穿透联调。正式服务器部署应由 Nginx 直接托管 `dist` 并配置 SPA 回退到 `index.html`，不把 Vite 预览进程当作生产静态服务器。

## 已迁移

登录/注册、刷新后恢复登录；聊天历史/置顶/重命名/删除/分页，SSE/停止生成/工具过程/引用/时长/积分；私有和公共文档分页、上传、批量上传、预览、下载、重命名、发布、岗位编辑、重试和检索；匹配/人工审核、题库/学习计划及持久化后台任务；文字/语音面试、300ms 临时字幕、本机完整转写、流式点评、分段朗读；签到/积分明细/音色/主题/检索偏好和管理员积分发放；评测预设/启动/进度/暂停继续/删除/报告。

真实麦克风权限、模型耗时和声音输出仍需在实际设备上联调；视觉测试数据不代表真实模型结果。

## 一键热更新

`./start.sh --reload` 启动全部依赖、隧道、Vue 开发服务和后端自动重载；`./start.sh --reload --local` 仅本地。保存 `.vue` / CSS 后浏览器自动更新。普通 `./start.sh` 使用构建预览。脚本托管的前端会自动切换模式；手工启动且模式不同的前端需先在原终端停止。`./start.sh reload` 重启前端时保留当前开发/预览模式。代理配置包含 HMR WebSocket 转发。

启动器直接用 Node 执行 Vite CLI（等同 `npm run dev` / `npm run preview`），避免 npm 启动后改写进程标题导致托管检查误判。手动开发命令仍可照常使用 npm。
