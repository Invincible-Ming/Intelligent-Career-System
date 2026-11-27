import { download, errorMessage, notifyError, request, upload } from '../../services/api'
import { requireSession, updateUser } from '../../services/session'
import { fileExtension } from '../../services/presentation'
import { DocumentItem, DocumentPage, Options, SearchResult, User } from '../../services/types'
import {
  DOCUMENT_TYPE_NAMES, DOCUMENT_STATUS_NAMES, PROCESSING_STAGE_NAMES, SEARCH_MODE_NAMES,
  EMPTY_COPY, ACTION_COPY, STATE_COPY, labelOf, formatDate, formatDateTime,
} from '../../services/constants'

// 后端仍在使用的历史阶段值；以 constants 的阶段名为底，补齐后用于卡片状态展示。
const stageNames: Record<string, string> = {
  ...PROCESSING_STAGE_NAMES,
  queued: '排队中', ocr: '识别扫描页', retrying: '等待自动重试', completed: '已完成',
}
const pageSize = 12
const topKLabels = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '10']
const typeGroups: Record<string, string> = {
  PDF: 'pdf', MD: 'word', TXT: 'word', DOC: 'word', DOCX: 'word',
  XLS: 'sheet', XLSX: 'sheet', CSV: 'sheet', PPT: 'slides', PPTX: 'slides',
  PNG: 'image', JPG: 'image', JPEG: 'image', WEBP: 'image', GIF: 'image',
}
interface FileRow extends DocumentItem {
  extension: string; timeText: string; typeClass: string
  statusLabel: string; statusClass: string; selected: boolean
}
interface DetailRow { key: string; value: string }
interface DocumentDetail extends DocumentItem {
  size_bytes?: number | null; preview_available?: boolean
}

function fileSize(value?: number | null): string {
  if (value == null) return '未知'
  return value >= 1024 * 1024 ? (value / 1024 / 1024).toFixed(2) + ' MB' : (value / 1024).toFixed(1) + ' KB'
}
function documentDetailRows(detail: DocumentDetail): DetailRow[] {
  const rows: DetailRow[] = [
    { key: '文件名', value: detail.filename },
    { key: '文档类型', value: labelOf(DOCUMENT_TYPE_NAMES, detail.document_type, '文件') },
    { key: '文件大小', value: fileSize(detail.size_bytes) },
    { key: '上传时间', value: formatDateTime(detail.created_at) },
    { key: '处理状态', value: labelOf(DOCUMENT_STATUS_NAMES, detail.status) },
  ]
  if (detail.error_message) rows.push({ key: '错误信息', value: detail.error_message })
  rows.push({ key: '可预览正文', value: detail.preview_available ? '是' : '否' })
  rows.push({ key: '检索分块', value: String(detail.chunk_count ?? 0) })
  return rows
}
function fileRow(item: DocumentItem): FileRow {
  const extension = fileExtension(item.filename)
  const stage = item.processing_stage || ''
  return {
    ...item,
    label: labelOf(DOCUMENT_TYPE_NAMES, item.document_type, '文件'),
    statusLabel: stageNames[stage] || labelOf(DOCUMENT_STATUS_NAMES, item.status),
    statusClass: item.status === 'ready' ? 'is-ok' : item.status === 'failed' ? 'is-bad' : 'is-warn',
    extension,
    typeClass: 'file-type--' + (typeGroups[extension] || 'default'),
    timeText: formatDate(item.created_at),
    selected: false,
  }
}
function activeFile(item: DocumentItem): boolean {
  return item.status === 'processing' || ['queued', 'parsing', 'ocr', 'chunking', 'indexing', 'retrying'].includes(item.processing_stage || '')
}
const categories = [
  { id: 'all', label: '全部' }, { id: 'resume', label: '简历' },
  { id: 'job_description', label: '岗位' }, { id: 'knowledge', label: '知识' },
]

