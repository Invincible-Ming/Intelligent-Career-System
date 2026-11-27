import { errorMessage, request, uuid } from '../../../services/api'
import { requireSession } from '../../../services/session'
import { formatDate } from '../../../services/constants'
import { roleTitle } from '../../../services/presentation'

interface Feedback {
  score: number
  accuracy: number
  clarity: number
  structure: number
  comment: string
  strengths: string[]
  improvements: string[]
  example_answer: string
}
interface Turn {
  number: number
  question: string
  answer: string
  feedback: Feedback
}
interface PracticeQuestion { number: number; text: string; type: string }
interface Report {
  score: number | null
  answered: number
  total: number
  duration_seconds: number
  improvements: string[]
}
interface Practice {
  id: string
  title: string
  status: string
  version: number
  question_count: number
  answered_count: number
  created_at: string
  turns: Turn[]
  question: PracticeQuestion | null
  report: Report | null
}
interface HistoryRow {
  id: string
  title: string
  status: string
  answered_count: number
  question_count: number
  created_at: string
  statusText?: string
  timeText?: string
  active?: boolean
}
interface Bank { run_id: string; title: string; count: number }
interface RunRow {
  run_id: string
  display_title?: string
  result: { questions?: unknown[]; job_title?: string } | null
  created_at?: string
}

function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds || 0))
  const minutes = Math.floor(total / 60)
  const rest = total % 60
  return minutes ? `${minutes} 分 ${rest} 秒` : `${rest} 秒`
}

