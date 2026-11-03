import { ApiError, request, uuid } from './api'
import { session } from './session'
import { CreditGrantResult } from './types'

export async function grantCredits(userId:string,points:string,reason:string):Promise<CreditGrantResult>{
  const actor=session()?.user.id
  if(!actor)throw new ApiError('请先登录',401)
  const key='jmzs.pending-credit-grant.'+actor
  const signature=JSON.stringify([userId,points,reason])
  const previous=wx.getStorageSync(key) as {id:string;signature:string}|undefined
  const id=previous?.signature===signature?previous.id:uuid()
  wx.setStorageSync(key,{id,signature})
  try{
    const result=await request<CreditGrantResult>('/credits/admin/users/'+encodeURIComponent(userId)+'/grants','POST',
      {request_id:id,points,reason})
    wx.removeStorageSync(key)
    return result
  }catch(error){
    if(error instanceof ApiError&&error.status>=400&&error.status<500&&error.status!==409)wx.removeStorageSync(key)
    throw error
  }
}