Page({
  _choosing: false,
  _visible: false,
  _poll: 0 as ReturnType<typeof setTimeout> | 0,
  _refreshing: false,
  _viewVersion: 0,
  _fileVersion: 0,
  _publicVersion: 0,
  _detailVersion: 0,
  _queryTimer: 0 as ReturnType<typeof setTimeout> | 0,
  _publicTimer: 0 as ReturnType<typeof setTimeout> | 0,
  data: {
    isAdmin: false,
    publicDocuments: [] as FileRow[], publicLoading: false,
    documents: [] as FileRow[], visibleDocuments: [] as FileRow[],
    filePage: 1, filePages: 1, fileTotal: 0, publicPage: 1, publicPages: 1, publicTotal: 0,
    filters: categories, filter: 'all',
    tab: 'files', expandedId: '', detailId: '',
    detailRows: [] as DetailRow[], detailError: '', detailLoadingId: '',
    busyFileId: '', busyAction: '',
    bulkMode: false, selectedCount: 0, deleting: false,
    results: [] as SearchResult[], query: '', searched: false,
    loading: false, uploading: false, searching: false,
    error: '', accountError: '',
    typeLabels: ['知识资料', '简历', '岗位描述'], typeIndex: 0, maxMb: 20,
    addOpen: false,
    fileQuery: '', publicQuery: '', filesFiltered: false, publicFiltered: false,
    topKLabels, topKIndex: 4,
    searchModeName: labelOf(SEARCH_MODE_NAMES, 'hybrid'),
    emptyDocuments: EMPTY_COPY.documents, emptyDocumentsFiltered: EMPTY_COPY.documentsFiltered,
    emptyPublic: EMPTY_COPY.public, emptyPublicFiltered: EMPTY_COPY.publicFiltered,
    emptySearch: EMPTY_COPY.search,
    actionCopy: ACTION_COPY, stateCopy: STATE_COPY, searchLoadingText: '正在执行检索…',
  },
  async onShow() {
    this._visible = true; this._viewVersion++; this._refreshing = false
    if (!requireSession()) return
    await Promise.all([this.refresh(), this.loadAccount()])
  },
  async onPullDownRefresh() {
    try {
      if (this.data.tab === 'search') await this.loadAccount()
      else await this.refresh()
    } finally { wx.stopPullDownRefresh() }
  },
  onHide() { this.stopPolling() },
  onUnload() {
    this.stopPolling()
    if (this._queryTimer) clearTimeout(this._queryTimer)
    if (this._publicTimer) clearTimeout(this._publicTimer)
  },
  clearPoll() { if (this._poll) clearTimeout(this._poll); this._poll = 0 },
  stopPolling() {
    this._visible = false; this._viewVersion++; this._fileVersion++; this._publicVersion++
    this._refreshing = false; this.clearPoll()
  },
  schedulePolling() {
    this.clearPoll()
    if (this._visible && this.data.tab === 'files' && !this.data.loading && !this._refreshing && this.data.documents.some(activeFile))
      this._poll = setTimeout(() => { this._poll = 0; if (this._visible) void this.refresh(true) }, 3000)
  },
  async loadAccount() {
    const version = this._viewVersion
    try {
      const [options, user] = await Promise.all([request<Options>('/auth/options'), request<User>('/auth/me')])
      if (version !== this._viewVersion) return
      updateUser(user)
      this.setData({
        isAdmin: user.is_admin,
        maxMb: options.max_upload_size_mb,
        searchModeName: labelOf(SEARCH_MODE_NAMES, 'hybrid'),
        accountError: '',
      })
    } catch (error) { if (version === this._viewVersion) this.setData({ accountError: errorMessage(error) }) }
  },
  async refresh(quiet = false) {
    if (quiet) return this.pollStatuses()
    if (this.data.tab === 'public') return this.loadPublic()
    if (this.data.tab === 'files') return this.loadFiles()
  },
  async refreshFiles() { await this.loadFiles() },
  retry() {
    if (this.data.tab === 'public') void this.refreshPublic()
    else if (this.data.tab === 'search') void this.search()
    else void this.refreshFiles()
  },
  async loadFiles(page?: number) {
    const requestedPage = page ?? this.data.filePage
    const version = ++this._fileVersion, view = this._viewVersion
    this._refreshing = false; this.clearPoll()
    this.setData({ loading: true, error: '', expandedId: '', detailId: '', detailRows: [], detailError: '', detailLoadingId: '' })
    try {
      const url = '/documents/page?page=' + requestedPage + '&page_size=' + pageSize
        + '&query=' + encodeURIComponent(this.data.fileQuery.trim())
        + '&document_type=' + encodeURIComponent(this.data.filter)
      const result = await request<DocumentPage>(url)
      if (version !== this._fileVersion || view !== this._viewVersion) return
      const documents = result.items.map(fileRow)
      this.setData({ documents, visibleDocuments: documents, filePage: result.page, filePages: result.pages, fileTotal: result.total, selectedCount: 0 })
    } catch (error) { if (version === this._fileVersion && view === this._viewVersion) this.setData({ error: errorMessage(error) }) }
    finally { if (version === this._fileVersion && view === this._viewVersion) { this.setData({ loading: false }); this.schedulePolling() } }
  },
  async pollStatuses() {
    if (this._refreshing || this.data.loading || !this._visible || this.data.tab !== 'files') return
    const active = this.data.documents.filter(activeFile)
    if (!active.length) return
    const version = this._fileVersion, view = this._viewVersion
    this._refreshing = true
    try {
      const query = active.map(item => 'document_ids=' + encodeURIComponent(item.id)).join('&')
      const updates = await request<Partial<DocumentItem>[]>('/documents/status?' + query)
      if (version !== this._fileVersion || view !== this._viewVersion) return
      const byId = new Map(updates.map(item => [item.id, item]))
      // A deletion in another client changes totals and may remove the last page.
      if (active.some(item => !byId.has(item.id))) { await this.loadFiles(); return }
      const documents = this.data.documents.map(item => {
        const row = fileRow({ ...item, ...byId.get(item.id) })
        return { ...row, selected: item.selected }
      })
      this.setData({ documents, visibleDocuments: documents })
    } catch (error) { if (version === this._fileVersion && view === this._viewVersion) this.setData({ error: errorMessage(error) }) }
    finally { if (version === this._fileVersion && view === this._viewVersion) { this._refreshing = false; this.schedulePolling() } }
  },
  async tabChange(e: WechatMiniprogram.TouchEvent) {
    const tab = String(e.currentTarget.dataset.tab)
    if (tab === this.data.tab) return
    this._fileVersion++; this._publicVersion++; this._refreshing = false; this.clearPoll()
    this.setData({
      tab, error: '', loading: false, publicLoading: false, expandedId: '', detailId: '',
      addOpen: false, bulkMode: false, selectedCount: 0,
    })
    await this.refresh()
  },
  async loadPublic(page?: number) {
    const requestedPage = page ?? this.data.publicPage
    const version = ++this._publicVersion, view = this._viewVersion
    this.setData({ publicLoading: true, error: '' })
    try {
      const result = await request<DocumentPage>('/knowledge/public-documents/page?page=' + requestedPage
        + '&page_size=' + pageSize + '&query=' + encodeURIComponent(this.data.publicQuery.trim()))
      if (version !== this._publicVersion || view !== this._viewVersion) return
      this.setData({ publicDocuments: result.items.map(fileRow), publicPage: result.page, publicPages: result.pages, publicTotal: result.total })
    } catch (error) { if (version === this._publicVersion && view === this._viewVersion) this.setData({ error: errorMessage(error) }) }
    finally { if (version === this._publicVersion && view === this._viewVersion) this.setData({ publicLoading: false }) }
  },
  async refreshPublic() { await this.loadPublic() },
  async turnPage(e: WechatMiniprogram.TouchEvent) {
    const delta = Number(e.currentTarget.dataset.delta)
    if (delta !== 1 && delta !== -1) return
    if (this.data.tab === 'files') {
      const page = this.data.filePage + delta
      if (this.data.loading || page < 1 || page > this.data.filePages) return
      this.setData({ filePage: page, documents: [], visibleDocuments: [], expandedId: '', detailId: '' })
      await this.loadFiles(page)
    } else if (this.data.tab === 'public') {
      const page = this.data.publicPage + delta
      if (this.data.publicLoading || page < 1 || page > this.data.publicPages) return
      this.setData({ publicPage: page, publicDocuments: [] })
      await this.loadPublic(page)
    }
  },
  async downloadPublic(e: WechatMiniprogram.TouchEvent) { try { await download(String(e.currentTarget.dataset.id)) } catch (error) { notifyError(error) } },
  async filterChange(e: WechatMiniprogram.TouchEvent) {
    const filter = String(e.currentTarget.dataset.id)
    if (filter === this.data.filter || !categories.some(item => item.id === filter)) return
    this.setData({
      filter, filePage: 1, filePages: 1, fileTotal: 0, documents: [], visibleDocuments: [], expandedId: '',
      filesFiltered: filter !== 'all' || !!this.data.fileQuery.trim(),
    })
    await this.loadFiles(1)
  },
  fileQueryInput(e: WechatMiniprogram.Input) {
    const value = e.detail.value
    this.setData({ fileQuery: value, filesFiltered: !!value.trim() || this.data.filter !== 'all' })
    if (this._queryTimer) clearTimeout(this._queryTimer)
    this._queryTimer = setTimeout(() => { this._queryTimer = 0; void this.loadFiles(1) }, 350)
  },
  publicQueryInput(e: WechatMiniprogram.Input) {
    const value = e.detail.value
    this.setData({ publicQuery: value, publicFiltered: !!value.trim() })
    if (this._publicTimer) clearTimeout(this._publicTimer)
    this._publicTimer = setTimeout(() => { this._publicTimer = 0; void this.loadPublic(1) }, 350)
  },
  toggleAdd() { this.setData({ addOpen: !this.data.addOpen }) },
  topKChange(e: WechatMiniprogram.PickerChange) {
    const index = Number(e.detail.value)
    if (index !== this.data.topKIndex) this.setData({ topKIndex: index })
  },
  input(e: WechatMiniprogram.Input) { this.setData({ query: e.detail.value }) },
  async chooseUpload() {
    if (this.data.uploading || this._choosing) return
    this._choosing = true
    try {
      const choice = await wx.showActionSheet({ itemList: this.data.typeLabels.map(label => '上传' + label) }).catch(() => null)
      if (!choice) return
      this.setData({ typeIndex: choice.tapIndex })
      await this.chooseFile()
    } finally { this._choosing = false }
  },
  pasteJob() { wx.navigateTo({ url: '/pkg-flow/pages/job-description/index' }) },
  async batchUpload() {
    if (this.data.uploading) return
    try {
      const choice = await wx.chooseMessageFile({
        count: 20, type: 'file',
        extension: ['pdf', 'docx', 'txt', 'md', 'xlsx', 'xls', 'csv', 'png', 'jpg', 'jpeg', 'webp'],
      }).catch(() => null)
      if (!choice?.tempFiles.length) return
      this.setData({ uploading: true, error: '', addOpen: false })
      let accepted = 0
      for (const file of choice.tempFiles) {
        if (file.size > this.data.maxMb * 1024 * 1024) { notifyError(new Error('文件不能超过 ' + this.data.maxMb + ' MB')); continue }
        try { await upload(file.path, 'knowledge', file.name); accepted++ } catch (error) { notifyError(error) }
      }
      wx.showToast({ title: '已接收 ' + accepted + ' 份，后台处理进度会自动更新', icon: 'none' })
      this._publicVersion++
      this.setData({ tab: 'files', filter: 'all', fileQuery: '', filesFiltered: false, filePage: 1, publicLoading: false })
      await this.loadFiles(1)
    } catch (error) { this.setData({ error: errorMessage(error) }) }
    finally { this.setData({ uploading: false }) }
  },
  async chooseFile() {
    if (this.data.uploading) return
    const type = ['knowledge', 'resume', 'job_description'][this.data.typeIndex]
    try {
      const choice = await wx.chooseMessageFile({ count: 1, type: 'file', extension: ['pdf', 'docx', 'txt', 'md', 'xlsx', 'xls', 'csv', 'png', 'jpg', 'jpeg', 'webp'] }).catch(() => null)
      if (!choice?.tempFiles.length) return
      const file = choice.tempFiles[0]
      if (file.size > this.data.maxMb * 1024 * 1024) { notifyError(new Error('文件不能超过 ' + this.data.maxMb + ' MB')); return }
      this.setData({ uploading: true, error: '' })
      const result = await upload(file.path, type, file.name)
      wx.showToast({ title: result.deduplicated ? '已复用相同文件' : '已上传到资料库，后台处理进度会自动更新', icon: 'none' })
      this._publicVersion++
      this.setData({ tab: 'files', filter: 'all', fileQuery: '', filesFiltered: false, filePage: 1, publicLoading: false, addOpen: false })
      await this.loadFiles(1)
    } catch (error) { this.setData({ error: errorMessage(error) }) } finally { this.setData({ uploading: false }) }
  },
  async search() {
    if (this.data.searching) return
    if (!this.data.query.trim()) { wx.showToast({ title: '请输入检索问题', icon: 'none' }); return }
    this.setData({ searching: true, error: '', results: [], searched: false })
    try {
      const rows = await request<SearchResult[]>('/search/hybrid', 'POST', {
        query: this.data.query.trim(), top_k: Number(this.data.topKLabels[this.data.topKIndex]),
      })
      const processed = (rows || []).map(r => ({ ...r, scoreText: typeof r.score === 'number' ? r.score.toFixed(4) : '' }))
      this.setData({ results: processed, searched: true })
    } catch (error) { this.setData({ error: errorMessage(error) }) }
    finally { this.setData({ searching: false }) }
  },
  preview(e: WechatMiniprogram.TouchEvent) {
    if (!/^[0-9a-f-]{36}$/.test(String(e.currentTarget.dataset.id))) { wx.showToast({ title: '外部资料正文已显示在检索结果中', icon: 'none' }); return }
    wx.navigateTo({ url: '/pkg-flow/pages/document/index?id=' + encodeURIComponent(String(e.currentTarget.dataset.id)) })
  },
  editJob(e: WechatMiniprogram.TouchEvent) {
    wx.navigateTo({ url: '/pkg-flow/pages/job-description/index?id=' + encodeURIComponent(String(e.currentTarget.dataset.id)) })
  },
  manage(e: WechatMiniprogram.TouchEvent) {
    const id = String(e.currentTarget.dataset.id)
    this.setData({ expandedId: this.data.expandedId === id ? '' : id })
  },
  async viewDetails(e: WechatMiniprogram.TouchEvent) {
    const id = String(e.currentTarget.dataset.id)
    if (this.data.detailId === id && !this.data.detailError) { this.setData({ detailId: '', detailRows: [], detailError: '' }); return }
    const version = ++this._detailVersion
    this.setData({ detailId: id, detailRows: [], detailError: '', detailLoadingId: id })
    try {
      const detail = await request<DocumentDetail>('/documents/' + encodeURIComponent(id))
      if (version !== this._detailVersion) return
      this.setData({ detailRows: documentDetailRows(detail), detailLoadingId: '' })
    } catch (error) {
      if (version !== this._detailVersion) return
      this.setData({ detailError: errorMessage(error), detailLoadingId: '' })
    }
  },
  toggleBulk() {
    this.setData({ bulkMode: !this.data.bulkMode, expandedId: '', detailId: '' })
    this.updateSelection([])
  },
  updateSelection(ids: string[]) {
    const picked = new Set(ids)
    const documents = this.data.documents.map(item => ({ ...item, selected: item.status !== 'processing' && picked.has(item.id) }))
    const selectedCount = documents.filter(item => item.selected).length
    this.setData({ documents, visibleDocuments: documents, selectedCount })
  },
  toggleSelect(e: WechatMiniprogram.TouchEvent) {
    const id = String(e.currentTarget.dataset.id)
    const ids = this.data.documents.filter(item => item.selected).map(item => item.id)
    this.updateSelection(ids.includes(id) ? ids.filter(value => value !== id) : [...ids, id])
  },
  selectAll() { this.updateSelection(this.data.documents.filter(item => item.status !== 'processing').map(item => item.id)) },
  clearSelection() { this.updateSelection([]) },
  async confirmDelete(targets: { id: string; filename: string }[]): Promise<number> {
    if (!targets.length) return 0
    const response = await wx.showModal({
      title: '确定删除以下 ' + targets.length + ' 份文件？',
      content: '文件及其检索索引将被删除，此操作无法撤销。已有匹配报告保留。',
      confirmText: '确认删除', cancelText: '取消', confirmColor: '#b4453d',
    })
    if (!response.confirm) return 0
    let removed = 0
    for (const item of targets) {
      try { await request('/documents/' + encodeURIComponent(item.id), 'DELETE'); removed++ }
      catch (error) { notifyError(error) }
    }
    if (removed) wx.showToast({ title: '已移除 ' + removed + ' 份文件', icon: 'success' })
    return removed
  },
  async deleteSelected() {
    const targets = this.data.documents.filter(item => item.selected)
    if (!targets.length || this.data.deleting) return
    this.setData({ deleting: true })
    try {
      const removed = await this.confirmDelete(targets)
      if (!removed) return
      this.setData({ bulkMode: false, expandedId: '', detailId: '' })
      await this.refresh()
    } finally { this.setData({ deleting: false }) }
  },
  async fileAction(e: WechatMiniprogram.TouchEvent) {
    if (this.data.busyFileId) return
    const id = String(e.currentTarget.dataset.id), action = String(e.currentTarget.dataset.action)
    const document = this.data.documents.find(item => item.id === id)
    if (!document) return
    this.setData({ busyFileId: id, busyAction: action })
    try {
      if (action === 'download') { await download(id); return }
      if (action === 'publication') {
        const published = document.visibility === 'public'
        const choice = await wx.showModal({
          title: published ? '取消公共发布？' : '发布为公共资料？',
          content: published ? '其他账号将无法继续检索和下载，已生成的历史引用片段可能保留。' : '所有已登录用户都可以检索、预览和下载这份知识资料。',
          confirmText: published ? '取消发布' : '确认发布',
        })
        if (!choice.confirm) return
        await request('/documents/' + id + '/publication', 'POST', { published: !published })
        wx.showToast({ title: published ? '已取消发布' : '已发布', icon: 'success' })
        await this.refresh()
        return
      }
      if (action === 'rename') {
        const value = await wx.showModal({ title: '重命名文件', editable: true, content: document.filename, placeholderText: '输入文件名称', confirmText: '保存' })
        if (!value.confirm || !value.content?.trim() || value.content.trim() === document.filename) return
        await request('/documents/' + id + '/rename', 'POST', { filename: value.content.trim() })
        wx.showToast({ title: '名称已更新', icon: 'success' })
      } else if (action === 'delete') {
        const removed = await this.confirmDelete([document])
        if (!removed) return
      } else if (action === 'retry') { await request('/documents/' + id + '/retry', 'POST') }
      else return
      this.setData({ expandedId: '' })
      await this.refresh()
    } catch (error) { notifyError(error) } finally { this.setData({ busyFileId: '', busyAction: '' }) }
  },
})