Page({
  _loaded: false,
  data: {
    view: 'home' as 'home' | 'session',
    loading: true,
    sessionLoading: false,
    error: '',
    answerError: '',
    history: [] as HistoryRow[],
    banks: [] as Bank[],
    bankIndex: 0,
    questionCount: 5,
    maxQuestionCount: 5,
    creating: false,
    startSignature: '',
    startRequestId: '',
    currentId: '',
    title: '',
    practice: null as Practice | null,
    question: null as PracticeQuestion | null,
    progressText: '第 1 题',
    progressPct: 0,
    questionNumber: 0,
    questionTotal: 0,
    terminal: false,
    answer: '',
    answerRequestId: '',
    submitting: false,
    feedbackTurn: null as Turn | null,
    report: null as Report | null,
    reportDuration: '',
    reportScoreText: '尚未作答',
    turns: [] as Turn[],
  },
  onShow() {
    if (!requireSession()) return
    if (!this._loaded) {
      this._loaded = true
      void this.loadHome(true, false)
    } else {
      void this.refresh()
    }
  },
  async onPullDownRefresh() {
    try { await this.refresh() } finally { wx.stopPullDownRefresh() }
  },
  async refresh() {
    if (this.data.view === 'session' && this.data.currentId) await this.loadSession(this.data.currentId, true)
    else await this.loadHome(false, false)
  },
  async loadHome(first: boolean, silent: boolean) {
    if (first) this.setData({ loading: true })
    if (!silent) this.setData({ error: '' })
    try {
      const [history, runs] = await Promise.all([
        request<HistoryRow[]>('/interview-sessions'),
        request<RunRow[]>('/runs?task_type=interview&status=completed&limit=20'),
      ])
      const rows = (history || []).map(row => ({
        ...row,
        statusText: row.status === 'active' ? '进行中' : '已结束',
        active: row.status === 'active',
        timeText: formatDate(row.created_at),
      }))
      const banks = (runs || [])
        .filter(run => Array.isArray(run.result?.questions) && (run.result?.questions?.length || 0) > 0)
        .map(run => {
          const result = run.result || {}
          const count = (result.questions || []).length
          const dateText = formatDate(run.created_at).slice(0, 10)
          return {
            run_id: run.run_id,
            title: `${roleTitle(run.display_title || result.job_title, '目标岗位')} · ${dateText}`,
            count,
          }
        })
      let bankIndex = this.data.bankIndex
      if (bankIndex >= banks.length) bankIndex = 0
      const max = banks.length ? banks[bankIndex].count : 5
      const count = Math.max(1, Math.min(this.data.questionCount || 5, max))
      this.setData({
        history: rows, banks, bankIndex,
        maxQuestionCount: max, questionCount: count,
        loading: false,
      })
    } catch (error) {
      this.setData({ loading: false, error: silent ? this.data.error : errorMessage(error) })
    }
  },
  async loadSession(id: string, keepAnswer: boolean) {
    this.setData({ sessionLoading: true, error: '' })
    try {
      const practice = await request<Practice>('/interview-sessions/' + encodeURIComponent(id))
      this.applyPractice(practice, keepAnswer)
    } catch (error) {
      this.setData({ sessionLoading: false, error: errorMessage(error) })
    }
  },
  applyPractice(practice: Practice, keepAnswer: boolean) {
    const terminal = practice.status !== 'active'
    const turns = practice.turns || []
    const question = practice.question
    const total = practice.question_count || 0
    const number = question ? question.number : total
    const progressPct = total > 0 ? Math.round((number / total) * 100) : 0
    const report = practice.report
    this.setData({
      view: 'session',
      sessionLoading: false,
      error: '',
      answerError: '',
      currentId: practice.id,
      title: practice.title,
      practice,
      question,
      progressText: question ? `第 ${number} / ${total} 题` : '练习报告',
      progressPct,
      questionNumber: number,
      questionTotal: total,
      terminal,
      turns,
      feedbackTurn: terminal ? null : (turns.length ? turns[turns.length - 1] : null),
      report,
      reportDuration: report ? formatDuration(report.duration_seconds) : '',
      // A finished practice with no answers returns score = null (and older
      // records may omit the field), so both have to read as "尚未作答".
      reportScoreText: report && typeof report.score === 'number' ? String(report.score) : '尚未作答',
      answer: keepAnswer ? this.data.answer : '',
      answerRequestId: keepAnswer ? this.data.answerRequestId : '',
    })
  },
  bankChange(e: WechatMiniprogram.PickerChange) {
    const bankIndex = Number(e.detail.value)
    const max = this.data.banks[bankIndex]?.count || 1
    this.setData({
      bankIndex,
      maxQuestionCount: max,
      questionCount: Math.min(this.data.questionCount, max),
      startSignature: '',
      startRequestId: '',
    })
  },
  countChange(e: WechatMiniprogram.SliderChange) {
    this.setData({ questionCount: Number(e.detail.value), startSignature: '', startRequestId: '' })
  },
  goPlan() {
    wx.navigateTo({ url: '/pkg-flow/pages/plan/index?kind=interview' })
  },
  async startPractice() {
    if (this.data.creating) return
    const bank = this.data.banks[this.data.bankIndex]
    if (!bank) return
    const signature = bank.run_id + ':' + this.data.questionCount
    const requestId = this.data.startSignature === signature && this.data.startRequestId
      ? this.data.startRequestId : uuid()
    this.setData({ creating: true, error: '', startSignature: signature, startRequestId: requestId })
    try {
      const practice = await request<Practice>('/interview-sessions', 'POST', {
        request_id: requestId,
        plan_run_id: bank.run_id,
        question_count: this.data.questionCount,
      })
      this.setData({ startSignature: '', startRequestId: '' })
      this.applyPractice(practice, false)
      void this.loadHome(false, true)
    } catch (error) {
      this.setData({ error: errorMessage(error) })
    } finally {
      this.setData({ creating: false })
    }
  },
  openHistory(e: WechatMiniprogram.TouchEvent) {
    const id = String(e.currentTarget.dataset.id || '')
    if (!id) return
    this.setData({
      view: 'session', sessionLoading: true, error: '', currentId: id,
      answer: '', answerRequestId: '',
    })
    void this.loadSession(id, false)
  },
  goHome() {
    this.setData({
      view: 'home', sessionLoading: false, error: '', answerError: '',
      currentId: '', terminal: false, feedbackTurn: null, report: null,
      turns: [], answer: '', answerRequestId: '',
    })
    void this.loadHome(false, false)
  },
  answerInput(e: WechatMiniprogram.Input) {
    this.setData({ answer: e.detail.value, answerRequestId: '', answerError: '' })
  },
  async submitAnswer() {
    if (this.data.submitting || this.data.terminal) return
    const answer = String(this.data.answer || '').trim()
    if (!answer || answer.length > 4000) {
      this.setData({ answerError: '请填写回答，且控制在 4000 字以内。' })
      return
    }
    const practice = this.data.practice
    if (!practice) return
    // 同一题、同一回答重复提交时复用编号，后端据此返回已保存的点评。
    const requestId = this.data.answerRequestId || uuid()
    this.setData({ submitting: true, error: '', answerError: '', answerRequestId: requestId })
    try {
      const result = await request<Practice>(
        '/interview-sessions/' + encodeURIComponent(practice.id) + '/answers',
        'POST',
        { request_id: requestId, version: practice.version, answer },
      )
      this.applyPractice(result, false)
      void this.loadHome(false, true)
    } catch (error) {
      this.setData({ error: errorMessage(error) })
    } finally {
      this.setData({ submitting: false })
    }
  },
  async finishPractice() {
    const id = this.data.currentId
    if (!id || this.data.submitting) return
    this.setData({ submitting: true, error: '', answerError: '' })
    try {
      const result = await request<Practice>(
        '/interview-sessions/' + encodeURIComponent(id) + '/finish', 'POST',
      )
      this.applyPractice(result, true)
      void this.loadHome(false, true)
    } catch (error) {
      this.setData({ error: errorMessage(error) })
    } finally {
      this.setData({ submitting: false })
    }
  },
})
