# 待补参考片段清单

数据集：test_dataset_30.json，共 30 条，缺 `reference_contexts` 的 14 条。

> 用途：`reference_context_coverage`（自研指标）只在有参考片段时计算。
> 填写方式：从原始资料中摘录**能支撑参考答案的原文段落**，每条 1–3 段，直接写进 JSON 对应样本的数组。
> 注意：不要用检索结果回填，否则指标会自我循环、失去意义。

## 1. 简历中的技能部分应该如何优化？

- 参考答案：技能部分应分类清晰（编程语言、框架、工具等），突出核心技能，注明熟练程度，避免堆砌关键词，最好结合项目经验说明。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 2. 什么是全栈工程师？

- 参考答案：全栈工程师是指同时掌握前端和后端开发技能的工程师，能够独立完成从前端界面到后端逻辑、数据库设计的完整开发流程。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 3. 数据库索引的作用是什么？

- 参考答案：数据库索引用于加快数据查询速度，通过创建数据结构（如 B+ 树）来快速定位数据位置，避免全表扫描，但会占用额外存储空间并影响写入性能。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 4. RESTful API 的设计原则有哪些？

- 参考答案：RESTful API 设计原则包括：使用 HTTP 方法表达操作（GET/POST/PUT/DELETE）、资源用名词而非动词、使用状态码表达结果、无状态设计、支持版本控制等。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 5. Docker 容器与虚拟机的区别？

- 参考答案：Docker 容器比虚拟机更轻量，启动更快，资源占用更少。容器共享宿主机内核，而虚拟机包含完整的操作系统。容器适合微服务部署，虚拟机适合需要完全隔离的场景。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 6. 什么是 CI/CD？

- 参考答案：CI/CD 是持续集成（Continuous Integration）和持续交付/部署（Continuous Delivery/Deployment）的缩写，是一种自动化软件开发流程，包括自动构建、测试、部署等环节。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 7. 如何进行代码 Code Review？

- 参考答案：Code Review 应关注代码质量、可读性、性能、安全性、是否符合规范等方面。应提出建设性意见，避免过于苛刻，同时要及时反馈和沟通。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 8. 什么是跨域问题？

- 参考答案：跨域问题是指浏览器出于安全考虑，限制了网页中的 JavaScript 向不同源（协议、域名、端口不同）的服务器发起请求。解决方法包括 CORS、JSONP、代理服务器等。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 9. 什么是单元测试？

- 参考答案：单元测试是针对程序中最小可测试单元（如函数、方法）编写的测试代码，用于验证其功能是否正确。好的单元测试应该独立、快速、可重复，并覆盖各种边界情况。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 10. 什么是消息队列？

- 参考答案：消息队列是一种异步通信机制，用于解耦系统组件、削峰填谷、保证消息可靠传递。常见的消息队列有 RabbitMQ、Kafka、RocketMQ 等。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 11. 什么是 OAuth 2.0？

- 参考答案：OAuth 2.0 是一种授权框架，允许第三方应用在用户授权的情况下访问其资源，而无需获取用户密码。常用于社交登录、API 授权等场景。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 12. 什么是 WebSocket？

- 参考答案：WebSocket 是一种基于 TCP 的全双工通信协议，允许服务器主动向客户端推送数据，适用于实时通信场景如聊天室、实时通知、在线游戏等。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 13. 如何设计 API 版本控制？

- 参考答案：API 版本控制的常见方法包括：URL 路径版本（/v1/users）、请求头版本（Accept: application/vnd.api+json;version=1）、参数版本（?version=1），应保持向后兼容并提供迁移文档。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`

## 14. 如何保证接口安全？

- 参考答案：接口安全措施包括：HTTPS 加密传输、身份认证（JWT、OAuth）、签名验证、参数校验、防重放攻击、限流、IP 白名单、敏感数据加密等。
- 文档类型：knowledge
- 待补：`reference_contexts: ["…"]`
