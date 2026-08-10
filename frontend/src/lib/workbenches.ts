/* eslint-disable @typescript-eslint/no-explicit-any */
import { apiFetch } from '@/lib/utils'

export type WorkbenchKey = 'register' | 'pix' | 'upi' | 'kakao' | 'gopay' | 'ideal' | 'gcash' | 'paypal'
export type WorkbenchEntryMode = 'auto_register' | 'existing_accounts' | 'manual_token'

export type LocalWorkbenchManifest = {
  key: 'direct-card'
  titleZh: string
  titleEn: string
  route: string
  descriptionZh: string
  descriptionEn: string
  order: number
}

// The direct-card protocol is an isolated local extension. Keep it outside
// WorkbenchKey so the generic Workbench pipeline never attempts to load it.
export const DIRECT_CARD_WORKBENCH: LocalWorkbenchManifest = {
  key: 'direct-card',
  titleZh: '直卡协议',
  titleEn: 'Direct card',
  route: '/workbench/direct-card',
  descriptionZh: '独立的提链、绑卡与支付流程',
  descriptionEn: 'Isolated link, card binding, and payment flow',
  order: 50,
}

export type WorkbenchManifest = {
  key: WorkbenchKey
  title: string
  route: string
  description?: string
  order?: number
  entry_modes?: WorkbenchEntryMode[]
}

export type ParsedCredential = {
  key: string
  credentialInputId?: string | number
  fingerprint: string
  email: string
  name: string
  subject: string
  expiresAt: string
  expired: boolean
  tokenPreview: string
  raw: string
  valid: boolean
  error?: string
}

export const FALLBACK_WORKBENCHES: WorkbenchManifest[] = [
  {
    key: 'register',
    title: '注册工作台',
    route: '/workbench/register',
    description: '省流无头或 Roxy 指纹注册、凭证导入与账号入库',
    order: 10,
    entry_modes: ['auto_register', 'existing_accounts', 'manual_token'],
  },
  {
    key: 'pix',
    title: 'PIX 提链',
    route: '/workbench/pix',
    description: '自动注册、已有账号或手动凭证提取 PIX 链接',
    order: 20,
    entry_modes: ['auto_register', 'existing_accounts', 'manual_token'],
  },
  {
    key: 'upi',
    title: 'UPI 提链',
    route: '/workbench/upi',
    description: '自动注册、已有账号或手动凭证提取 UPI 链接',
    order: 30,
    entry_modes: ['existing_accounts', 'manual_token'],
  },
  {
    key: 'kakao',
    title: '韩国提链',
    route: '/workbench/kakao',
    description: '自动注册、已有账号或手动凭证提取 Kakao/Nicepay 跳转链接',
    order: 40,
    entry_modes: ['existing_accounts', 'manual_token'],
  },
  {
    key: 'gopay',
    title: 'GoPay 提链',
    route: '/workbench/gopay',
    description: '参照韩国提链操作，ID 用于 Checkout/Provider，TH 用于 Promotion，输出 GoPay 0 IDR 链接',
    order: 45,
    entry_modes: ['existing_accounts', 'manual_token'],
  },
  {
    key: 'ideal',
    title: 'iDEAL 提链',
    route: '/workbench/ideal',
    description: '荷兰 NL Checkout/Provider 与 VN Promotion 的 iDEAL 批量提链',
    order: 50,
    entry_modes: ['existing_accounts', 'manual_token'],
  },
  {
    key: 'gcash',
    title: '菲律宾 GCash 提链',
    route: '/workbench/gcash',
    description: '菲律宾 PH/PHP Checkout、Promotion、账单填写与 GCash 扫码链接提取',
    order: 70,
    entry_modes: ['existing_accounts', 'manual_token'],
  },
  {
    key: 'paypal',
    title: 'PayPal 提链',
    route: '/workbench/paypal',
    description: '21 国账单轮转，主代理贯穿完整链路、跨区代理仅用于 Promotion，输出 PayPal BA 或 Stripe PM redirect',
    order: 60,
    entry_modes: ['existing_accounts', 'manual_token'],
  },
]

function normalizeManifest(item: any): WorkbenchManifest | null {
  const key = String(item?.key || item?.module_key || '') as WorkbenchKey
  if (!['register', 'pix', 'upi', 'kakao', 'gopay', 'ideal', 'gcash', 'paypal'].includes(key)) return null
  const fallback = FALLBACK_WORKBENCHES.find((entry) => entry.key === key)!
  return {
    ...fallback,
    ...item,
    key,
    route: item?.route || fallback.route,
    title: item?.title || fallback.title,
    entry_modes: Array.isArray(item?.entry_modes)
      ? item.entry_modes.filter((mode: string) =>
          ['auto_register', 'existing_accounts', 'manual_token'].includes(mode),
        )
      : fallback.entry_modes,
  }
}

export async function getWorkbenchManifests() {
  try {
    const response = await apiFetch('/workbenches')
    const source = Array.isArray(response) ? response : response?.items
    const items = (Array.isArray(source) ? source : [])
      .map(normalizeManifest)
      .filter(Boolean) as WorkbenchManifest[]
    if (items.length === 0) return FALLBACK_WORKBENCHES
    return items.sort((a, b) => Number(a.order || 0) - Number(b.order || 0))
  } catch {
    return FALLBACK_WORKBENCHES
  }
}

