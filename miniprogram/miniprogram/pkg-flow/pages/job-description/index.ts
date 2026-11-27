import { errorMessage, request } from '../../../services/api'
import { requireSession, session } from '../../../services/session'
import { Options } from '../../../services/types'
import { ACTION_COPY } from '../../../services/constants'

interface Draft { company_name:string; job_title:string; content:string }
Page({
  _owner:'',
  _saved:false,
  _visible:false,
  _unloaded:false,
  _timer:0 as ReturnType<typeof setTimeout>|0,
  data:{
    company_name:'',job_title:'',content:'',maxChars:30000,saving:false,error:'',
    draftRestored:false,canRetry:false,
    actionCopy:ACTION_COPY,
  },
  async onLoad(){
    if(!requireSession())return
    this._owner=session()!.user.id
    this._visible=true
    try{
      const draft=wx.getStorageSync('jmzs.jd-draft.'+this._owner) as Partial<Draft>|undefined
      if(draft){
        const company_name=typeof draft.company_name==='string'?draft.company_name:''
        const job_title=typeof draft.job_title==='string'?draft.job_title:''
        const content=typeof draft.content==='string'?draft.content:''
        this.setData({company_name,job_title,content,draftRestored:!!(company_name||job_title||content)})
      }
    }catch{/* Draft storage is optional. */}
    try{
      const options=await request<Options>('/auth/options')
      if(!this._unloaded&&Number.isFinite(options.jd_max_input_chars)&&options.jd_max_input_chars>0)this.setData({maxChars:options.jd_max_input_chars})
    }catch{/* Keep the conservative default if public options are unavailable. */}
  },
  onShow(){this._visible=true},
  onHide(){this._visible=false;this.saveDraft()},
  onUnload(){this._visible=false;this._unloaded=true;this.saveDraft()},
  input(e:WechatMiniprogram.Input){
    const field=String(e.currentTarget.dataset.field)
    if(!['company_name','job_title','content'].includes(field)||this.data.saving)return
    this.setData({[field]:e.detail.value,error:'',canRetry:false})
    if(this._timer)clearTimeout(this._timer)
    this._timer=setTimeout(()=>this.saveDraft(),300)
  },
  saveDraft(){
    if(this._timer)clearTimeout(this._timer)
    this._timer=0
    if(!this._owner||this._saved)return
    try{wx.setStorageSync('jmzs.jd-draft.'+this._owner,{company_name:this.data.company_name,job_title:this.data.job_title,content:this.data.content})}catch{/* Preserve the in-memory editor even if local storage is full. */}
  },
  retry(){void this.submit()},
  async submit(){
    if(this.data.saving)return
    if(!requireSession())return
    if(session()!.user.id!==this._owner){this.setData({error:'账号已切换，请返回资料库重新打开编辑器',canRetry:false});return}
    const content=this.data.content.trim()
    if(!content){this.setData({error:'请先粘贴岗位要求正文',canRetry:false});return}
    if(content.length>this.data.maxChars){this.setData({error:'岗位正文不能超过 '+this.data.maxChars+' 字符',canRetry:false});return}
    const payload={company_name:this.data.company_name.trim(),job_title:this.data.job_title.trim(),content}
    const draft={company_name:this.data.company_name,job_title:this.data.job_title,content:this.data.content}
    this.saveDraft()
    this.setData({saving:true,error:'',canRetry:false})
    try{
      const result=await request<{deduplicated:boolean}>('/documents/job-description','POST',payload)
      this._saved=true
      try{
        const stored=wx.getStorageSync('jmzs.jd-draft.'+this._owner) as Draft|undefined
        if(stored&&stored.company_name===draft.company_name&&stored.job_title===draft.job_title&&stored.content===draft.content)wx.removeStorageSync('jmzs.jd-draft.'+this._owner)
      }catch{/* Saving succeeded on the server. */}
      if(!this._visible||this._unloaded||session()?.user.id!==this._owner)return
      const pages=getCurrentPages(),previous=pages[pages.length-2]
      if(previous?.route==='pages/knowledge/index')previous.setData({tab:'files',filter:'job_description'})
      wx.showToast({title:result.deduplicated?'相同的岗位描述已存在，已复用。':'岗位描述已保存，处理进度会自动更新。',icon:'none'})
      wx.navigateBack()
    }catch(error){if(!this._unloaded)this.setData({error:errorMessage(error),canRetry:true})}
    finally{if(!this._unloaded)this.setData({saving:false})}
  },
})
