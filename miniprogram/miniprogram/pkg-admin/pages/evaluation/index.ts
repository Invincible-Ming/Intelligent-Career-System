import { apiBase } from '../../../config'
import { errorMessage, request } from '../../../services/api'
import { requireSession, session } from '../../../services/session'
import { EMPTY_COPY, EXPERIMENT_STATUS_NAMES, SEARCH_MODE_NAMES, labelOf } from '../../../services/constants'

interface Dataset {
  filename: string
  name: string
  case_count: number
  description: string
  label?: string
}
interface Experiment {
  experiment_id: string
  status: string
  progress: number
  report_path: string | null
  error: string | null
  shortId?: string
  name?: string
  statusText?: string
  statusClass?: string
  progressPct?: number
  running?: boolean
  completed?: boolean
}
interface EvalConfig {
  name: string
  defaultName: string
  searchModeIndex: number
  search: { top_k: number; search_mode: string; enable_reranker: boolean; reranker_top_k: number }
  reflection: { enable_reflection: boolean; max_iterations: number }
}
interface ConfigEvent {
  detail: { value: string | number | boolean }
  currentTarget: { dataset: { index: number | string; field?: string } }
}

Page({
  _checked: false,
  data: {
    loading: true,
    authorized: false,
    error: '',
    submitError: '',
    reportError: '',
    notice: '',
    datasets: [] as Dataset[],
    datasetIndex: 0,
    experiments: [] as Experiment[],
    runningAny: false,
    experimentNames: {} as Record<string, string>,
    emptyEvaluation: EMPTY_COPY.evaluation,
    experimentName: '',
    maxConcurrency: 5,
    timeoutSeconds: 120,
    variantCount: 0,
    configs: [] as EvalConfig[],
    searchModeKeys: [] as string[],
    searchModeLabels: [] as string[],
    submitting: false,
    reportOpen: false,
    reportLoading: false,
    reportPath: '',
    reportName: '',
    reportExperimentName: '',
    reportSize: '',
    reportUrl: '',
  },
  onShow() {
    if (!requireSession()) return
    if (!this._checked) {
      this._checked = true
      void this.checkAdmin()
    } else if (this.data.authorized) {
      void this.refresh()
    }
  },
  async onPullDownRefresh() {
    try { if (this.data.authorized) await this.refresh() } finally { wx.stopPullDownRefresh() }
  },
  defaultExperimentName(): string {
    const d = new Date(Date.now() + 8 * 60 * 60 * 1000)
    const pad = (n: number): string => String(n).padStart(2, '0')
    return `exp_${pad(d.getUTCMonth() + 1)}${pad(d.getUTCDate())}_${pad(d.getUTCHours())}${pad(d.getUTCMinutes())}`
  },
  newConfig(defaultName: string): EvalConfig {
    return {
      name: defaultName,
      defaultName,
      searchModeIndex: 0,
      search: { top_k: 5, search_mode: 'hybrid', enable_reranker: true, reranker_top_k: 5 },
      reflection: { enable_reflection: false, max_iterations: 2 },
    }
  },
  async checkAdmin() {
    // 后端 ExperimentConfig 仅接受 dense/bm25/hybrid；展示名统一取自 SEARCH_MODE_NAMES。
    const keys = ['hybrid', 'dense', 'bm25'].filter(key => SEARCH_MODE_NAMES[key])
    this.setData({
      loading: true,
      error: '',
      experimentName: this.defaultExperimentName(),
      searchModeKeys: keys,
      searchModeLabels: keys.map(key => SEARCH_MODE_NAMES[key]),
      configs: [this.newConfig('baseline')],
    })
    try {
      let isAdmin: boolean | undefined = session()?.user?.is_admin
      if (isAdmin === undefined) {
        const me = await request<{ is_admin: boolean }>('/auth/me')
        isAdmin = !!me.is_admin
      }
      this.setData({ authorized: !!isAdmin })
      if (isAdmin) await this.refresh()
      else this.setData({ loading: false })
    } catch (error) {
      this.setData({ loading: false, authorized: false, error: errorMessage(error) })
    }
  },
  async retry() {
    if (this.data.authorized) await this.refresh()
    else await this.checkAdmin()
  },
  async refresh() {
    this.setData({ error: '' })
    try {
      const [datasets, experiments] = await Promise.all([
        request<Dataset[]>('/evaluation/datasets'),
        request<Experiment[]>('/evaluation/experiments'),
      ])
      const rows = (datasets || []).map(item => ({ ...item, label: `${item.name}（${item.case_count} 条）` }))
      let datasetIndex = this.data.datasetIndex
      if (datasetIndex >= rows.length) datasetIndex = 0
      const names = this.data.experimentNames
      const list = (experiments || []).map(item => {
        const status = item.status || ''
        const pct = Math.max(0, Math.min(100, Math.round((item.progress || 0) * 100)))
        const running = status === 'running'
        const completed = status === 'completed'
        let statusClass = ''
        if (completed) statusClass = 'is-ok'
        else if (status === 'failed') statusClass = 'is-bad'
        else if (running || status === 'queued') statusClass = 'is-warn'
        return {
          ...item,
          shortId: item.experiment_id.slice(0, 8),
          name: names[item.experiment_id] || item.experiment_id.slice(0, 8),
          statusText: running ? `进行中 · ${pct}%` : labelOf(EXPERIMENT_STATUS_NAMES, status),
          statusClass,
          progressPct: pct,
          running,
          completed,
        }
      })
      this.setData({
        datasets: rows,
        datasetIndex,
        experiments: list,
        runningAny: list.some(row => row.running),
        loading: false,
      })
    } catch (error) {
      this.setData({ loading: false, error: errorMessage(error) })
    }
  },
  nameInput(e: WechatMiniprogram.Input) { this.setData({ experimentName: e.detail.value, submitError: '' }) },
  datasetChange(e: WechatMiniprogram.PickerChange) { this.setData({ datasetIndex: Number(e.detail.value), submitError: '' }) },
  concurrencyChange(e: WechatMiniprogram.SliderChange) { this.setData({ maxConcurrency: Number(e.detail.value) }) },
  timeoutChange(e: WechatMiniprogram.SliderChange) { this.setData({ timeoutSeconds: Number(e.detail.value) }) },
  variantCountChange(e: WechatMiniprogram.SliderChange) {
    const amount = Number(e.detail.value)
    const configs = this.data.configs.slice(0, amount + 1)
    while (configs.length < amount + 1) configs.push(this.newConfig('variant_' + configs.length))
    this.setData({ variantCount: amount, configs, submitError: '' })
  },
  updateConfig(index: number, updater: (config: EvalConfig) => EvalConfig) {
    const configs = this.data.configs.slice()
    const current = configs[index]
    if (!current) return
    configs[index] = updater({
      name: current.name,
      defaultName: current.defaultName,
      searchModeIndex: current.searchModeIndex,
      search: { ...current.search },
      reflection: { ...current.reflection },
    })
    this.setData({ configs })
  },
  configNameInput(e: ConfigEvent) {
    const index = Number(e.currentTarget.dataset.index)
    const value = String(e.detail.value)
    this.updateConfig(index, config => ({ ...config, name: value }))
  },
  configModeChange(e: ConfigEvent) {
    const index = Number(e.currentTarget.dataset.index)
    const modeIndex = Number(e.detail.value)
    const mode = this.data.searchModeKeys[modeIndex] || 'hybrid'
    this.updateConfig(index, config => ({
      ...config,
      searchModeIndex: modeIndex,
      search: { ...config.search, search_mode: mode },
    }))
  },
  configSlider(e: ConfigEvent) {
    const index = Number(e.currentTarget.dataset.index)
    const field = String(e.currentTarget.dataset.field || '')
    const value = Number(e.detail.value)
    this.updateConfig(index, config => {
      const next = { ...config, search: { ...config.search }, reflection: { ...config.reflection } }
      if (field === 'top_k') next.search.top_k = value
      else if (field === 'reranker_top_k') next.search.reranker_top_k = value
      else if (field === 'max_iterations') next.reflection.max_iterations = value
      return next
    })
  },
  configSwitch(e: ConfigEvent) {
    const index = Number(e.currentTarget.dataset.index)
    const field = String(e.currentTarget.dataset.field || '')
    const value = Boolean(e.detail.value)
    this.updateConfig(index, config => {
      const next = { ...config, search: { ...config.search }, reflection: { ...config.reflection } }
      if (field === 'enable_reranker') next.search.enable_reranker = value
      else if (field === 'enable_reflection') next.reflection.enable_reflection = value
      return next
    })
  },
  buildConfig(config: EvalConfig) {
    return {
      name: String(config.name || '').trim() || config.defaultName,
      search: {
        top_k: config.search.top_k,
        search_mode: config.search.search_mode,
        enable_reranker: config.search.enable_reranker,
        reranker_top_k: config.search.reranker_top_k,
      },
      reflection: {
        enable_reflection: config.reflection.enable_reflection,
        max_iterations: config.reflection.max_iterations,
      },
    }
  },
  async startExperiment() {
    if (this.data.submitting || !this.data.datasets.length || !this.data.configs[0]) return
    const dataset = this.data.datasets[this.data.datasetIndex]
    if (!dataset) return
    const safeName = String(this.data.experimentName || '').trim() || this.defaultExperimentName()
    const experimentConfig = {
      experiment_name: safeName,
      baseline: this.buildConfig(this.data.configs[0]),
      variants: this.data.configs.slice(1, this.data.variantCount + 1).map(config => this.buildConfig(config)),
      test_dataset_path: dataset.filename,
      max_concurrency: this.data.maxConcurrency,
      timeout_seconds: this.data.timeoutSeconds,
    }
    this.setData({ submitting: true, submitError: '', notice: '' })
    try {
      const created = await request<{ experiment_id: string }>(
        '/evaluation/experiments', 'POST', { experiment_config: experimentConfig },
      )
      this.setData({
        experimentNames: { ...this.data.experimentNames, [created.experiment_id]: safeName },
        notice: '实验已启动：' + safeName,
      })
      await this.refresh()
    } catch (error) {
      this.setData({ submitError: errorMessage(error) })
    } finally {
      this.setData({ submitting: false })
    }
  },
  async openReport(e: WechatMiniprogram.TouchEvent) {
    const path = String(e.currentTarget.dataset.path || '')
    const id = String(e.currentTarget.dataset.id || '')
    if (!path) return
    const parts = path.split(/[\\/]/)
    // 报告接口返回完整 HTML，小程序无法渲染 iframe；只读取信息并保留可在浏览器打开的链接。
    let base = ''
    try { base = apiBase() } catch (error) { base = '' }
    const reportUrl = base + '/evaluation/report?path=' + encodeURIComponent(path)
    this.setData({
      reportOpen: true,
      reportLoading: true,
      reportError: '',
      reportPath: path,
      reportName: parts[parts.length - 1] || path,
      reportExperimentName: this.data.experimentNames[id] || id.slice(0, 8),
      reportSize: '',
      reportUrl,
    })
    try {
      const result = await request<{ html: string }>('/evaluation/report?path=' + encodeURIComponent(path))
      const html = result.html || ''
      this.setData({ reportLoading: false, reportSize: (Math.round(html.length / 1024 * 10) / 10) + ' KB' })
    } catch (error) {
      this.setData({ reportLoading: false, reportError: errorMessage(error) })
    }
  },
  closeReport() {
    this.setData({
      reportOpen: false, reportLoading: false, reportError: '',
      reportPath: '', reportName: '', reportExperimentName: '', reportSize: '', reportUrl: '',
    })
  },
  copyReportLink() {
    if (!this.data.reportUrl) return
    wx.setClipboardData({ data: this.data.reportUrl, success: () => wx.showToast({ title: '报告链接已复制', icon: 'none' }) })
  },
  downloadReportHtml() {
    if (!this.data.reportUrl) return
    wx.setClipboardData({ data: this.data.reportUrl, success: () => wx.showToast({ title: '请在浏览器打开链接下载报告 HTML', icon: 'none', duration: 3000 }) })
  },
})
