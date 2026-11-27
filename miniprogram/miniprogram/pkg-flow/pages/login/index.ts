import { apiBase } from '../../../config'
import { request, errorMessage } from '../../../services/api'
import { saveSession, session } from '../../../services/session'
import { Auth, Options } from '../../../services/types'
import { ACTION_COPY } from '../../../services/constants'

// 网页端在前后端域名不一致时提示配置 BROWSER_API_BASE_URL；小程序端用本地化文案。
const SERVICE_HINT = '服务地址尚未配置，请联系管理员。'
const CONFIG_ERROR = '请先配置小程序服务地址'

Page({
  _lastFailed: '' as '' | 'options' | 'submit',
  data: {
    username: '', password: '', confirmation: '', register: false,
    registrationEnabled: false, loading: false, error: '', canRetry: false,
    actionCopy: ACTION_COPY,
  },
  async onLoad() {
    if (session()) { wx.switchTab({ url: '/pages/chat/index' }); return }
    await this.loadOptions()
  },
  async loadOptions() {
    this.setData({ error: '' })
    try {
      // 先校验本地服务地址，缺失时直接给出提示，避免发出无效请求。
      apiBase()
      const options = await request<Options>('/auth/options', 'GET', undefined, false)
      this.setData({ registrationEnabled: options.registration_enabled, canRetry: false })
      this._lastFailed = ''
    } catch (error) {
      const message = errorMessage(error)
      this._lastFailed = 'options'
      this.setData({
        error: message.indexOf(CONFIG_ERROR) >= 0 ? SERVICE_HINT : message,
        canRetry: true,
      })
    }
  },
  onUsername(e: WechatMiniprogram.Input) { this.setData({ username: e.detail.value }) },
  onPassword(e: WechatMiniprogram.Input) { this.setData({ password: e.detail.value }) },
  onConfirmation(e: WechatMiniprogram.Input) { this.setData({ confirmation: e.detail.value }) },
  toggleMode() { this.setData({ register: !this.data.register, error: '', canRetry: false }); this._lastFailed = '' },
  retry() {
    if (this._lastFailed === 'submit') void this.submit()
    else void this.loadOptions()
  },
  async submit() {
    if (this.data.loading) return
    const { username, password, register, confirmation } = this.data
    if (!/^[a-zA-Z0-9_]{3,32}$/.test(username) || password.length < 12 || password.length > 128) {
      this.setData({ error: '用户名为 3–32 位字母、数字或下划线，密码为 12–128 位', canRetry: false })
      this._lastFailed = ''
      return
    }
    if (register && confirmation !== password) {
      this.setData({ error: '两次密码不一致', canRetry: false })
      this._lastFailed = ''
      return
    }
    this.setData({ loading: true, error: '', canRetry: false })
    try {
      if (register) {
        await request('/auth/register', 'POST', { username, password }, false)
        this.setData({ register: false, confirmation: '' })
        wx.showToast({ title: '注册成功，请在登录页登录。', icon: 'none' })
        return
      }
      saveSession(await request<Auth>('/auth/login', 'POST', { username, password }, false))
      this.setData({ password: '', confirmation: '' })
      wx.switchTab({ url: '/pages/chat/index' })
    } catch (error) {
      this._lastFailed = 'submit'
      this.setData({ error: errorMessage(error), canRetry: true })
    } finally {
      this.setData({ loading: false })
    }
  },
})