function decodeJwtPayload(token: string): Record<string, any> | null {
  const segments = token.split('.')
  if (segments.length < 2) return null
  try {
    const base64 = segments[1].replace(/-/g, '+').replace(/_/g, '/')
    const padded = base64.padEnd(Math.ceil(base64.length / 4) * 4, '=')
    const bytes = Uint8Array.from(atob(padded), (char) => char.charCodeAt(0))
    return JSON.parse(new TextDecoder().decode(bytes))
  } catch {
    return null
  }
}

function getPath(source: any, paths: string[]) {
  for (const path of paths) {
    const value = path.split('.').reduce((current, key) => current?.[key], source)
    if (value !== undefined && value !== null && value !== '') return value
  }
  return ''
}

function maskToken(token: string) {
  if (!token) return '-'
  if (token.length <= 18) return `${token.slice(0, 5)}••••${token.slice(-3)}`
  return `${token.slice(0, 10)}••••••${token.slice(-6)}`
}

function extractJsonCredential(value: any) {
  const token = String(
    getPath(value, [
      'access_token',
      'accessToken',
      'token',
      'session.access_token',
      'session.accessToken',
      'auth.access_token',
    ]) || '',
  ).trim()
  return {
    token,
    email: String(getPath(value, ['email', 'user.email', 'account.email', 'session.user.email']) || ''),
    name: String(getPath(value, ['name', 'user.name', 'account.name', 'session.user.name']) || ''),
    subject: String(getPath(value, ['sub', 'subject', 'user.id', 'account.id']) || ''),
  }
}

function splitCredentialInput(value: string): Array<{ raw: string; parsed?: any }> {
  const text = value.trim()
  if (!text) return []
  try {
    const parsed = JSON.parse(text)
    if (Array.isArray(parsed)) {
      return parsed.map((item) => ({ raw: JSON.stringify(item), parsed: item }))
    }
    return [{ raw: text, parsed }]
  } catch {
    return text
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean)
      .map((raw) => {
        try {
          return { raw, parsed: JSON.parse(raw) }
        } catch {
          return { raw }
        }
      })
  }
}

export function parseCredentialsLocally(value: string): ParsedCredential[] {
  return splitCredentialInput(value).map(({ raw, parsed }, index) => {
    const extracted = parsed ? extractJsonCredential(parsed) : { token: raw, email: '', name: '', subject: '' }
    const payload = decodeJwtPayload(extracted.token)
    const expiresUnix = Number(payload?.exp || getPath(parsed, ['expires_at', 'expiresAt']) || 0)
    const expiresAt = expiresUnix
      ? new Date(expiresUnix > 10_000_000_000 ? expiresUnix : expiresUnix * 1000).toISOString()
      : ''
    const expired = Boolean(expiresAt && new Date(expiresAt).getTime() <= Date.now())
    const email = String(extracted.email || payload?.email || payload?.['https://api.openai.com/profile']?.email || '')
    const name = String(extracted.name || payload?.name || '')
    const subject = String(extracted.subject || payload?.sub || '')
    const valid = Boolean(extracted.token && (payload || extracted.token.length > 40))
    return {
      key: `local-${index}-${extracted.token.slice(-12)}`,
      fingerprint: extracted.token ? `${extracted.token.slice(0, 8)}…${extracted.token.slice(-8)}` : `item-${index + 1}`,
      email,
      name,
      subject,
      expiresAt,
      expired,
      tokenPreview: maskToken(extracted.token),
      raw,
      valid,
      error: valid ? (expired ? '凭证已过期' : undefined) : '未识别到有效 Access Token',
    }
  })
}

export function normalizeParsedCredentials(response: any, rawValue: string): ParsedCredential[] {
  const localItems = parseCredentialsLocally(rawValue)
  const source = Array.isArray(response?.items) ? response.items : []
  if (source.length === 0) return localItems
  return source.map((item: any, index: number) => {
    const local = localItems[index]
    const expired = Boolean(item?.expired)
    return {
      key: String(item?.fingerprint || item?.credential_input_id || item?.id || `remote-${index}`),
      credentialInputId: item?.credential_input_id ?? item?.id,
      fingerprint: String(item?.fingerprint || local?.fingerprint || `item-${index + 1}`),
      email: String(item?.email || local?.email || ''),
      name: String(item?.name || local?.name || ''),
      subject: String(item?.subject || local?.subject || ''),
      expiresAt: String(item?.expires_at || local?.expiresAt || ''),
      expired,
      tokenPreview: String(item?.token_preview || local?.tokenPreview || '-'),
      raw: local?.raw || '',
      valid: item?.valid !== false && !item?.error,
      error: item?.error ? String(item.error) : expired ? '凭证已过期' : undefined,
    }
  })
}

export function normalizeProfile(response: any) {
  const profile = response && Object.prototype.hasOwnProperty.call(response, 'profile')
    ? response.profile
    : response
  if (!profile || typeof profile !== 'object') return null
  const config = profile.config && typeof profile.config === 'object'
    ? profile.config
    : profile.config_json && typeof profile.config_json === 'object'
      ? profile.config_json
      : {}
  return { ...profile, config }
}

export function normalizeRun(response: any) {
  if (response && Object.prototype.hasOwnProperty.call(response, 'run')) {
    return response.run || null
  }
  return response || null
}

export function normalizeList(response: any) {
  if (Array.isArray(response)) return response
  if (Array.isArray(response?.items)) return response.items
  return []
}
