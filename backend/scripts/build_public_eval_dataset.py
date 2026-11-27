"""Build source-bound development regression sets without calling any model.

The short references below were composed from the corresponding article sections.
They require domain review before use as an independent benchmark.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Interleaved topics: the 3-case pilot covers basic / advanced / career content.
REFERENCES = [
    ("03-虚拟内存与内存管理.md", "虚拟内存是进程可用的地址空间，物理内存是实际存储硬件；页表把虚拟页映射到物理页。不同进程可将相同虚拟地址映射到不同物理页以实现隔离，TLB 缓存地址映射以降低翻译开销。"),
    ("113-分布式锁的三种实现与失效场景.md", "Redis 锁的唯一随机值用于标识持有者，释放时必须原子校验值后删除，避免误删其他客户端的锁；过期时间用于持有者崩溃后自动释放，避免永久死锁。SET NX PX 可以实现有过期时间的互斥获取。"),
    ("052-海投为什么无效.md", "通用简历没有把经历转化为岗位关心的能力证据，只写职责却没讲解决的问题和结果。机器先筛关键词、学历、毕业年份和到岗时间，HR 看岗位与城市时间匹配，面试官再深挖技术取舍。单纯增加投递量不能弥补硬条件和岗位匹配不足。"),
    ("18-Git分支模型与协作.md", "Git 分支只是指向某个提交的轻量可移动指针，创建分支无需复制完整代码，所以几乎瞬间完成。HEAD 指向当前分支；切换分支会调整 HEAD 和工作区快照，提交只推进当前分支指针。"),
    ("121-为什么排序是万恶之源.md", "用 EXPLAIN 检查排序是否使用索引，MySQL Extra 出现 Using filesort 表示需要额外排序。有索引不保证 ORDER BY 使用索引，跨索引、非连续列、排序表达式和回表成本等都会影响优化器选择。"),
    ("020-不用AI的17%会被淘汰吗.md", "文中列出的主要回避原因包括担心技能退化或被训练替代（17.1%）、道德伦理顾虑（15.2%）、隐私安全（13.0%）和环境顾虑（8.2%）。缺少培训或不会用为2.6%，所以不能把回避 AI 都理解为能力落后。这些比例是文章引用的调查口径。"),
    ("41-贪心算法.md", "贪心正确需要同时满足贪心选择性质和最优子结构：存在包含当前贪心选择的全局最优解，且剩余子问题的最优解能与当前选择组合成全局最优解。只有局部看起来合理不能证明正确。"),
    ("141-为什么大模型会涌现.md", "替代解释是部分涌现现象可能来自非连续评分规则。精确匹配把近似答案记为零，会呈现突然跃升；换成 token F1、编辑距离等连续或部分给分指标，相同模型输出可能表现为平滑改善。"),
    ("040-文档阅读能力最被低估.md", "按文章所引调查，技术文档是学习新技能的首要渠道（58.9%），AI代码工具为52.6%。信息不完整和过时是获取上下文的常见障碍，因此应从官方文档掌握准确用法和边界，并用其他工具辅助。调查数据只代表文章对应的样本与时间。"),
    ("61-分类评估指标.md", "类别严重不平衡时准确率可能误导。例如正例只有1%，全部预测为负也有99%准确率，却找不到任何正例，因为准确率不能单独反映少数类识别能力。"),
    ("161-为什么归一化有效.md", "文中论文实验表明，人为加入输入分布偏移后 BatchNorm 的训练加速仍然存在，因此仅用消除内部协变量偏移无法充分解释效果。替代机制是平滑损失曲面，使梯度更稳定可预测，从而允许更大学习步长。"),
    ("061-技术栈跟着岗位走还是兴趣走.md", "建议先用岗位常见主流栈拿到位置，再用兴趣栈形成差异化。文中以主流语言使用率、Python与JavaScript在AI配合中的使用、普通前后端岗位收缩及AI岗位能力要求变化说明：需要一条能立即上手的主轴，加一条证明深度的兴趣轴。"),
    ("81-LayerNorm与BatchNorm.md", "对于 batch×features 输入，BatchNorm 对每个特征跨批次样本计算均值方差，LayerNorm 对每个样本跨自身特征计算均值方差。前者依赖同批样本，后者使用样本自身的统计量。"),
    ("N25-混合检索怎么落地.md", "向量检索擅长语义相似和同义改写，但精确错误码、型号、人名等匹配较弱；BM25 擅长字面精确匹配和罕见词，但不能很好处理同义改写。两路召回能互补盲区，再通过融合与可选重排得到结果。"),
    ("081-证书还值不值钱.md", "文中雇主侧排序更看重数学算法基础（60.3%）、项目实习竞赛（52.5%）、热门技术（34.6%）、软硬件协同（30.7%），名校学历为28.8%，证书不在列举的优先项中。福利侧培训体系覆盖也说明企业看重持续学习；这些证据不意味着所有证书都无价值。"),
    ("N05-课程论文与实习冲突怎么谈.md", "谈判前明确每周可到岗几天、最早具体到岗日期和可连续实习几个月。需要结合课程、论文节点、导师安排倒推，不能为了获得 offer 虚报可到岗时间。"),
    ("N09-AI-Agent实习简历的六个模块.md", "学生声称精通四门语言容易造成熟练度注水，削弱真实强项的可信度。建议分熟练、了解、接触过三档，分别对应能独立完成功能、有文档和API使用经验、仅跑过demo，并提供项目证据。"),
    ("N12-项目没有上线数据怎么写可信结果.md", "没有业务用户数据时，可用实测系统指标（延迟、吞吐、资源、准确率或召回）、开发过程指标（覆盖率、迭代和缺陷修复）、真实复用影响及改进前后对比作为证据。只能写真正测量或发生的结果。"),
    ("N13-同一段实习投Agent岗和算法岗怎么改.md", "Agent 应用岗主要看工程链路能否稳定运行，包括模型接入、工具调用、异常兜底和监控；算法岗主要看模型与数据、评测设计、方案选择和消融是否支持可信结论。同一经历应按目标岗位突出不同证据。"),
    ("N32-一个可演示的RAG项目最小闭环.md", "最小闭环是上传、解析、切块、索引、检索和带引用生成。它们分别负责接收并标识文件、提取文本结构、按边界形成带元数据的块、建立检索索引、召回融合重排、依据上下文生成可追溯答案；缺一环就无法展示完整链路。"),
]


def build_cases(source_root: Path) -> list[dict]:
    cases = []
    for article, answer in REFERENCES:
        content = (source_root / article).read_text(encoding="utf-8")
        questions = json.loads((source_root / "questions" / (Path(article).stem + ".questions.json")).read_text(encoding="utf-8"))
        question = questions["questions"][0]
        headings = list(re.finditer(r"^(#{1,6})\s+(.+)$", content, re.M))
        heading = next((h for h in headings if h[2].strip() == question["reference_section"].strip()), None)
        if heading is None:
            raise ValueError(f"找不到参考章节：{article} / {question['reference_section']}")
        end = next((h.start() for h in headings if h.start() > heading.start() and len(h[1]) <= len(heading[1])), len(content))
        section = content[heading.end():end].strip()
        if not section:
            raise ValueError(f"参考章节为空：{article}")
        cases.append({"query": question["question"], "ground_truth": answer,
                      "reference_contexts": [section], "document_type": "knowledge",
                      "metadata": {"source_article": article, "reference_section": question["reference_section"],
                                   "source_sha256": hashlib.sha256((source_root / article).read_bytes()).hexdigest(),
                                   "reference_status": "source_grounded_draft"}})
    return cases


def main():
    cases = build_cases(ROOT / "knowledge_packs_drafts")
    for count in (3, 20):
        dataset = {"name": f"公共资料开发回归集 · {count} 题", "required_document_scope": "public",
                   "reference_status": "source_grounded_draft",
                   "description": "来自现有开发检查题，参考答案依据原文章节整理，尚未经独立人工复核。用于链路验证和策略对比，不代表独立测试集准确率；原文事实未在本次构建中外部核验。",
                   "test_cases": cases[:count]}
        target = ROOT / "backend/app/evaluation" / f"public_regression_{count}.json"
        target.write_text(json.dumps(dataset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已生成 {target.name}：{count} 题（未调用模型、未修改向量库）")


if __name__ == "__main__":
    main()
