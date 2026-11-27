import { errorMessage, notifyError, request, uuid } from '../../../services/api'
import { requireSession } from '../../../services/session'
import { submitJob } from '../../../services/jobs'
import { roleTitle } from '../../../services/presentation'
import { Job, MatchReport, Run } from '../../../services/types'
import {
  SCORE_NAMES, PRIORITY_NAMES, RUN_STATUS_NAMES, VERIFY_STATUS_NAMES,
  EMPTY_COPY, ACTION_COPY, STATE_COPY, labelOf, formatDate,
} from '../../../services/constants'

interface Question { question: string; purpose: string; answer_points: string[]; question_type?: string }
interface LearningItem { skill: string; priority: string; reason: string; estimated_days: number; tasks: string[] }
interface LearningItemView extends LearningItem { priorityLabel: string }
interface VerifyIssue { field?: string; problem?: string; claim?: string; source?: string; evidence?: string; suggested_fix?: string }
interface VerifyBlock {
  status?: string; summary?: string; nonblocking?: boolean; correction_applied?: boolean
  failure_code?: string; issues?: VerifyIssue[]; corrections?: unknown[]
}
interface VerifyIssueView { field: string; problem: string; claim: string; sourceLabel: string; evidence: string; suggestedFix: string }
interface ReportExtra { assessment_date?: string; verification?: VerifyBlock; resume_analysis?: Record<string, unknown> }

function statusTone(status: string): string {
  if (status === 'completed') return 'is-ok'
  if (status === 'failed' || status === 'cancelled') return 'is-bad'
  if (status === 'paused') return 'is-warn'
  return ''
}
function emptyFor(kind: string): { title: string; desc: string } {
  if (kind === 'interview') return EMPTY_COPY.interview
  if (kind === 'learning' || kind === 'learning_plan') return EMPTY_COPY.learning
  return EMPTY_COPY.match
}

