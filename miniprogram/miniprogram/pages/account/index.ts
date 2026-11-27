import { errorMessage, notifyError, request } from '../../services/api'
import { clearSession, requireSession, session } from '../../services/session'
import { CreditEntry, Wallet } from '../../services/types'
import { entryLabel } from '../../services/credit-labels'
import {
  CREDIT_KIND_NAMES, CREDIT_STATUS_NAMES, OPERATION_NAMES,
  EMPTY_COPY, ACTION_COPY, STATE_COPY, labelOf, formatShort,
} from '../../services/constants'

/** 与网页端点数显示一致：三位小数，去掉末尾多余的 0。 */
function points(value: number): string {
  return value.toFixed(3).replace(/\.?0+$/, '')
}

const kindOptions = [
  { id: 'all', label: '全部类型' },
  ...Object.keys(CREDIT_KIND_NAMES).map(id => ({ id, label: labelOf(CREDIT_KIND_NAMES, id) })),
]
const statusOptions = [
  { id: 'all', label: '全部状态' },
  ...Object.keys(CREDIT_STATUS_NAMES).map(id => ({ id, label: labelOf(CREDIT_STATUS_NAMES, id) })),
]
const kindLabels = kindOptions.map(option => option.label)
const statusLabels = statusOptions.map(option => option.label)

const aboutLines = [
  '- 智能对话：梳理思路，解答求职问题',
  '- 知识库：整理资料，随时检索',
  '- 岗位匹配：看清优势、差距与改进方向',
  '- 面试准备与学习计划：让下一步更具体',
]

/** 后端 entry_response 的字段比 CreditEntry 多，这里补齐详情页需要的部分。 */
type CreditExtra = CreditEntry & {
  model?: string | null
  reserved?: number
  balance_after?: number | null
  usage_source?: string | null
}
interface DetailRow { key: string; value: string }
interface LedgerRow extends CreditExtra {
  label: string; pointsText: string; timeText: string; statusLabel: string
  detailRows: DetailRow[]
}

function detailRows(entry: CreditExtra): DetailRow[] {
  const rows: DetailRow[] = [
    { key: '用途', value: entry.operation ? labelOf(OPERATION_NAMES, entry.operation) : '—' },
  ]
  if (entry.model) rows.push({ key: '模型', value: String(entry.model) })
  if (entry.kind === 'usage') {
    rows.push({ key: '输入 Token', value: String(entry.input_tokens ?? 0) })
    rows.push({ key: '输出 Token', value: String(entry.output_tokens ?? 0) })
  }
  if (entry.balance_after != null) rows.push({ key: '结算后余额', value: points(entry.balance_after) + ' 分' })
  if (entry.status === 'pending') rows.push({ key: '本次预留', value: points(entry.reserved ?? 0) + ' 分，结束后按实际用量结算。' })
  if (entry.note) rows.push({ key: '发放原因', value: entry.note })
  if (entry.actor_username) rows.push({ key: '操作管理员', value: entry.actor_username })
  rows.push({ key: '状态', value: labelOf(CREDIT_STATUS_NAMES, entry.status) })
  return rows
}

function ledgerRow(entry: CreditExtra): LedgerRow {
  return {
    ...entry,
    label: entryLabel(entry),
    pointsText: (entry.points > 0 ? '+' : '') + points(entry.points),
    timeText: formatShort(entry.created_at),
    statusLabel: labelOf(CREDIT_STATUS_NAMES, entry.status),
    detailRows: detailRows(entry),
  }
}

