import { errorMessage, request } from '../../../services/api'
import { grantCredits } from '../../../services/credit-admin'
import { requireSession } from '../../../services/session'
import { ACTION_COPY, EMPTY_COPY, STATE_COPY, formatShort } from '../../../services/constants'
import { CreditAdminUser, CreditEntry } from '../../../services/types'

Page({
  _usersEpoch:0,_historyEpoch:0,_loaded:false,
  data:{
    authorized:false,query:'',users:[] as CreditAdminUser[],userIndex:0,hasMore:false,loading:false,
    amount:'100',reason:'',submitting:false,error:'',notice:'',history:[] as CreditEntry[],
    actionCopy:ACTION_COPY,stateCopy:STATE_COPY,
    emptyAdminUsers:EMPTY_COPY.adminUsers,emptyAdminGrants:EMPTY_COPY.adminGrants,
  },
  onShow(){if(requireSession()&&!this._loaded)void this.search()},
  onUnload(){this._usersEpoch++;this._historyEpoch++},
  async onPullDownRefresh(){
    try{await this.loadUsers(false)}finally{wx.stopPullDownRefresh()}
  },
  queryInput(e:WechatMiniprogram.Input){this.setData({query:e.detail.value})},
  amountInput(e:WechatMiniprogram.Input){this.setData({amount:e.detail.value,notice:''})},
  reasonInput(e:WechatMiniprogram.Input){this.setData({reason:e.detail.value,notice:''})},
  retry(){void this.search()},
  async search(){await this.loadUsers(false)},
  async moreUsers(){await this.loadUsers(true)},
  async loadUsers(more:boolean){
    if(this.data.submitting||more&&this.data.loading)return
    const epoch=++this._usersEpoch
    this.setData({loading:true,error:''})
    try{
      const offset=more?this.data.users.length:0
      const result=await request<{items:CreditAdminUser[];has_more:boolean}>(
        '/credits/admin/users?query='+encodeURIComponent(this.data.query.trim())+'&offset='+offset+'&limit=20')
      if(epoch!==this._usersEpoch)return
      const users=(more?this.data.users.concat(result.items):result.items).map(user=>({...user,balanceText:user.available.toFixed(3)}))
      this._loaded=true
      this.setData({authorized:true,users,userIndex:more?this.data.userIndex:0,hasMore:result.has_more})
      await this.loadHistory()
    }catch(error){if(epoch===this._usersEpoch)this.setData({error:errorMessage(error)})}
    finally{if(epoch===this._usersEpoch)this.setData({loading:false})}
  },
  userChange(e:WechatMiniprogram.PickerChange){this.setData({userIndex:Number(e.detail.value),notice:'',error:'',history:[]});void this.loadHistory()},
  async loadHistory(){
    const epoch=++this._historyEpoch,user=this.data.users[this.data.userIndex]
    if(!user){this.setData({history:[]});return}
    try{
      const result=await request<{items:CreditEntry[]}>('/credits/admin/grants?user_id='+encodeURIComponent(user.id)+'&limit=20')
      if(epoch!==this._historyEpoch)return
      this.setData({history:result.items.map(entry=>({...entry,timeText:formatShort(entry.created_at),pointsText:'+'+entry.points.toFixed(3)}))})
    }catch(error){if(epoch===this._historyEpoch)this.setData({error:errorMessage(error)})}
  },
  async submit(){
    if(this.data.submitting||!this.data.authorized)return
    const user=this.data.users[this.data.userIndex],amount=this.data.amount.trim(),reason=this.data.reason.trim()
    if(!user?.is_active){this.setData({error:'请选择一个正常使用的账号'});return}
    if(!/^\d+(\.\d{1,3})?$/.test(amount)||Number(amount)<=0||Number(amount)>100000){this.setData({error:'积分须大于 0、最多 100000 分，支持三位小数'});return}
    if(reason.length<2){this.setData({error:'请填写至少 2 个字的发放原因。'});return}
    this.setData({submitting:true,error:'',notice:''})
    try{
      const confirmation=await wx.showModal({title:'确认发放积分',content:'向「'+user.username+'」增加 '+Number(amount).toFixed(3)+' 分\n原因：'+reason,confirmText:'确认发放'})
      if(!confirmation.confirm)return
      const result=await grantCredits(user.id,amount,reason)
      const users=this.data.users.map(item=>item.id===user.id?{...item,...result.wallet,balanceText:result.wallet.available.toFixed(3)}:item)
      this.setData({users,notice:'已向 '+result.username+' 发放 '+result.entry.points.toFixed(3)+' 积分。',reason:''})
      await this.loadHistory()
    }catch(error){this.setData({error:errorMessage(error)})}
    finally{this.setData({submitting:false})}
  },
})
