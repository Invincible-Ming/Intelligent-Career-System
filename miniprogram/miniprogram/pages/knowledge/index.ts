import { download, errorMessage, notifyError, request, upload } from '../../services/api'
import { requireSession, updateUser } from '../../services/session'
import { dateLabel, fileExtension } from '../../services/presentation'
import { DocumentItem, DocumentPage, Options, SearchResult, User } from '../../services/types'
const names:Record<string,string>={resume:'简历',job_description:'岗位描述',knowledge:'知识资料',ready:'已就绪',processing:'处理中',failed:'处理失败',pending:'等待处理'}
const stages:Record<string,string>={queued:'排队中',parsing:'安全解析中',ocr:'识别扫描页',chunking:'结构分块中',indexing:'建立检索索引',retrying:'等待自动重试',failed:'处理失败'}
interface FileRow extends DocumentItem { extension:string; timeText:string; typeClass:string }
const pageSize=12
const typeGroups:Record<string,string>={PDF:'pdf',MD:'word',TXT:'word',DOC:'word',DOCX:'word',
  XLS:'sheet',XLSX:'sheet',CSV:'sheet',PPT:'slides',PPTX:'slides',
  PNG:'image',JPG:'image',JPEG:'image',WEBP:'image',GIF:'image'}
function fileRow(item:DocumentItem):FileRow{const extension=fileExtension(item.filename);return {...item,label:names[item.document_type]||item.document_type,statusLabel:stages[item.processing_stage||'']||names[item.status]||item.status,extension,typeClass:'file-type--'+(typeGroups[extension]||'default'),timeText:dateLabel(item.created_at)}}
function activeFile(item:DocumentItem):boolean{return item.status==='processing'||['queued','parsing','ocr','chunking','indexing','retrying'].includes(item.processing_stage||'')}
const categories=[{id:'all',label:'全部'},{id:'resume',label:'简历'},{id:'job_description',label:'岗位'},{id:'knowledge',label:'知识'}]
Page({
  _choosing:false,
  _visible:false,
  _poll:0 as ReturnType<typeof setTimeout>|0,
  _refreshing:false,
  _viewVersion:0,
  _fileVersion:0,
  _publicVersion:0,
  data:{isAdmin:false,publicDocuments:[] as FileRow[],publicLoading:false,documents:[] as FileRow[],visibleDocuments:[] as FileRow[],filePage:1,filePages:1,fileTotal:0,publicPage:1,publicPages:1,publicTotal:0,filters:categories,filter:'all',tab:'files',expandedId:'',busyFileId:'',busyAction:'',results:[] as SearchResult[],query:'',searched:false,loading:false,uploading:false,searching:false,error:'',provider:'ima',providerLabels:['ima + 本地关键词','混合检索 + 重排序'],providerIndex:0,canChoose:false,typeLabels:['知识资料','简历','岗位描述'],typeIndex:0,maxMb:20},
  async onShow(){
    this._visible=true;this._viewVersion++;this._refreshing=false
    if(!requireSession())return
    await Promise.all([this.refresh(),this.loadAccount()])
  },
  onHide(){this.stopPolling()},
  onUnload(){this.stopPolling()},
  clearPoll(){if(this._poll)clearTimeout(this._poll);this._poll=0},
  stopPolling(){this._visible=false;this._viewVersion++;this._fileVersion++;this._publicVersion++;this._refreshing=false;this.clearPoll()},
  schedulePolling(){
    this.clearPoll()
    if(this._visible&&this.data.tab==='files'&&!this.data.loading&&!this._refreshing&&this.data.documents.some(activeFile))
      this._poll=setTimeout(()=>{this._poll=0;if(this._visible)void this.refresh(true)},3000)
  },
  async loadAccount(){
    const version=this._viewVersion
    try{
      const [options,user]=await Promise.all([request<Options>('/auth/options'),request<User>('/auth/me')])
      if(version!==this._viewVersion)return
      updateUser(user)
      this.setData({isAdmin:user.is_admin,provider:user.knowledge_provider,providerIndex:user.knowledge_provider==='ima'?0:1,canChoose:options.knowledge_provider==='credits',maxMb:options.max_upload_size_mb})
    }catch(error){if(version===this._viewVersion)this.setData({error:errorMessage(error)})}
  },
  async refresh(quiet=false){
    if(quiet)return this.pollStatuses()
    if(this.data.tab==='public')return this.loadPublic()
    if(this.data.tab==='files')return this.loadFiles()
  },
  async refreshFiles(){await this.loadFiles()},
  async loadFiles(page?:number){
    const requestedPage=page??this.data.filePage
    const version=++this._fileVersion,view=this._viewVersion
    this._refreshing=false;this.clearPoll()
    this.setData({loading:true,error:'',expandedId:''})
    try{
      const result=await request<DocumentPage>('/documents/page?page='+requestedPage+'&page_size='+pageSize+'&document_type='+encodeURIComponent(this.data.filter))
      if(version!==this._fileVersion||view!==this._viewVersion)return
      const documents=result.items.map(fileRow)
      this.setData({documents,visibleDocuments:documents,filePage:result.page,filePages:result.pages,fileTotal:result.total})
    }catch(error){if(version===this._fileVersion&&view===this._viewVersion)this.setData({error:errorMessage(error)})}
    finally{if(version===this._fileVersion&&view===this._viewVersion){this.setData({loading:false});this.schedulePolling()}}
  },
  async pollStatuses(){
    if(this._refreshing||this.data.loading||!this._visible||this.data.tab!=='files')return
    const active=this.data.documents.filter(activeFile)
    if(!active.length)return
    const version=this._fileVersion,view=this._viewVersion
    this._refreshing=true
    try{
      const query=active.map(item=>'document_ids='+encodeURIComponent(item.id)).join('&')
      const updates=await request<Partial<DocumentItem>[]>('/documents/status?'+query)
      if(version!==this._fileVersion||view!==this._viewVersion)return
      const byId=new Map(updates.map(item=>[item.id,item]))
      // A deletion in another client changes totals and may remove the last page.
      if(active.some(item=>!byId.has(item.id))){await this.loadFiles();return}
      const documents=this.data.documents.map(item=>fileRow({...item,...byId.get(item.id)}))
      this.setData({documents,visibleDocuments:documents})
    }catch(error){if(version===this._fileVersion&&view===this._viewVersion)this.setData({error:errorMessage(error)})}
    finally{if(version===this._fileVersion&&view===this._viewVersion){this._refreshing=false;this.schedulePolling()}}
  },
  async tabChange(e:WechatMiniprogram.TouchEvent){
    const tab=String(e.currentTarget.dataset.tab)
    if(tab===this.data.tab)return
    this._fileVersion++;this._publicVersion++;this._refreshing=false;this.clearPoll()
    this.setData({tab,error:'',loading:false,publicLoading:false,expandedId:''})
    await this.refresh()
  },
  async loadPublic(page?:number){
    const requestedPage=page??this.data.publicPage
    const version=++this._publicVersion,view=this._viewVersion
    this.setData({publicLoading:true,error:''})
    try{
      const result=await request<DocumentPage>('/knowledge/public-documents/page?page='+requestedPage+'&page_size='+pageSize)
      if(version!==this._publicVersion||view!==this._viewVersion)return
      this.setData({publicDocuments:result.items.map(item=>({...fileRow(item),label:'公共资料'})),publicPage:result.page,publicPages:result.pages,publicTotal:result.total})
    }catch(error){if(version===this._publicVersion&&view===this._viewVersion)this.setData({error:errorMessage(error)})}
    finally{if(version===this._publicVersion&&view===this._viewVersion)this.setData({publicLoading:false})}
  },
  async refreshPublic(){await this.loadPublic()},
  async turnPage(e:WechatMiniprogram.TouchEvent){
    const delta=Number(e.currentTarget.dataset.delta)
    if(delta!==1&&delta!==-1)return
    if(this.data.tab==='files'){
      const page=this.data.filePage+delta
      if(this.data.loading||page<1||page>this.data.filePages)return
      this.setData({filePage:page,documents:[],visibleDocuments:[],expandedId:''})
      await this.loadFiles(page)
    }else if(this.data.tab==='public'){
      const page=this.data.publicPage+delta
      if(this.data.publicLoading||page<1||page>this.data.publicPages)return
      this.setData({publicPage:page,publicDocuments:[]})
      await this.loadPublic(page)
    }
  },
  async downloadPublic(e:WechatMiniprogram.TouchEvent){try{await download(String(e.currentTarget.dataset.id))}catch(error){notifyError(error)}},
  async filterChange(e:WechatMiniprogram.TouchEvent){
    const filter=String(e.currentTarget.dataset.id)
    if(filter===this.data.filter||!categories.some(item=>item.id===filter))return
    this.setData({filter,filePage:1,filePages:1,fileTotal:0,documents:[],visibleDocuments:[],expandedId:''})
    await this.loadFiles(1)
  },
  async providerChange(e:WechatMiniprogram.PickerChange){const index=Number(e.detail.value);if(index===this.data.providerIndex)return;try{await request('/knowledge/provider','PUT',{provider:index===0?'ima':'milvus'});await this.loadAccount();this.setData({results:[],searched:false})}catch(error){notifyError(error)}},
  input(e:WechatMiniprogram.Input){this.setData({query:e.detail.value})},
  async chooseUpload(){
    if(this.data.uploading||this._choosing)return
    this._choosing=true
    try{
      const choice=await wx.showActionSheet({itemList:this.data.typeLabels.map(label=>'上传'+label)}).catch(()=>null)
      if(!choice)return
      this.setData({typeIndex:choice.tapIndex})
      await this.chooseFile()
    }finally{this._choosing=false}
  },
  pasteJob(){wx.navigateTo({url:'/pkg-flow/pages/job-description/index'})},
  async chooseFile(){
    if(this.data.uploading)return
    const type=['knowledge','resume','job_description'][this.data.typeIndex]
    try{
      const choice=await wx.chooseMessageFile({count:1,type:'file',extension:['pdf','docx','txt','md','xlsx','xls','csv','png','jpg','jpeg','webp']}).catch(()=>null)
      if(!choice?.tempFiles.length)return
      const file=choice.tempFiles[0]
      if(file.size>this.data.maxMb*1024*1024){notifyError(new Error('文件不能超过 '+this.data.maxMb+' MB'));return}
      this.setData({uploading:true,error:''})
      const result=await upload(file.path,type,file.name)
      wx.showToast({title:result.deduplicated?'已复用相同文件':'已上传，后台处理中',icon:'none'})
      this._publicVersion++
      this.setData({tab:'files',filter:'all',filePage:1,publicLoading:false})
      await this.loadFiles(1)
    }catch(error){this.setData({error:errorMessage(error)})}finally{this.setData({uploading:false})}
  },
  async search(){if(!this.data.query.trim()||this.data.searching)return;this.setData({searching:true,error:'',results:[],searched:false});try{this.setData({results:await request<SearchResult[]>('/search/hybrid','POST',{query:this.data.query.trim(),top_k:5}),searched:true})}catch(error){this.setData({error:errorMessage(error)})}finally{this.setData({searching:false})}},
  preview(e:WechatMiniprogram.TouchEvent){if(!/^[0-9a-f-]{36}$/.test(String(e.currentTarget.dataset.id))){wx.showToast({title:'外部资料正文已显示在检索结果中',icon:'none'});return}wx.navigateTo({url:'/pkg-flow/pages/document/index?id='+encodeURIComponent(String(e.currentTarget.dataset.id))})},
  manage(e:WechatMiniprogram.TouchEvent){const id=String(e.currentTarget.dataset.id);this.setData({expandedId:this.data.expandedId===id?'':id})},
  async fileAction(e:WechatMiniprogram.TouchEvent){
    if(this.data.busyFileId)return
    const id=String(e.currentTarget.dataset.id),action=String(e.currentTarget.dataset.action),document=this.data.documents.find(item=>item.id===id)
    if(!document)return
    this.setData({busyFileId:id,busyAction:action})
    try{
      if(action==='download'){await download(id);return}
      if(action==='publication'){
        const published=document.visibility==='public';const choice=await wx.showModal({title:published?'取消公共发布？':'发布为公共资料？',content:published?'其他账号将无法继续检索和下载，已生成的历史引用片段可能保留。':'所有已登录用户都可以检索、预览和下载这份知识资料。',confirmText:published?'取消发布':'确认发布'});if(!choice.confirm)return;
        await request('/documents/'+id+'/publication','POST',{published:!published});wx.showToast({title:published?'已取消发布':'已发布',icon:'success'});await this.refresh();return
      }
      if(action==='rename'){
        const value=await wx.showModal({title:'重命名文件',editable:true,content:document.filename,placeholderText:'输入文件名称',confirmText:'保存'})
        if(!value.confirm||!value.content?.trim()||value.content.trim()===document.filename)return
        await request('/documents/'+id+'/rename','POST',{filename:value.content.trim()})
        wx.showToast({title:'名称已更新',icon:'success'})
      }else if(action==='delete'){
        const result=await wx.showModal({title:'删除这个文件？',content:'「'+document.filename+'」与检索分块将被移除，删除后无法恢复。',confirmText:'删除',confirmColor:'#b4453d'})
        if(!result.confirm)return
        await request('/documents/'+id,'DELETE')
        wx.showToast({title:'文件已移除',icon:'success'})
      }else if(action==='retry'){await request('/documents/'+id+'/retry','POST')}
      else return
      this.setData({expandedId:''})
      await this.refresh()
    }catch(error){notifyError(error)}finally{this.setData({busyFileId:'',busyAction:''})}
  },
})
