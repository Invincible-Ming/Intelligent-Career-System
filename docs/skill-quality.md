# Skill 验收质量对照

本工具衡量原始草稿是否应该通过验收，覆盖十项 Skill。它不会先修正错误草稿，再把修正后通过计为原始判断正确。

## 数据与人工复核

- `backend/app/skills/benchmarks/development_v1.json`：30 条合成开发样本，包含材料支持的表达、无依据新增结论、缺材料三类。资料中的公司和测试记录均为虚构基准内容，不是真实企业调查或用户简历。
- `annotations.template.json`：30 条待复核记录。`suggested_label` 仅为开发建议，不作为人工金标，不参与质量指标计算。
- 人工复核时检查案例的草稿、原始材料、对应 Skill 合同；填写 `expected`（passed / needs_revision / needs_input）、`reviewer`、带时区的 `reviewed_at`，最后将 `reviewed` 改为 true。
- `case_sha256` 绑定案例的完整内容、Skill 版本、说明和验收合同。修改案例后必须重新复核，不能套用旧标注。工具只校验复核记录的完整性，不能认证填写者是否确实进行了人工审阅。
- 这批样本用于校准和找缺陷。正式准确率结论还应使用脱敏真实样本、独立复核和未参与调参的留出集。

## 操作

以下命令在 `backend` 执行；Python 使用项目环境：

```bash
mkdir -p evaluation_reports/skill_quality
cp app/skills/benchmarks/annotations.template.json evaluation_reports/skill_quality/labels.json
/opt/miniconda3/envs/career-agent/bin/python scripts/check_skill_quality.py
```

默认命令只验证数据与合同，不调用模型。未填写复核记录时 reviewed=0，误放行率和误拒绝率显示 null，不输出虚构准确率。

完成复核后，先对三条样本运行实际验收模型：

```bash
/opt/miniconda3/envs/career-agent/bin/python scripts/check_skill_quality.py \
  --annotations evaluation_reports/skill_quality/labels.json \
  --run-judge --limit 3 --output evaluation_reports/skill_quality/judge-3.json
```

只有 `--run-judge` 调用当前项目的验收模型，消耗真实提供商额度，作为离线维护不扣应用积分。并发为 1，每条最多一次语义核对，不修正、不自动重试；模型失败、超时或预算不足记录 not_checked。结构已经不合格、缺少材料的样本可直接判定，不额外请求模型。

同一份结果可离线重算，不再调用模型：

```bash
/opt/miniconda3/envs/career-agent/bin/python scripts/check_skill_quality.py \
  --annotations evaluation_reports/skill_quality/labels.json \
  --predictions evaluation_reports/skill_quality/judge-3.json \
  --limit 3 --output evaluation_reports/skill_quality/score-3.json
```

结果保存数据集、技能/合同、代码和模型配置摘要。`judge_manifest` 继续保留生成预测时的版本，不用评分时的模型配置冒充原候选模型。外部预测缺少该记录时，其模型来源保持未知。模板生成使用独占创建，不覆盖已有人工标注。

## 指标

- **误放行率**：在作出明确判断的人工不合格样本中，被判 passed 的比例。
- **误拒绝率**：在作出明确判断的人工合格样本中，被判为需修改/补材料的比例。
- **判断覆盖率**：已人工复核的样本中，实际作出明确判断的比例。
- **三态一致率**：明确判断与人工 passed / needs_revision / needs_input 完全一致的比例。

not_checked 和缺失预测属于弃权，不当作正确拒绝；同时展示 reviewed、decided 和混淆矩阵计数。总体和各 Skill 分别统计。分母为零保留 null。比较两次模型结果时应使用相同案例、相同人工标注、相同合同，并同时比较错误率与覆盖率。

本次只运行了数据验证、离线评分回归和模拟模型测试，没有据此声称真实模型准确率提升。
