import { errorMessage, request, uuid } from '../../services/api'
import { ACTION_COPY, EMPTY_COPY, RUN_STATUS_NAMES, STATE_COPY, formatDate, labelOf } from '../../services/constants'
import { requireSession } from '../../services/session'
import { submitJob } from '../../services/jobs'
import { roleTitle } from '../../services/presentation'
import { DocumentItem, Options, Run } from '../../services/types'

Page({
  data: {
    resumes: [] as DocumentItem[], jobs: [] as DocumentItem[], runs: [] as Run[],
    resumeIndex: 0, jobIndex: 0, jdSource: 0, jdText: '', research: false,
    loading: false, submitting: false, error: '', provider: '', maxChars: 30000,
    pendingId: '', pendingPayload: '',
    // L2 三段导航：0 岗位匹配 / 1 面试准备 / 2 学习计划
    activeTab: 0,
    tabs: ['岗位匹配', '面试准备', '学习计划'],
    steps: ['选择资料', '分析匹配', '查看报告'],
    initialLoading: true, pageError: '', hasMatch: false,
    emptyMatch: EMPTY_COPY.match, emptyMatchContext: EMPTY_COPY.matchContext,
    emptyInterview: EMPTY_COPY.interview, emptyLearning: EMPTY_COPY.learning,
    copy: ACTION_COPY, stateCopy: STATE_COPY,
  },
  async onShow() { if (!requireSession()) return; await this.refresh() },
  async onPullDownRefresh() {
    try { await this.refresh() } finally { wx.stopPullDownRefresh() }
  },
  retry() { this.setData({ initialLoading: true }); void this.refresh() },
  switchTab(e: WechatMiniprogram.TouchEvent) {
    this.setData({ activeTab: Number(e.currentTarget.dataset.index) })
  },
  goMatchTab() { this.setData({ activeTab: 0 }) },
  goKnowledge() { wx.switchTab({ url: '/pages/knowledge/index' }) },
  goInterviewQuestions() { wx.navigateTo({ url: '/pkg-flow/pages/plan/index?kind=interview' }) },
  goMockInterview() { wx.navigateTo({ url: '/pkg-flow/pages/mock-interview/index' }) },
  goLearningPlan() { wx.navigateTo({ url: '/pkg-flow/pages/plan/index?kind=learning' }) },
  viewResume() {
    const item = this.data.resumes[this.data.resumeIndex]
    if (item) wx.navigateTo({ url: '/pkg-flow/pages/document/index?id=' + encodeURIComponent(item.id) })
  },
  viewJob() {
    const item = this.data.jobs[this.data.jobIndex]
    if (item) wx.navigateTo({ url: '/pkg-flow/pages/document/index?id=' + encodeURIComponent(item.id) })
  },
  editJob() {
    const item = this.data.jobs[this.data.jobIndex]
    if (item) wx.navigateTo({ url: '/pkg-flow/pages/job-description/index?id=' + encodeURIComponent(item.id) })
  },
  switchToJdText() { this.setData({ jdSource: 0, error: '' }) },
  async refresh() {
    this.setData({ loading: true, pageError: '', error: '' })
    try {
      const [docs, runs, options] = await Promise.all([
        request<DocumentItem[]>('/documents'),
        request<Run[]>('/runs?task_type=match&limit=30'),
        request<Options>('/auth/options'),
      ])
      const ready = docs.filter(item => item.status === 'ready')
      this.setData({
        resumes: ready.filter(item => item.document_type === 'resume'),
        jobs: ready.filter(item => item.document_type === 'job_description'),
        runs: runs.map(run => ({
          ...run,
          label: labelOf(RUN_STATUS_NAMES, run.status),
          statusClass: run.status === 'completed' ? 'is-ok' : run.status === 'failed' ? 'is-bad' : '',
          displayTitle: roleTitle((run.result?.job_analysis as { job_title?: string })?.job_title || ((run.result?.current_report as { job_analysis?: { job_title?: string } })?.job_analysis?.job_title)),
          timeText: formatDate(run.created_at),
        })),
        hasMatch: runs.length > 0,
        provider: '混合检索 + 本地重排序',
        maxChars: options.jd_max_input_chars,
        initialLoading: false,
      })
    } catch (error) {
      this.setData({ pageError: errorMessage(error), initialLoading: false })
    } finally {
      this.setData({ loading: false })
    }
  },
  resumeChange(e: WechatMiniprogram.PickerChange) { this.setData({ resumeIndex: Number(e.detail.value) }) },
  jobChange(e: WechatMiniprogram.PickerChange) { this.setData({ jobIndex: Number(e.detail.value) }) },
  sourceChange(e: WechatMiniprogram.TouchEvent) { this.setData({ jdSource: Number(e.currentTarget.dataset.index), error: '' }) },
  input(e: WechatMiniprogram.Input) { this.setData({ jdText: e.detail.value, error: '' }) },
  researchChange(e: WechatMiniprogram.SwitchChange) { this.setData({ research: e.detail.value }) },
  upload() { wx.switchTab({ url: '/pages/knowledge/index' }) },
  async start() {
    if (this.data.submitting) return
    const resume = this.data.resumes[this.data.resumeIndex], job = this.data.jobs[this.data.jobIndex]
    if (!resume || (this.data.jdSource === 0 && !this.data.jdText.trim()) || (this.data.jdSource === 1 && !job)) {
      this.setData({ error: '请先选择简历，并补全岗位描述（直接输入正文或选择已上传文档）。' })
      return
    }
    const payload = { resume_document_id: resume.id, research_approved: this.data.research, ...(this.data.jdSource === 0 ? { jd_text: this.data.jdText.trim() } : { jd_document_id: job.id }) }
    const signature = JSON.stringify(payload)
    const id = this.data.pendingPayload === signature && this.data.pendingId ? this.data.pendingId : uuid()
    this.setData({ submitting: true, error: '', pendingId: id, pendingPayload: signature })
    try {
      const task = await submitJob('match', payload, id)
      this.setData({ pendingId: '', pendingPayload: '' })
      wx.navigateTo({ url: '/pkg-flow/pages/task/index?jobId=' + task.job_id })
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
