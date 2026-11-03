// Small display helpers shared by the mobile screens. No data leaves the device.
import { ReplyStats } from './types'

export function durationLabel(seconds:unknown):string {
  if(typeof seconds!=='number'||!Number.isFinite(seconds)||seconds<0)return ''
  if(seconds<1)return '不到 1 秒'
  const total=Math.floor(seconds)
  return total>=60?Math.floor(total/60)+' 分钟 '+total%60+' 秒':total+' 秒'
}
export function replyStatsLabel(stats?:ReplyStats|null):string {
  if(!stats)return ''
  const parts:string[]=[],duration=durationLabel(stats.duration_ms/1000)
  if(duration)parts.push('耗时 '+duration)
  if(stats.billing_status==='pending')parts.push('积分结算中')
  else if(stats.billing_status==='settled'&&typeof stats.credits_used==='number'&&Number.isFinite(stats.credits_used)&&stats.credits_used>=0)
    parts.push('消耗 '+stats.credits_used.toFixed(3).replace(/\.?0+$/,'')+' 积分')
  return parts.join(' · ')
}

export function roleTitle(value:unknown, fallback='目标岗位'):string {
  const title=String(value||'').trim()
  return ['','未提供岗位名称','未提供','未指定岗位','未知','none','null','n/a'].includes(title.toLowerCase())?fallback:title
}
export function dateLabel(value?: string): string {
  if (!value) return ''
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) return ''
  const two = (n:number):string => String(n).padStart(2,'0')
  return date.getFullYear() + '/' + two(date.getMonth()+1) + '/' + two(date.getDate()) + ' ' + two(date.getHours()) + ':' + two(date.getMinutes())
}
export function fileExtension(filename:string):string {
  const extension = filename.includes('.') ? filename.split('.').pop() || '' : ''
  return extension.length > 0 && extension.length <= 5 ? extension.toUpperCase() : 'FILE'
}
