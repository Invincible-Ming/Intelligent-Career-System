# 本轮模块整理

保持现有 HTTP 路径和主要导入入口，按职责拆分实现，不整体搬动整个项目。

```text
backend/app/
├── api/chat_api.py              请求鉴权、技能/目标准备、对话管理接口
├── services/chat_delivery.py    SSE、进度、断开处理、有限时间持久化清理
├── agents/workflow.py           图节点与执行编排
├── agents/matching/
│   ├── verification.py          纯引文与报告事实定位规则
│   └── scoring.py               固定权重和分档
└── skills/
    ├── acceptance.py            有限语义核对和一次修正
    ├── contracts.py             类型、结构、引文位置等确定性规则
    ├── sources.py               当前轮次的有界事实来源筛选
    ├── quality.py               原始草稿质量校准与错误率统计
    ├── benchmarks/              合成开发样本和待人工复核模板
    └── catalog/                 七项应用 Skill 的固定合同和说明
frontend/src/
├── style.css                   仅保留有序样式入口
└── styles/
    ├── theme.css               字体、设计变量、明暗主题
    ├── base.css                基础元素和通用控件
    ├── layout.css              应用壳、导航、页面布局
    └── features.css            知识库、聊天、面试等功能样式及响应式覆盖
```

样式拆分保留原始规则顺序；重新合并的规则与原文件完全一致，生产构建的 CSS 内容摘要也保持一致。聊天流式服务显式接收持久化会话工厂和工具工厂，避免拆分后连接到错误数据库或丢失原有工具限制。匹配规则和 Skill 类型保留兼容导入。

运行快照已纳入新拆分的核心实现文件，后续这些文件变化会触发原有版本确认。工作流本体仍承载图编排，暂不把依赖较多的节点一次搬空。后续可在现有故障和行为测试保护下逐项提取业务节点。
