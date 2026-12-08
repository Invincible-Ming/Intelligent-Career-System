---
name: tailor-resume
description: 结合本人简历和目标岗位要求，改进项目排序、经历表达与关键词对应，输出有证据的替换段落。
allowed-tools: search_career_knowledge read_workspace_artifact grep_workspace_artifact sandbox_workspace_document
metadata:
  title: 岗位定向简历优化
  version: 1.2.0
  context: match
  knowledge: 'true'
  web-recommended: 'false'
acceptance:
  profile: career-delivery-v1
  version: '1.1'
  sections:
  - 岗位与经历对应
  - 建议替换段落
  - 待补依据
  criteria:
  - 只改写指定本人经历，保留责任程度与时间，不增加未经支持的指标
  - 每个替换段落可定位到本次原文，岗位要求不能证明本人做过
  - 区分材料支持、建议与待补信息
---

优先读取服务端已指定的目标 JD 与简历节选，或本轮用户直接提供的原文；未指定材料或材料不唯一时先确认，不混用不同版本。
先区分必需项、任选项、加分项，再建立岗位要求与简历事实的对应关系。只有本轮确实提供 search_career_knowledge 工具且材料范围明确时才查找本人材料，片段不足时索要原文。
优先修改影响匹配的经历：说明原表达的问题、给出可直接替换的文字、交代事实依据。缺失经历与表述不足分开处理。
保留用户真实的责任程度、时间和技术熟练度。没有测过的性能数据只列待补证据，不写成既定成果。
输出采用简短诊断、重点替换段落、待补材料；根据用户要求调整篇幅，不重复输出冗长通用模板。默认在对话内交付文本；当用户明确要求导出 Word/PDF 或校验页数（如一页简历）时，可调用 sandbox_workspace_document 生成并核对版面，且不新增未证实指标。

若服务端提供了指定匹配任务，只以该任务的简历和岗位资料为对象；正文不足时请用户补充，不检索并混入其他版本的个人简历。
