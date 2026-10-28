/** 积分流水的用途名称：与 Web 端 career_ui/credits.py 的 operation_name 保持一致。 */

const KINDS: Record<string, string> = {
  initial: '初始赠送', checkin: '签到奖励', usage: '模型用量', admin_grant: '管理员发放',
}

const OPERATIONS: Record<string, string> = {
  '/api/chat/completions': '智能对话（含摘要与意图识别）',
  knowledge_index: '文件索引',
  '/api/documents/upload': '文档识别',
  '/api/match': '岗位匹配',
  '/api/interview': '面试准备',
  '/api/learning-plan': '学习计划',
  evaluation: '评测',
  admin_grant: '管理员发放',
}

// 精确匹配未命中时按路径片段兜底，顺序与 Web 端一致（/match 必须在 /interview 之前判断）。
const FRAGMENTS: [string, string][] = [
  ['/match', '岗位匹配'], ['/interview', '面试准备'], ['/learning-plan', '学习计划'],
  ['/search', '知识库检索'], ['/documents', '文档处理'], ['/evaluation', '评测'],
]

export function operationLabel(operation?: string): string {
  if (!operation) return ''
  if (OPERATIONS[operation]) return OPERATIONS[operation]
  for (const [fragment, label] of FRAGMENTS) {
    if (operation.includes(fragment)) return label
  }
  return '模型处理'
}

/** 非用量流水按 kind 显示；用量流水按 operation 显示具体用途，取不到时才显示“模型用量”。 */
export function entryLabel(entry: { kind: string; operation?: string }): string {
  if (entry.kind !== 'usage') return KINDS[entry.kind] || entry.kind
  return operationLabel(entry.operation) || KINDS.usage
}
