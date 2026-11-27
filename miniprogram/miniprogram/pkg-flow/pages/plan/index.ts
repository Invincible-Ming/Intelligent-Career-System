import { dateLabel, roleTitle } from '../../../services/presentation'
import { errorMessage, request, uuid } from '../../../services/api'
import { requireSession } from '../../../services/session'
import { submitJob } from '../../../services/jobs'
import { Run } from '../../../services/types'
import { DIFFICULTY_NAMES, EMPTY_COPY, STATE_COPY } from '../../../services/constants'

Page({
  data: {
    runId: '', kind: 'interview',
    difficultyIndex: 1,
    difficulties: [DIFFICULTY_NAMES.junior, DIFFICULTY_NAMES.intermediate, DIFFICULTY_NAMES.senior],
    difficultyValues: ['junior', 'intermediate', 'senior'],
    questionCount: 8, weeks: 4, hours: 10,
    submitting: false, error: '', requestId: '',
    loading: true, pageError: '', hasMatch: false,
    note: '', loadingText: STATE_COPY.loadingPlan, errorHint: STATE_COPY.errorRetryHint,
    historyEmpty: EMPTY_COPY.planHistory,
    matchEmpty: { title: '从一次岗位匹配开始', desc: '完成匹配后，在这里获得围绕岗位要求与能力差距的面试问题。' },
    stateCopy: STATE_COPY,
    history: [] as Run[],
  },
  onLoad(query: Record<string, string | undefined>) {
    if (!requireSession()) return
    const kind = query.kind === 'learning' ? 'learning' : 'interview'
    const runId = query.runId || ''
    this.setData({
      runId, kind, hasMatch: !!runId,
      note: kind === 'interview'
        ? '面试题将基于该任务中匹配出的岗位要求与能力缺口生成'
        : '系统将基于该匹配任务中找出的缺失技能制定学习路径',
    })
    wx.setNavigationBarTitle({ title: kind === 'interview' ? '面试准备' : '学习计划' })
    void this.loadHistory()
  },
  async loadHistory() {
    this.setData({ loading: true, pageError: '' })
    try {
      const rows = await request<Run[]>('/runs?task_type=' + (this.data.kind === 'learning' ? 'learning_plan' : 'interview') + '&status=completed&limit=20')
      this.setData({
        history: rows.map(item => ({
          ...item,
          displayTitle: roleTitle(item.result?.job_title || item.result?.target_role),
          timeText: dateLabel(item.created_at),
        })),
        loading: false, error: '',
      })
    } catch (error) {
      this.setData({ pageError: errorMessage(error), loading: false })
    }
  },
  retry() { void this.loadHistory() },
  async onPullDownRefresh() {
    try { await this.loadHistory() } finally { wx.stopPullDownRefresh() }
  },
  goMatch() { wx.switchTab({ url: '/pages/match/index' }) },
  difficultyChange(e: WechatMiniprogram.PickerChange) { this.setData({ difficultyIndex: Number(e.detail.value), requestId: '' }) },
  countChange(e: WechatMiniprogram.SliderChange) { this.setData({ questionCount: e.detail.value, requestId: '' }) },
  weeksChange(e: WechatMiniprogram.SliderChange) { this.setData({ weeks: e.detail.value, requestId: '' }) },
  hoursChange(e: WechatMiniprogram.SliderChange) { this.setData({ hours: e.detail.value, requestId: '' }) },
  async submit() {
    if (this.data.submitting) return
    const payload = this.data.kind === 'interview'
      ? { match_run_id: this.data.runId, difficulty: this.data.difficultyValues[this.data.difficultyIndex], question_count: this.data.questionCount }
      : { match_run_id: this.data.runId, available_weeks: this.data.weeks, hours_per_week: this.data.hours }
    const id = this.data.requestId || uuid()
    this.setData({ submitting: true, error: '', requestId: id })
    try {
      const job = await submitJob(this.data.kind, payload, id)
      this.setData({ requestId: '' })
      wx.redirectTo({ url: '/pkg-flow/pages/task/index?jobId=' + job.job_id })
    } catch (error) {
      this.setData({ error: errorMessage(error) })
    } finally {
      this.setData({ submitting: false })
    }
  },
  openRun(e: WechatMiniprogram.TouchEvent) {
    wx.navigateTo({ url: '/pkg-flow/pages/task/index?runId=' + String(e.currentTarget.dataset.id) })
  },
})
