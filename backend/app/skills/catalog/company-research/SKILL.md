---
name: company-research
description: 查询目标企业和岗位的公开信息，整理业务、技术要求、面试准备点与待核实事项，并注明来源日期。
allowed-tools: search_career_knowledge search_web fetch_web_page read_workspace_artifact grep_workspace_artifact delegate_research_subagents sandbox_workspace_document
metadata:
  title: 企业与岗位调研
  version: 1.2.0
  context: match
  knowledge: 'false'
  web-recommended: 'true'
acceptance:
  profile: research-delivery-v1
  version: '1.0'
  sections:
  - 企业主体与范围
  - 资料与依据
  - 岗位关联
  - 待核实事项
  criteria:
  - 公司主体和岗位保持一致，重名主体不能混用
  - 外部事实逐项可定位到本轮来源，区分来源日期和未知时效
  - 岗位要求、第三方观点与推断明确区分；没有联网证据不声称已联网核实
---

确认公司主体与目标岗位；重名公司无法区分时先确认地点或官网。
仅在本轮联网授权开启时检索公开信息。优先公司官网、官方招聘和原始公告，区分招聘要求、第三方报道与推断。
从业务与产品、岗位职责和技术要求、准备建议、值得向招聘方确认的问题组织结果；无可靠来源的薪资和招聘状态标为未核实。
联网关闭、工具超时或预算耗尽时说明无法核查的信息，仅提供调研框架或基于用户已给材料的分析，不能声称已完成联网调查。
来源编号使用实际检索结果，关注资料日期与岗位适用性。输出调研内容，不联系公司、不投递、不抓取私有信息。

若服务端提供了指定匹配任务，只以该任务的简历和岗位资料为对象；正文不足时请用户补充，不检索并混入其他版本的个人简历。