Page({
  data: {
    username: '', initial: '',
    wallet: null as Wallet | null, available: '—', balanceText: '0', reservedText: '0',
    entries: [] as LedgerRow[], hasMore: false, offset: 0, pageNo: 1,
    loading: false, checking: false, error: '',
    entriesLoading: false, entriesError: '',
    usage: { daily_used: 0, daily_limit: 0, minute_used: 0, minute_limit: 0 },
    isAdmin: false,
    rulesOpen: false, aboutOpen: false, ledgerOpen: false, filterOpen: false,
    kindOptions, statusOptions, kindLabels, statusLabels, kindIndex: 0, statusIndex: 0,
    expandedId: '', ruleCaption: '',
    aboutLines,
    emptyCredits: EMPTY_COPY.credits,
    emptyCreditsFiltered: EMPTY_COPY.creditsFiltered,
    actionCopy: ACTION_COPY, stateCopy: STATE_COPY,
  },
  async onShow() {
    if (!requireSession()) return
    const username = session()?.user.username || ''
    this.setData({ username, initial: username.slice(0, 1).toUpperCase() })
    await this.refresh()
  },
  async onPullDownRefresh() {
    try { await this.refresh() } finally { wx.stopPullDownRefresh() }
  },
  async refresh() {
    this.setData({ loading: true, error: '' })
    try {
      const [wallet, usage] = await Promise.all([
        request<Wallet>('/credits/me'),
        request<{ is_admin: boolean; generation_daily: { used: number; limit: number } | null; generation_minute: { used: number; limit: number } | null }>('/auth/usage'),
      ])
      this.setData({
        wallet,
        available: points(wallet.available),
        balanceText: points(wallet.balance),
        reservedText: points(wallet.reserved),
        ruleCaption: '初始赠送 ' + points(wallet.rules.initial_points) + ' 分 · 输入与输出合计每千 Token '
          + points(wallet.rules.points_per_1000_tokens) + ' 分 · 签到每天北京时间 00:00 更新',
        isAdmin: usage.is_admin,
        usage: {
          daily_used: usage.generation_daily?.used || 0, daily_limit: usage.generation_daily?.limit || 0,
          minute_used: usage.generation_minute?.used || 0, minute_limit: usage.generation_minute?.limit || 0,
        },
      })
      await this.loadEntries(0)
    } catch (error) { this.setData({ error: errorMessage(error) }) }
    finally { this.setData({ loading: false }) }
  },
  async loadEntries(offset: number) {
    this.setData({ entriesLoading: true, entriesError: '' })
    try {
      const kind = kindOptions[this.data.kindIndex].id
      const status = statusOptions[this.data.statusIndex].id
      let url = '/credits/entries?limit=20&offset=' + offset
      if (kind !== 'all') url += '&kind=' + encodeURIComponent(kind)
      if (status !== 'all') url += '&status=' + encodeURIComponent(status)
      const result = await request<{ items: CreditEntry[]; has_more: boolean }>(url)
      this.setData({
        entries: result.items.map(item => ledgerRow(item as CreditExtra)),
        hasMore: result.has_more, offset, pageNo: Math.floor(offset / 20) + 1, expandedId: '',
      })
    } catch (error) { this.setData({ entriesError: errorMessage(error) }) }
    finally { this.setData({ entriesLoading: false }) }
  },
  reloadEntries() { void this.loadEntries(this.data.offset) },
  prevPage() {
    if (this.data.entriesLoading || this.data.offset <= 0) return
    void this.loadEntries(Math.max(0, this.data.offset - 20))
  },
  nextPage() {
    if (this.data.entriesLoading || !this.data.hasMore) return
    void this.loadEntries(this.data.offset + 20)
  },
  toggleFilter() { this.setData({ filterOpen: !this.data.filterOpen }) },
  async kindChange(e: WechatMiniprogram.PickerChange) {
    const index = Number(e.detail.value)
    if (index === this.data.kindIndex) return
    this.setData({ kindIndex: index, offset: 0, pageNo: 1, expandedId: '' })
    await this.loadEntries(0)
  },
  async statusChange(e: WechatMiniprogram.PickerChange) {
    const index = Number(e.detail.value)
    if (index === this.data.statusIndex) return
    this.setData({ statusIndex: index, offset: 0, pageNo: 1, expandedId: '' })
    await this.loadEntries(0)
  },
  toggleEntry(e: WechatMiniprogram.TouchEvent) {
    const id = String(e.currentTarget.dataset.id)
    this.setData({ expandedId: this.data.expandedId === id ? '' : id })
  },
  async checkIn() {
    if (this.data.checking || this.data.wallet?.checked_in_today) return
    this.setData({ checking: true })
    try {
      const result = await request<{ awarded: boolean }>('/credits/check-in', 'POST')
      wx.showToast({ title: result.awarded ? '签到成功' : '今天已经签过到了', icon: result.awarded ? 'success' : 'none' })
      await this.refresh()
    } catch (error) { notifyError(error) }
    finally { this.setData({ checking: false }) }
  },
  toggleLedger() { this.setData({ ledgerOpen: !this.data.ledgerOpen, rulesOpen: false, aboutOpen: false, filterOpen: false }) },
  toggleRules() { this.setData({ rulesOpen: !this.data.rulesOpen, ledgerOpen: false, aboutOpen: false }) },
  toggleAbout() { this.setData({ aboutOpen: !this.data.aboutOpen, rulesOpen: false, ledgerOpen: false }) },
  manageCredits() { if (this.data.isAdmin) wx.navigateTo({ url: '/pkg-admin/pages/credit-admin/index' }) },
  openEvaluation() { if (this.data.isAdmin) wx.navigateTo({ url: '/pkg-admin/pages/evaluation/index' }) },
  async logout() {
    const response = await wx.showModal({ title: '退出登录', content: '确定退出当前账号吗？', confirmText: '退出' })
    if (!response.confirm) return
    try { await request('/auth/logout', 'POST') } catch (_) { /* Local sign-out is still possible when offline. */ }
    clearSession()
    wx.reLaunch({ url: '/pkg-flow/pages/login/index' })
  },
})
