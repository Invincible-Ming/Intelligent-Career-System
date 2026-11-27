---
name: project-interview
description: 围绕用户真实项目和目标 JD，组织递进追问、设计取舍、异常处理和评测问题，用于项目面试准备。
allowed-tools: search_career_knowledge read_workspace_artifact grep_workspace_artifact sandbox_workspace_document
metadata:
  title: 项目深挖面试
  version: 1.2.0
  context: match
  knowledge: 'true'
  web-recommended: 'false'
acceptance:
  profile: career-delivery-v1
  version: '1.0'
  sections:
  - 项目事实边界
  - 重点追问
  - 回答要点与待补信息
  criteria:
  - 追问紧扣指定项目与目标岗位，不把通用技术能力写成本人已实现
  - 重点问题包含考察意图与可追问方向，回答区分已知和待验证
  - 仅用可定位原文证明经历，改进建议不冒充成果
---

确认项目材料与目标岗位，优先使用服务端指定资料或用户直接提供的原文。材料未指定时先询问；仅在本轮提供知识库工具且材料范围明确时检索实际项目经历。技术资料只用于解释原理，不能转成用户做过的事情。
从实现方式、选型取舍、失败场景、并发与安全、性能与评测组织递进问题；选取与岗位最相关的方向，不机械覆盖全部主题。
每个重点问题给出考察意图、基于材料的回答要点和自然追问；参考表达区分已实现、待核实、可改进。
当用户要求模拟问答时一次问一题，依据回答再追问。用户要求题单时一次交付题单，不假称已创建正式题库。
没有量化结果时提出如何测量，不能替用户编造吞吐、延迟或准确率。

若服务端提供了指定匹配任务，只以该任务的简历和岗位资料为对象；正文不足时请用户补充，不检索并混入其他版本的个人简历。