Page({
  _timer: undefined as ReturnType<typeof setTimeout> | undefined,
  _visible: false,
  data: {
    jobId: '', runId: '', kind: 'match', status: 'running', message: '正在载入任务',
    error: '', pageError: '', initialLoading: true,
    loadingText: STATE_COPY.loadingReport, errorHint: STATE_COPY.errorRetryHint,
    statusLabel: '', statusClass: '',
    emptyTitle: EMPTY_COPY.match.title, emptyDesc: EMPTY_COPY.match.desc,
    report: null as MatchReport | null,
    scoreRows: [] as { label: string; value: number; percent: number }[],
    assessmentDate: '', verifyStatusLabel: '', verifyStatusClass: 'is-warn', verifySummary: '',
    verifyIssues: [] as VerifyIssueView[], verifyCorrections: [] as string[], verifyCorrectionApplied: false,
    resumeAnalysisText: '', jobAnalysisText: '', rawOpen: false, rawTab: 'resume', strategyOpen: false,
    feedback: '', submitting: false, elapsed: 0, started: Date.now(),
    questions: [] as Question[], focusAreas: [] as string[],
    learningItems: [] as LearningItemView[], weeklyPlan: [] as string[], weekIndex: 0,
    prevDisabled: true, nextDisabled: true,
    planTitle: '', planSummary: '', requestId: '',
    copy: ACTION_COPY, stateCopy: STATE_COPY,
  },
  onLoad(query: Record<string, string | undefined>) {
    if (!requireSession()) return
    this.setData({ jobId: query.jobId || '', runId: query.runId || '', started: Date.now() })
  },
  onShow() { this._visible = true; if (requireSession()) void this.refresh() },
  onHide() { this._visible = false; if (this._timer) clearTimeout(this._timer) },
  onUnload() { this._visible = false; if (this._timer) clearTimeout(this._timer) },
  async onPullDownRefresh() {
    try { await this.refresh() } finally { wx.stopPullDownRefresh() }
  },
  async refresh() {
    if (this._timer) clearTimeout(this._timer)
    if (!this._visible) return
    try {
      if (this.data.jobId) {
        const task = await request<Job>('/mobile/jobs/' + encodeURIComponent(this.data.jobId))
        const kind = task.kind || this.data.kind
        const empty = emptyFor(kind)
        this.setData({
          status: task.status, message: task.message, error: task.error, kind,
          runId: task.run_id || this.data.runId,
          elapsed: Math.floor((Date.now() - this.data.started) / 1000),
          statusLabel: labelOf(RUN_STATUS_NAMES, task.status), statusClass: statusTone(task.status),
          pageError: '', initialLoading: false, emptyTitle: empty.title, emptyDesc: empty.desc,
        })
        if (task.result) {
          const result = task.result
          const report = (result.current_report || result.report) as MatchReport | undefined
          if (report) this.showReport(report)
          if (task.kind === 'interview' || task.kind === 'learning') this.showPlan((result.result || result) as Record<string, unknown>)
        }
        if (task.status === 'completed' || task.status === 'paused') { if (this.data.runId) await this.loadRun(); return }
        if (task.status === 'failed' || task.status === 'cancelled') return
      } else if (this.data.runId) {
        await this.loadRun()
        if (this.data.status !== 'running') return
      } else {
        this.setData({ status: 'failed', error: '缺少任务编号', initialLoading: false, pageError: '' })
        return
      }
      if (this._visible) this._timer = setTimeout(() => void this.refresh(), 3000)
    } catch (error) {
      if (this._visible) this.setData({
        pageError: errorMessage(error), initialLoading: false,
        message: '进度连接中断，可手动刷新；任务不会因此重新执行',
      })
    }
  },
  async loadRun() {
    const run = await request<Run>('/runs/' + encodeURIComponent(this.data.runId))
    const empty = emptyFor(run.task_type)
    this.setData({
      status: run.status, kind: run.task_type, error: run.error_message || '',
      statusLabel: labelOf(RUN_STATUS_NAMES, run.status), statusClass: statusTone(run.status),
      pageError: '', initialLoading: false, emptyTitle: empty.title, emptyDesc: empty.desc,
    })
    if (run.result) {
      if (run.task_type === 'match') {
        const report = (run.result.current_report || run.result.report || run.result) as unknown as MatchReport
        this.showReport(report)
      } else {
        this.showPlan(run.result)
      }
    }
  },
  showReport(report: MatchReport) {
    const extra = report as unknown as ReportExtra
    const scores = (report.scores || {}) as Record<string, number>
    const keys = ['skill', 'experience', 'responsibility', 'education', 'bonus']
    const scoreRows = keys.map(key => {
      const value = Number(scores[key] || 0)
      return { label: labelOf(SCORE_NAMES, key), value: Math.round(value), percent: Math.min(100, Math.max(0, value)) }
    })
    const verification = extra.verification || {}
    const rawIssues = (Array.isArray(verification.issues) ? verification.issues : []) as VerifyIssue[]
    const verifyIssues = rawIssues.filter(item => item && typeof item === 'object').slice(0, 6).map(item => ({
      field: String(item.field || '报告内容'), problem: String(item.problem || ''),
      claim: String(item.claim || ''), sourceLabel: item.source === 'resume' ? '简历' : '岗位要求',
      evidence: String(item.evidence || '原文未找到支持该断言的依据'),
      suggestedFix: String(item.suggested_fix || ''),
    }))
    const verifyCorrections = (Array.isArray(verification.corrections) ? verification.corrections : [])
      .map(value => String(value)).slice(0, 6)
    let verifySummary = String(verification.summary || '请核对当前报告。')
    if (verification.status === 'correction_unverified') verifySummary = '已生成修正版，但自动校验请求已用完，最新修正版尚未完成复核。'
    if (verification.nonblocking) verifySummary = '报告已生成，自动校验未完成，结果暂未经完整复核。'
    else if (verification.status === 'manual_accepted') verifySummary = '人工确认 · ' + verifySummary
    let verifyStatusClass = 'is-warn'
    if (verification.status === 'passed' || verification.status === 'manual_accepted') verifyStatusClass = 'is-ok'
    else if (verification.status === 'failed') verifyStatusClass = 'is-bad'
    this.setData({
      report: { ...report, job_analysis: { ...report.job_analysis, job_title: roleTitle(report.job_analysis?.job_title) } },
      scoreRows,
      assessmentDate: formatDate(extra.assessment_date),
      verifyStatusLabel: labelOf(VERIFY_STATUS_NAMES, verification.status),
      verifyStatusClass, verifySummary, verifyIssues, verifyCorrections,
      verifyCorrectionApplied: !!verification.correction_applied,
      resumeAnalysisText: JSON.stringify(extra.resume_analysis || {}, null, 2),
      jobAnalysisText: JSON.stringify(report.job_analysis || {}, null, 2),
    })
  },
  openCredits() { wx.switchTab({ url: '/pages/account/index' }) },
  showPlan(result: Record<string, unknown>) {
    const questions = (Array.isArray(result.questions) ? result.questions : []) as Question[]
    const items = (Array.isArray(result.items) ? result.items : []) as LearningItem[]
    const focusAreas = (Array.isArray(result.focus_areas) ? result.focus_areas : []).map(value => String(value))
    const weeklyPlan = (Array.isArray(result.weekly_plan) ? result.weekly_plan : [])
      .map(value => String(value || '').trim()).filter(value => !!value)
    const learningItems = items.map(item => ({ ...item, priorityLabel: labelOf(PRIORITY_NAMES, item.priority) }))
    this.setData({
      planTitle: roleTitle(result.job_title || result.target_role),
      planSummary: String(result.summary || ''),
      questions, focusAreas, learningItems, weeklyPlan, weekIndex: 0,
      prevDisabled: true, nextDisabled: weeklyPlan.length <= 1,
    })
  },
  input(e: WechatMiniprogram.Input) { this.setData({ feedback: e.detail.value, requestId: '' }) },
  toggleRaw() { this.setData({ rawOpen: !this.data.rawOpen }) },
  toggleStrategy() { this.setData({ strategyOpen: !this.data.strategyOpen }) },
  setRawTab(e: WechatMiniprogram.TouchEvent) { this.setData({ rawTab: String(e.currentTarget.dataset.tab || 'resume') }) },
  prevWeek() {
    if (this.data.weekIndex > 0) {
      const weekIndex = this.data.weekIndex - 1
      this.setData({ weekIndex, prevDisabled: weekIndex <= 0, nextDisabled: weekIndex >= this.data.weeklyPlan.length - 1 })
    }
  },
  nextWeek() {
    if (this.data.weekIndex < this.data.weeklyPlan.length - 1) {
      const weekIndex = this.data.weekIndex + 1
      this.setData({ weekIndex, prevDisabled: weekIndex <= 0, nextDisabled: weekIndex >= this.data.weeklyPlan.length - 1 })
    }
  },
  async resume() {
    if (this.data.submitting) return
    const id = this.data.requestId || uuid()
    this.setData({ submitting: true, error: '', requestId: id })
    try {
      const job = await submitJob('resume', { thread_id: this.data.runId, run_id: this.data.runId, human_feedback: this.data.feedback.trim() || null }, id)
      this.setData({ jobId: job.job_id, status: 'running', message: '正在恢复任务', requestId: '', started: Date.now(), statusLabel: labelOf(RUN_STATUS_NAMES, 'running'), statusClass: '' })
      await this.refresh()
    } catch (error) { notifyError(error) } finally { this.setData({ submitting: false }) }
  },
  async stop() {
    if (!this.data.jobId) return
    try {
      await request('/mobile/jobs/' + this.data.jobId, 'DELETE')
      wx.showToast({ title: '已请求停止', icon: 'none' })
      await this.refresh()
    } catch (error) { notifyError(error) }
  },
  plan(e: WechatMiniprogram.TouchEvent) {
    wx.navigateTo({ url: '/pkg-flow/pages/plan/index?runId=' + this.data.runId + '&kind=' + String(e.currentTarget.dataset.kind) })
  },
})
