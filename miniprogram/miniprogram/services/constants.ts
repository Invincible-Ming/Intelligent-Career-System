// Shared display labels and copy. Mirrors the web app's
// career_ui/config.py, endpoints.py, credits.py and file_cards.py so both
// clients show the same words for the same backend values.
// All display times are Beijing time (UTC+8), matching the web app.

export const DOCUMENT_TYPE_NAMES: Record<string, string> = {
  resume: '简历', job_description: '岗位描述', knowledge: '知识资料',
}
export const DOCUMENT_STATUS_NAMES: Record<string, string> = {
  ready: '可用', failed: '处理失败', processing: '处理中', pending: '等待处理',
}
export const PROCESSING_STAGE_NAMES: Record<string, string> = {
  uploaded: '已上传', parsing: '正在解析', chunking: '正在切分',
  embedding: '正在建立索引', indexing: '正在写入索引', done: '已完成', failed: '处理失败',
}
export const DIFFICULTY_NAMES: Record<string, string> = {
  junior: '初级', intermediate: '中级', senior: '高级',
}
export const SEARCH_MODE_NAMES: Record<string, string> = {
  hybrid: '混合检索', dense: '语义检索', bm25: '关键词检索',
}
export const RUN_STATUS_NAMES: Record<string, string> = {
  paused: '待人工审核', completed: '已完成', running: '进行中',
  queued: '排队中', failed: '失败', cancelled: '已取消',
}
export const SCORE_NAMES: Record<string, string> = {
  skill: '技能匹配', experience: '经历匹配', responsibility: '职责匹配',
  education: '教育背景', bonus: '加分项',
}
export const PRIORITY_NAMES: Record<string, string> = {
  high: '高', medium: '中', low: '低',
}
export const CREDIT_KIND_NAMES: Record<string, string> = {
  initial: '初始赠送', checkin: '每日签到', usage: '模型调用', admin_grant: '管理员发放',
}
export const CREDIT_STATUS_NAMES: Record<string, string> = {
  pending: '预留中', settled: '已结算', released: '已退回预留',
}
export const OPERATION_NAMES: Record<string, string> = {
  '/api/chat/completions': '智能对话（含摘要与意图识别）',
  '/api/match': '岗位匹配', '/api/interview': '面试准备',
  '/api/interview-sessions': '模拟面试', '/api/learning-plan': '学习计划',
  '/api/documents/upload': '资料解析', '/api/search/hybrid': '知识检索',
}
export const VERIFY_STATUS_NAMES: Record<string, string> = {
  passed: '已通过', failed: '未通过', skipped: '已跳过', pending: '待校验',
}
export const EXPERIMENT_STATUS_NAMES: Record<string, string> = {
  running: '进行中', queued: '排队中', completed: '已完成', failed: '失败',
}

export function labelOf(table: Record<string, string>, value?: string, fallback = '未知'): string {
  return table[String(value || '')] || (value ? String(value) : fallback)
}

function beijing(value?: string): Date | null {
  if (!value) return null
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) return null
  return new Date(date.getTime() + 8 * 60 * 60 * 1000)
}
function pad(n: number): string { return String(n).padStart(2, '0') }

export function formatDateTime(value?: string): string {
  const d = beijing(value)
  if (!d) return ''
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`
}
export function formatDate(value?: string): string {
  const d = beijing(value)
  if (!d) return ''
  return `${d.getUTCFullYear()}/${pad(d.getUTCMonth() + 1)}/${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`
}
export function formatShort(value?: string): string {
  const d = beijing(value)
  if (!d) return ''
  return `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`
}

// Empty states, copied from the web app's empty_state() calls.
export const EMPTY_COPY = {
  documents: { title: '你的文件会显示在这里', desc: '上传简历、岗位描述或知识资料后，可以随时查看与管理。' },
  documentsFiltered: { title: '没有符合条件的文件', desc: '试试其他名称或类型。' },
  public: { title: '还没有公共资料', desc: '管理员发布公共资料后，会显示在这里。' },
  publicFiltered: { title: '没有符合条件的资料', desc: '换个筛选条件再看看。' },
  search: { title: '暂时没有找到相关内容', desc: '没有找到可读取的相关正文，换个问题或检索方式试试。' },
  match: { title: '从第一份报告开始', desc: '完成一次岗位匹配后，报告会显示在这里。' },
  matchContext: { title: '先准备一份简历', desc: '在知识库上传简历后，即可结合岗位要求分析优势、差距与改进方向。' },
  interview: { title: '从一次岗位匹配开始', desc: '完成匹配后，在这里获得围绕岗位要求与能力差距的面试问题。' },
  learning: { title: '先确定你的目标岗位', desc: '完成一次岗位匹配后，结合可投入的时间，制定适合自己的学习安排。' },
  planHistory: { title: '为下一步留一份计划', desc: '生成的方案会保存在这里。' },
  credits: { title: '每一分，都有记录', desc: '签到与模型调用的积分变化会显示在这里。' },
  creditsFiltered: { title: '没有符合当前条件的记录。', desc: '换个筛选条件，或点击刷新。' },
  evaluation: { title: '还没有评测实验', desc: '选择数据集并创建实验后，在这里查看运行状态和结果报告。' },
  mock: { title: '还没有练习记录', desc: '选择上面的方式开始，完成一次练习后会显示在这里。' },
  conversations: { title: '你的对话会显示在这里', desc: '开始一场对话，聊过的记录会保存在这里。' },
  adminUsers: { title: '没有找到账号', desc: '请换个关键词查找。' },
  adminGrants: { title: '该账号暂无管理员发放记录。', desc: '' },
}

export const ACTION_COPY = {
  refresh: '刷新', retry: '重试', loadMore: '加载更多', back: '返回',
  cancel: '取消', confirmDelete: '确认删除', delete: '删除',
  viewReport: '查看报告', start: '开始', save: '保存', close: '关闭',
  prepareInterview: '准备面试', makePlan: '制定学习计划',
  prepareInterviewDesc: '针对这个岗位模拟真实面试，练习表达与追问',
  makePlanDesc: '按能力缺口安排每周学习内容与交付物',
}

export const STATE_COPY = {
  loading: '正在加载…',
  loadingFiles: '正在整理你的文件',
  loadingPublic: '正在查找公共资料',
  loadingRecords: '正在读取记录',
  loadingReport: '正在载入报告',
  loadingPlan: '正在载入方案',
  errorGeneric: '服务暂不可用，请稍后重试',
  errorOffline: '无法连接后端服务，请检查网络后重试',
  errorRetryHint: '可以点击重试；已保存的内容不会丢失。',
  pullHint: '下拉可以刷新',
}
