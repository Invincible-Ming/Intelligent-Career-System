import { download, errorMessage, notifyError, request } from '../../../services/api'
import { requireSession } from '../../../services/session'
import { DOCUMENT_TYPE_NAMES, STATE_COPY, labelOf, formatDateTime } from '../../../services/constants'

interface TextResponse { filename: string; content: string; truncated: boolean }
interface DetailResponse { filename: string; document_type: string; created_at?: string }

Page({
  data: {
    id: '', filename: '', content: '', truncated: false, loading: true, error: '',
    documentType: '', createdAt: '',
    stateCopy: STATE_COPY,
  },
  async onLoad(query: Record<string, string | undefined>) {
    if (!requireSession()) return
    this.setData({ id: query.id || '' })
    await this.load()
  },
  async load() {
    const id = this.data.id
    this.setData({ loading: true, error: '' })
    try {
      const data = await request<TextResponse>('/documents/' + encodeURIComponent(id) + '/text')
      this.setData({ filename: data.filename, content: data.content, truncated: data.truncated, loading: false })
      wx.setNavigationBarTitle({ title: data.filename })
    } catch (error) {
      this.setData({ error: errorMessage(error), loading: false })
      return
    }
    // 文件类型与上传时间是补充信息；读取失败时不影响已经加载成功的正文预览。
    try {
      const detail = await request<DetailResponse>('/documents/' + encodeURIComponent(id))
      this.setData({
        documentType: labelOf(DOCUMENT_TYPE_NAMES, detail.document_type, '文件'),
        createdAt: formatDateTime(detail.created_at),
      })
    } catch { /* 缺少元信息时仅隐藏类型与时间。 */ }
  },
  retry() { void this.load() },
  async download() {
    try { await download(this.data.id) } catch (error) { notifyError(error) }
  },
})
