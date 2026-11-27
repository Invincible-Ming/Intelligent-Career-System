import { errorMessage, notifyError, request, uuid } from '../../services/api'
import { ACTION_COPY, EMPTY_COPY, STATE_COPY } from '../../services/constants'
import { requireSession, session } from '../../services/session'
import { markdown } from '../../services/markdown'
import { streamChat } from '../../services/stream'
import { Conversation, Message, Options } from '../../services/types'
import { replyStatsLabel } from '../../services/presentation'

const PAGE_SIZE = 50
let active: ReturnType<typeof streamChat> | null = null
let alive = false
let visible = false
let generation = 0
function renderMessages(messages: Message[]): Message[] {
  return messages.map(message => ({ ...message, id: message.id || uuid(), html: message.role === 'assistant' ? markdown(message.content,(message.sources||[]).map(s=>s.citation_id)) : '',
    statsText:replyStatsLabel(message.reply_stats),
    knowledgeNotice:message.knowledge_search?.paused?'本轮资料库检索超时，相关信息未能通过这次检索核实。':'',
    research_plan:message.research_plan?{...message.research_plan,
      statusText:({running:'执行中',completed:'检索步骤已完成',partial:'证据不足',blocked:'已停止',interrupted:'已中断'} as Record<string,string>)[message.research_plan.status]||'准备中',
      steps:message.research_plan.steps.map(step=>({...step,statusText:({pending:'待执行',running:'执行中',completed:'完成',failed:'未完成',skipped:'已跳过'} as Record<string,string>)[step.status]||'待执行'}))}:null,
    tool_execution:(message.tool_execution||[]).map(item=>({...item,statusText:item.status==='failed'?'失败':'完成'})),
    tool_calls:(message.tool_calls || []).map(call => {
      const status = message.incomplete && call.status === 'running' ? 'interrupted' : call.status
      const labels:Record<string,string>={running:'进行中',completed:'已返回',empty:'未找到相关结果',failed:'调用失败',interrupted:'已中断'}
      const text = status === 'completed' && typeof call.result_count === 'number' ? (call.name==='search_web'?'返回 '+call.result_count+' 条候选':'找到 '+call.result_count+' 条结果') : labels[status] || '已返回'
      return {...call,statusText:text+(call.reused?' · 复用已有返回':'')+(typeof call.duration_ms === 'number'?' · '+(call.duration_ms/1000).toFixed(1)+' 秒':'')}
    }),
    sources:(message.sources || []).map(source => ({...source,display_id:source.citation_id.replace(/^S/,''),location:(source.source==='web'?'公开网页':source.visibility==='public'?'公共资料':'我的文件')
      +(source.page_start?' · 第 '+source.page_start+(source.page_end&&source.page_end!==source.page_start?'–'+source.page_end:'')+' 页':'')
      +(source.section?' · '+source.section:'')})) }))
}
Page({
  _historyRequest: 0,
  _pendingPrompt: '',
  _lastPrompt: '',
  _flushTimer: undefined as ReturnType<typeof setTimeout> | undefined,
  data: {
    username:'', draft:'', quickPrompts:['帮我改简历','模拟面试','拆解岗位 JD'], messages:[] as Message[], conversations:[] as Conversation[], conversationId:'', sending:false, webSearch:false, historyOpen:false, error:'', scrollTo:'', maxChars:4000, chatTimeoutSeconds:90, historyOffset:0, canLoadMore:false, loadingHistory:false,
    conversationsEmpty: EMPTY_COPY.conversations, stateCopy: STATE_COPY, actionCopy: ACTION_COPY,
    errorHint:'历史记录会保存已接收的内容，请先核对再发起下一次提问。',
    stoppedNotice:'', retryPrompt:'',
  },
  onLoad() { alive = true },
  async onShow() {
    alive = visible = true
    if (!requireSession()) return
    this.setData({ username:session()?.user.username || '' })
    try {
      const options = await request<Options>('/auth/options')
      if (!alive || !visible) return
      this.setData({ maxChars:options.chat_max_input_chars, chatTimeoutSeconds:options.chat_total_timeout||90 })
      await this.loadConversations()
      if (this.data.conversationId && !this.data.sending) await this.loadLatest(this.data.conversationId)
    } catch (error) { if (visible) notifyError(error) }
  },
  onHide() { visible = false; this.stop() },
  onUnload() { alive = visible = false; this.stop() },
  async onPullDownRefresh() {
    // 只刷新会话列表，绝不打断或重跑正在进行的流式任务。
    try { await this.loadConversations() }
    catch (error) { if (visible) notifyError(error) }
    finally { wx.stopPullDownRefresh() }
  },
  input(e: WechatMiniprogram.Input) { this.setData({ draft:e.detail.value }) },
  useQuickPrompt(e: WechatMiniprogram.TouchEvent) {
    const text = String(e.currentTarget.dataset.text || '')
    if (text && !this.data.sending) this.setData({ draft:text })
  },
  toggleWebSearch() { if(!this.data.sending)this.setData({webSearch:!this.data.webSearch}) },
  toggleTools(e:WechatMiniprogram.TouchEvent) {
    const index=Number(e.currentTarget.dataset.index),message=this.data.messages[index]
    if(message)this.setData({['messages['+index+'].toolsOpen']:!message.toolsOpen})
  },
  toggleSources(e:WechatMiniprogram.TouchEvent) {
    const index=Number(e.currentTarget.dataset.index),message=this.data.messages[index]
    if(message)this.setData({['messages['+index+'].sourcesOpen']:!message.sourcesOpen})
  },
  openSource(e:WechatMiniprogram.TouchEvent) {
    const id=String(e.currentTarget.dataset.id||'')
    if(/^[0-9a-f-]{36}$/.test(id))wx.navigateTo({url:'/pkg-flow/pages/document/index?id='+encodeURIComponent(id)})
  },
  copyWebLink(e:WechatMiniprogram.TouchEvent) {
    const url=String(e.currentTarget.dataset.url||'')
    if(/^https?:\/\//.test(url))void wx.setClipboardData({data:url})
  },
  async loadConversations() {
    const conversations = await request<Conversation[]>('/chat/conversations')
    if (alive && visible) this.setData({ conversations })
  },
  async toggleHistory() {
    this.setData({ historyOpen:!this.data.historyOpen })
    if (this.data.historyOpen) { try { await this.loadConversations() } catch (error) { notifyError(error) } }
  },
  async loadLatest(id: string) {
    const sequence = ++this._historyRequest
    this.setData({ loadingHistory:true })
    try {
      // The backend counts offset from the NEWEST message and reverses each
      // returned page for display. Offset 0 is always the latest page.
      const messages = renderMessages(await request<Message[]>('/chat/conversations/' + id + '/messages?limit=' + PAGE_SIZE + '&offset=0'))
      if (!alive || !visible || sequence !== this._historyRequest || id !== this.data.conversationId) return
      this.setData({ messages, historyOffset:messages.length, canLoadMore:messages.length === PAGE_SIZE })
      this.toBottom()
    } finally {
      if (alive && sequence === this._historyRequest) this.setData({ loadingHistory:false })
    }
  },
  async openConversation(e: WechatMiniprogram.TouchEvent) {
    if (this.data.sending) return
    const id = String(e.currentTarget.dataset.id)
    this.setData({ conversationId:id, messages:[], historyOpen:false, error:'', stoppedNotice:'', retryPrompt:'', canLoadMore:false, historyOffset:0 })
    try { await this.loadLatest(id) } catch (error) { notifyError(error) }
  },
  async loadMore() {
    if (this.data.loadingHistory || this.data.sending || !this.data.canLoadMore || !this.data.conversationId) return
    const id = this.data.conversationId, offset = this.data.historyOffset, sequence = ++this._historyRequest
    this.setData({ loadingHistory:true })
    try {
      const messages = renderMessages(await request<Message[]>('/chat/conversations/' + id + '/messages?limit=' + PAGE_SIZE + '&offset=' + offset))
      if (!alive || !visible || sequence !== this._historyRequest || id !== this.data.conversationId) return
      const MAX_HISTORY = 200
      const merged = messages.concat(this.data.messages)
      const trimmed = merged.length > MAX_HISTORY ? merged.slice(0, MAX_HISTORY) : merged
      this.setData({ messages:trimmed, historyOffset:offset + messages.length, canLoadMore:messages.length === PAGE_SIZE && trimmed.length < MAX_HISTORY })
    } catch (error) { if (visible) notifyError(error) }
    finally { if (alive && sequence === this._historyRequest) this.setData({ loadingHistory:false }) }
  },
  newChat() {
    if (this.data.sending) return
    this._historyRequest++
    this.setData({ conversationId:'', messages:[], draft:'', error:'', stoppedNotice:'', retryPrompt:'', historyOpen:false, canLoadMore:false, historyOffset:0, loadingHistory:false })
  },
  async manageConversation(e: WechatMiniprogram.TouchEvent) {
    const id = String(e.currentTarget.dataset.id), conv = this.data.conversations.find(item => item.id === id)
    if (!conv) return
    const choice = await wx.showActionSheet({ itemList:['重命名', conv.pinned ? '取消置顶' : '置顶', '删除'] }).catch(() => null)
    if (!choice) return
    try {
      if (choice.tapIndex === 2) {
        const confirmation = await wx.showModal({ title:'删除这段对话？', content:'删除后无法恢复。', confirmText:'确认删除', confirmColor:'#b4453d' })
        if (!confirmation.confirm) return
        await request('/chat/conversations/' + id, 'DELETE')
        if (this.data.conversationId === id) this.newChat()
        wx.showToast({ title:'对话已删除', icon:'none' })
      } else if (choice.tapIndex === 1) {
        await request('/chat/conversations/' + id + '/update?pinned=' + !conv.pinned, 'POST')
        wx.showToast({ title: conv.pinned ? '已取消置顶' : '已置顶', icon:'none' })
      } else {
        const result = await wx.showModal({ title:'重命名对话', editable:true, placeholderText:conv.title, confirmText:'保存', cancelText:'取消' })
        if (!result.confirm || !result.content?.trim()) return
        await request('/chat/conversations/' + id + '/update?title=' + encodeURIComponent(result.content.trim()), 'POST')
        wx.showToast({ title:'已重命名', icon:'none' })
      }
      await this.loadConversations()
    } catch (error) { wx.showToast({ title:'操作失败：' + errorMessage(error), icon:'none', duration:3000 }) }
  },
  toBottom() {
    if (!alive || !visible) return
    this.setData({ scrollTo:'' })
    wx.nextTick(() => { if (alive && visible) this.setData({ scrollTo:'chat-bottom' }) })
  },
  stop() {
    if (this._flushTimer) { clearTimeout(this._flushTimer); this._flushTimer = undefined }
    const stream = active, id = this.data.conversationId
    generation++
    this._historyRequest++
    active = null
    stream?.stop()
    if (alive) {
      // Cancelling during conversation creation restores the unsent question.
      // onHide/onUnload already set visible=false, so only a user-initiated
      // Stop shows the "已停止生成" notice.
      this.setData({ sending:false, loadingHistory:false, ...(this._pendingPrompt ? { draft:this._pendingPrompt } : {}),
        ...(stream && visible ? { stoppedNotice:'已停止生成，已产生的用量仍会结算。', retryPrompt:this._lastPrompt } : {}) })
    }
    this._pendingPrompt = ''
    if (stream && alive && visible && id) {
      const epoch = generation
      void stream.done.catch(() => {}).then(async () => {
        if (alive && visible && epoch === generation && id === this.data.conversationId) {
          try { await this.loadLatest(id); await this.loadConversations() }
          catch (error) { if (visible) notifyError(error) }
        }
      })
    }
  },
  retryGeneration() {
    const prompt = this.data.retryPrompt
    if (!prompt || this.data.sending || this.data.loadingHistory || !visible) return
    this.setData({ error:'', stoppedNotice:'', retryPrompt:'', draft:prompt })
    void this.send()
  },
  async send() {
    const prompt = this.data.draft.trim()
    if (!prompt) { wx.showToast({ title:'请输入一个具体问题', icon:'none' }); return }
    if (this.data.sending || this.data.loadingHistory || !visible) return
    const epoch = ++generation, webSearch = this.data.webSearch
    this._pendingPrompt = prompt
    this._lastPrompt = prompt
    this.setData({ sending:true, error:'', draft:'', historyOpen:false, stoppedNotice:'', retryPrompt:'' })
    try {
      let id = this.data.conversationId
      if (!id) {
        const created = await request<{id:string}>('/chat/conversations', 'POST', { title:prompt.slice(0,30) })
        // A hide, unload or explicit Stop invalidates pending async work even
        // before a streaming request exists. A later onShow cannot revive it.
        if (!alive || !visible || epoch !== generation) return
        id = created.id
        this.setData({ conversationId:id })
      }
      if (!alive || !visible || epoch !== generation) return
      this._pendingPrompt = ''
      const messages = this.data.messages.concat([
        { id: uuid(), role:'user', content:prompt },
        { id: uuid(), role:'assistant', content:'', progress:{stage:'preparing',label:'正在生成回复…'} },
      ])
      this.setData({ messages }); this.toBottom()
      const index = messages.length - 1
      // 流式 delta 节流：50ms 合并窗口，避免每个 SSE chunk 都 setData + 全量 markdown
      let pendingContent = ''
      const flush = (): void => {
        this._flushTimer = undefined
        if (!alive || !visible || epoch !== generation || !pendingContent) return
        messages[index].content += pendingContent
        pendingContent = ''
        this.setData({
          ['messages[' + index + '].content']: messages[index].content,
          ['messages[' + index + '].html']: markdown(messages[index].content, (messages[index].sources || []).map(s => s.citation_id)),
        })
        this.toBottom()
      }
      const scheduleFlush = (): void => {
        if (this._flushTimer) return
        this._flushTimer = setTimeout(flush, 50)
      }
      const stream = streamChat({ conversation_id:id, message:prompt, stream:true, web_search:webSearch }, event => {
        if (!alive || !visible || epoch !== generation) return
        const delta = event.choices?.[0]?.delta?.content || event.content || ''
        const updates: Record<string,unknown> = {}
        if (event.event === 'answer_replace') {
          messages[index].content = event.content || ''
          updates['messages[' + index + '].content'] = messages[index].content
          updates['messages[' + index + '].html'] = markdown(messages[index].content, (messages[index].sources || []).map(s => s.citation_id))
        } else if (delta) {
          pendingContent += delta
          scheduleFlush()
        }
        if(event.progress){messages[index].progress=event.progress;updates['messages['+index+'].progress']=event.progress}
        if(event.processing_steps)messages[index].processing_steps=event.processing_steps
        if (event.message_id) { messages[index].id = event.message_id; updates['messages[' + index + '].id'] = event.message_id }
        if(event.sources)messages[index].sources=event.sources
        if(event.tool_calls)messages[index].tool_calls=event.tool_calls
        if(event.research_plan)messages[index].research_plan=event.research_plan
        if(event.tool_execution)messages[index].tool_execution=event.tool_execution
        if(event.reply_stats)messages[index].reply_stats=event.reply_stats
        if(event.knowledge_search)messages[index].knowledge_search=event.knowledge_search
        if(event.choices?.[0]?.finish_reason)messages[index].finish_reason=event.choices[0].finish_reason
        if(event.sources||event.tool_calls||event.research_plan||event.tool_execution||event.reply_stats||event.knowledge_search||event.choices?.[0]?.finish_reason){
          if (pendingContent) flush()
          const rendered=renderMessages([messages[index]])[0]
          updates['messages['+index+'].html']=rendered.html
          updates['messages['+index+'].sources']=rendered.sources
          updates['messages['+index+'].tool_calls']=rendered.tool_calls
          updates['messages['+index+'].research_plan']=rendered.research_plan
          updates['messages['+index+'].tool_execution']=rendered.tool_execution
          updates['messages['+index+'].finish_reason']=rendered.finish_reason
          updates['messages['+index+'].reply_stats']=rendered.reply_stats
          updates['messages['+index+'].statsText']=rendered.statsText
          updates['messages['+index+'].knowledge_search']=rendered.knowledge_search
          updates['messages['+index+'].knowledgeNotice']=rendered.knowledgeNotice
        }
        if (Object.keys(updates).length) { this.setData(updates); this.toBottom() }
      }, this.data.chatTimeoutSeconds)
      active = stream
      await stream.done
      if (this._flushTimer) { clearTimeout(this._flushTimer); this._flushTimer = undefined }
      flush()
      if (alive && visible && epoch === generation) {
        this.setData({ retryPrompt:'', stoppedNotice:'' })
        await this.loadLatest(id)
        await this.loadConversations()
      }
    } catch (error) {
      // 流中断时不在此处 flush：未完成的内容以服务端记录为准，后续 loadLatest 会拉回
      if (this._flushTimer) { clearTimeout(this._flushTimer); this._flushTimer = undefined }
      if (alive && visible && epoch === generation) {
        this.setData({ error:errorMessage(error), retryPrompt:this._lastPrompt, stoppedNotice:'', ...(this._pendingPrompt ? { draft:this._pendingPrompt } : {}) })
      }
    } finally {
      if (alive && epoch === generation) {
        this._pendingPrompt = ''; active = null
        this.setData({ sending:false }); this.toBottom()
      }
    }
  },
})
