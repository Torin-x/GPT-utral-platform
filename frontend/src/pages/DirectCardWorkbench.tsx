/* eslint-disable @typescript-eslint/no-explicit-any */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertCircle,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  CircleStop,
  Copy,
  CreditCard,
  Download,
  ExternalLink,
  FileKey2,
  Layers3,
  Link2,
  Loader2,
  Network,
  Play,
  RefreshCw,
  Search,
  ShieldCheck,
  Trash2,
  Users,
  XCircle,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { CompactProxyPoolRow } from '@/pages/Workbench'
import { useI18n } from '@/lib/i18n-context'
import { apiFetch, cn, triggerBrowserDownload } from '@/lib/utils'

type FlowMode = 'full' | 'bind_only' | 'link_pay' | 'link_only'
type AccountSource = 'library' | 'manual'
type RowStatus = 'pending' | 'preparing' | 'queued' | 'running' | 'done' | 'error' | 'stopped'

type QueueAccount = {
  key: string
  email: string
  accountId: string
  accessToken: string
  source: AccountSource
  storedId?: number
  tokenPreview: string
}

type TaskStep = {
  key: string
  label?: string
  status: 'pending' | 'running' | 'done' | 'error'
  detail?: string
}

type RunRow = {
  key: string
  email: string
  accountId: string
  source: AccountSource
  wave: number
  status: RowStatus
  progress: number
  stage: string
  taskId?: string
  steps: TaskStep[]
  error?: string
  link?: string
  startedAt?: number
  finishedAt?: number
}

type Billing = {
  name?: string
  email?: string
  phone?: string
  line1?: string
  line2?: string
  city?: string
  state?: string
  postal_code?: string
  country?: string
}

type Preflight = {
  publishable_key?: string
  checkout_id?: string
  link?: string
  fingerprint?: string
}

type ServiceInfo = {
  service?: string
  isolated_runtime?: boolean
  task_persistence?: string
  aligned_batch_limit?: number
  raw_card_data_on_server?: boolean
  stop_behavior?: string
  proxy_regions?: {
    bind_payment?: { country?: string; currency?: string; fingerprint_region?: string }
    link_extraction?: { country?: string; currency?: string }
  }
}

type DirectCardConfig = {
  bind_proxy_pool: string
  promo_proxy_pool: string
  flow_mode: FlowMode
  concurrency: number
}

type ProfileSaveState = 'loading' | 'saved' | 'saving' | 'failed'
type StripeCardElement = {
  mount: (target: HTMLElement) => void
  unmount: () => void
  on: (event: 'change', handler: (value: { complete: boolean; error?: { message?: string } }) => void) => void
}

type StripeInstance = {
  elements: (options?: Record<string, unknown>) => {
    create: (type: 'card', options?: Record<string, unknown>) => StripeCardElement
  }
  createPaymentMethod: (options: {
    type: 'card'
    card: StripeCardElement
    billing_details: Record<string, unknown>
  }) => Promise<{
    paymentMethod?: { id: string; card?: { last4?: string } }
    error?: { message?: string }
  }>
}

declare global {
  interface Window {
    Stripe?: (publishableKey: string) => StripeInstance
  }
}

const MODE_OPTIONS: Array<{
  value: FlowMode
  zh: string
  en: string
  zhHelp: string
  enHelp: string
}> = [
  {
    value: 'full',
    zh: '完整流程',
    en: 'Full flow',
    zhHelp: '首次提链 → 绑卡 → 二次提链 → 支付 → 校验',
    enHelp: 'First link → bind → refresh link → pay → verify',
  },
  {
    value: 'bind_only',
    zh: '仅绑卡',
    en: 'Bind only',
    zhHelp: '完成 SetupIntent 绑卡后停止',
    enHelp: 'Stop after the SetupIntent card binding',
  },
  {
    value: 'link_pay',
    zh: '提链支付',
    en: 'Link & pay',
    zhHelp: '使用支付方式刷新链接并完成支付',
    enHelp: 'Refresh the checkout and pay with the card method',
  },
  {
    value: 'link_only',
    zh: '仅提链',
    en: 'Link only',
    zhHelp: '只使用提链代理池，不加载卡片',
    enHelp: 'Use only the link proxy pool; no card is loaded',
  },
]

const STEP_LABELS: Record<string, [string, string]> = {
  proxy: ['分配代理', 'Assign proxies'],
  card_method: ['生成支付方式', 'Create payment method'],
  fingerprint: ['加载指纹', 'Load fingerprint'],
  first_link: ['首次提链', 'First link'],
  bind: ['绑卡', 'Bind card'],
  payment_prepare: ['验证支付方式', 'Prepare payment'],
  second_link: ['刷新支付链接', 'Refresh link'],
  payment: ['提交支付', 'Submit payment'],
  verify: ['结果校验', 'Verify result'],
}

const TERMINAL = new Set<RowStatus>(['done', 'error', 'stopped'])

function tr(language: string, zh: string, en: string) {
  return language === 'zh-CN' ? zh : en
}

function errorMessage(value: unknown) {
  const raw = value instanceof Error ? value.message : String(value || '')
  try {
    const parsed = JSON.parse(raw)
    return String(parsed?.detail || parsed?.error || raw)
  } catch {
    return raw.replace(/^Error:\s*/i, '') || 'Unknown error'
  }
}

function jwtPayload(token: string): Record<string, any> | null {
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

function nestedValue(source: any, paths: string[]) {
  for (const path of paths) {
    const value = path.split('.').reduce((current, part) => current?.[part], source)
    if (value !== undefined && value !== null && value !== '') return value
  }
  return ''
}

function tokenPreview(token: string) {
  if (token.length <= 20) return token.slice(0, 5) + '••••' + token.slice(-3)
  return token.slice(0, 9) + '••••••' + token.slice(-6)
}

function accountContext(token: string, source?: any) {
  const payload = jwtPayload(token) || {}
  const auth = payload['https://api.openai.com/auth'] || {}
  const profile = payload['https://api.openai.com/profile'] || {}
  return {
    email: String(
      nestedValue(source, ['email', 'user.email', 'account.email'])
      || profile?.email
      || payload.email
      || '',
    ),
    accountId: String(
      auth?.chatgpt_account_id
      || auth?.account_id
      || payload.chatgpt_account_id
      || payload.account_id
      || payload.sub
      || '',
    ),
  }
}

function accessTokenFromAccount(account: any) {
  const direct = String(account?.primary_token || account?.access_token || account?.accessToken || '').trim()
  if (direct) return direct
  const credentials = account?.credentials
  if (Array.isArray(credentials)) {
    const item = credentials.find((entry: any) => {
      const key = String(entry?.key || entry?.credential_type || entry?.type || '').toLowerCase()
      return ['access_token', 'accesstoken', 'token', 'legacy_token'].includes(key) && entry?.value
    })
    return String(item?.value || '').trim()
  }
  if (credentials && typeof credentials === 'object') {
    return String(
      credentials.access_token
      || credentials.accessToken
      || credentials.token
      || credentials.legacy_token
      || '',
    ).trim()
  }
  return ''
}

function parseManualTokens(raw: string): QueueAccount[] {
  const text = raw.trim()
  if (!text) return []
  let sources: any[] = []
  try {
    const parsed = JSON.parse(text)
    sources = Array.isArray(parsed) ? parsed : [parsed]
  } catch {
    sources = text.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
  }
  const seen = new Set<string>()
  const result: QueueAccount[] = []
  sources.forEach((source, index) => {
    let token = ''
    if (typeof source === 'string') {
      const jwt = source.match(/eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*)?/)
      token = String(jwt?.[0] || source.split(/[-|,;\t ]+/).find((part) => part.length > 80) || source).trim()
    } else {
      token = String(nestedValue(source, [
        'access_token',
        'accessToken',
        'token',
        'session.access_token',
        'session.accessToken',
        'auth.access_token',
      ]) || '').trim()
    }
    if (!token || token.length < 40 || seen.has(token)) return
    seen.add(token)
    const context = accountContext(token, source)
    const identity = context.accountId || context.email || token.slice(-18)
    result.push({
      key: 'manual:' + identity + ':' + index,
      email: context.email || 'manual-' + (index + 1),
      accountId: context.accountId,
      accessToken: token,
      source: 'manual',
      tokenPreview: tokenPreview(token),
    })
  })
  return result
}

function proxyCount(value: string) {
  return value.split(/[\r\n,;]+/).map((item) => item.trim()).filter(Boolean).length
}

function assignedProxyPool(value: string, absoluteIndex: number) {
  const pool = value.split(/[\r\n,;]+/).map((item) => item.trim()).filter(Boolean)
  if (pool.length === 0) return ''
  const count = Math.min(4, pool.length)
  const start = ((absoluteIndex % pool.length) + pool.length) % pool.length
  return Array.from({ length: count }, (_item, offset) => pool[(start + offset) % pool.length]).join('\n')
}

function escapeCsv(value: unknown) {
  const text = String(value ?? '')
  return /[",\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text
}

function formatTimestamp(value?: number) {
  if (!value) return '—'
  return new Date(value * 1000).toLocaleString()
}

function proxyCountryLabel(code: string, language: string) {
  const normalized = code.trim().toUpperCase()
  if (normalized === 'US') return tr(language, 'US · 美国', 'US · United States')
  if (normalized === 'PH') return tr(language, 'PH · 菲律宾', 'PH · Philippines')
  return normalized || tr(language, '未知地区', 'Unknown region')
}

async function copyText(value: string) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(value)
    return
  }
  const textarea = document.createElement('textarea')
  textarea.value = value
  document.body.appendChild(textarea)
  textarea.select()
  document.execCommand('copy')
  textarea.remove()
}

function loadStripeScript() {
  if (window.Stripe) return Promise.resolve()
  return new Promise<void>((resolve, reject) => {
    const existing = document.querySelector<HTMLScriptElement>('script[data-direct-card-stripe]')
    if (existing) {
      if (existing.dataset.directCardStripeState === 'error' || existing.dataset.directCardStripeState === 'loaded') {
        existing.remove()
      } else {
        existing.addEventListener('load', () => resolve(), { once: true })
        existing.addEventListener('error', () => reject(new Error('Stripe.js failed to load')), { once: true })
        return
      }
    }
    const script = document.createElement('script')
    script.src = 'https://js.stripe.com/v3/'
    script.async = true
    script.dataset.directCardStripe = 'true'
    script.dataset.directCardStripeState = 'loading'
    script.onload = () => {
      script.dataset.directCardStripeState = 'loaded'
      resolve()
    }
    script.onerror = () => {
      script.dataset.directCardStripeState = 'error'
      script.remove()
      reject(new Error('Stripe.js failed to load'))
    }
    document.head.appendChild(script)
  })
}

function StatusBadge({ status, language }: { status: RowStatus; language: string }) {
  const meta: Record<RowStatus, { variant: 'secondary' | 'default' | 'success' | 'danger' | 'warning'; zh: string; en: string }> = {
    pending: { variant: 'secondary', zh: '等待', en: 'Pending' },
    preparing: { variant: 'default', zh: '准备中', en: 'Preparing' },
    queued: { variant: 'default', zh: '已排队', en: 'Queued' },
    running: { variant: 'default', zh: '运行中', en: 'Running' },
    done: { variant: 'success', zh: '完成', en: 'Done' },
    error: { variant: 'danger', zh: '失败', en: 'Failed' },
    stopped: { variant: 'warning', zh: '已停止', en: 'Stopped' },
  }
  const item = meta[status]
  return <Badge variant={item.variant}>{status === 'running' ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}{tr(language, item.zh, item.en)}</Badge>
}

export default function DirectCardWorkbench() {
  const { language } = useI18n()
  const [libraryAccounts, setLibraryAccounts] = useState<any[]>([])
  const [libraryTotal, setLibraryTotal] = useState(0)
  const [libraryPage, setLibraryPage] = useState(1)
  const [libraryPageSize, setLibraryPageSize] = useState(20)
  const [librarySearch, setLibrarySearch] = useState('')
  const [appliedSearch, setAppliedSearch] = useState('')
  const [libraryLoading, setLibraryLoading] = useState(false)
  const [libraryError, setLibraryError] = useState('')
  const [manualInput, setManualInput] = useState('')
  const [queue, setQueue] = useState<QueueAccount[]>([])
  const [queueSelection, setQueueSelection] = useState<Set<string>>(new Set())

  const [bindProxyPool, setBindProxyPool] = useState('')
  const [promoProxyPool, setPromoProxyPool] = useState('')
  const [mode, setMode] = useState<FlowMode>('full')
  const [concurrency, setConcurrency] = useState(5)
  const [profileSaveState, setProfileSaveState] = useState<ProfileSaveState>('loading')
  const [profileUpdatedAt, setProfileUpdatedAt] = useState('')
  const [profileLoaded, setProfileLoaded] = useState(false)
  const profileRef = useRef<any>(null)
  const lastSavedConfigRef = useRef('')
  const profileSaveQueueRef = useRef<Promise<unknown>>(Promise.resolve())
  const profilePendingSavesRef = useRef(0)

  const [stripeKey, setStripeKey] = useState('')
  const [stripeLoading, setStripeLoading] = useState(false)
  const [cardComplete, setCardComplete] = useState(false)
  const [cardError, setCardError] = useState('')
  const stripeHostRef = useRef<HTMLDivElement>(null)
  const stripeRef = useRef<StripeInstance | null>(null)
  const stripeCardRef = useRef<StripeCardElement | null>(null)
  const preflightRef = useRef(new Map<string, Preflight>())

  const unmountStripeCard = useCallback(() => {
    try {
      stripeCardRef.current?.unmount()
    } catch {
      // Stripe may already have removed the iframe during a mode switch or teardown.
    }
    stripeCardRef.current = null
    stripeRef.current = null
  }, [])

  const resetStripeCard = useCallback(() => {
    unmountStripeCard()
    stripeHostRef.current?.replaceChildren()
    setStripeKey('')
    setCardComplete(false)
    setCardError('')
  }, [unmountStripeCard])

  const [rows, setRows] = useState<RunRow[]>([])
  const [running, setRunning] = useState(false)
  const [stopRequested, setStopRequested] = useState(false)
  const stopRequestedRef = useRef(false)
  const [pageError, setPageError] = useState('')
  const [copiedKey, setCopiedKey] = useState('')
  const [serviceInfo, setServiceInfo] = useState<ServiceInfo | null>(null)
  const [serviceInfoError, setServiceInfoError] = useState('')

  const persistProfile = useCallback((config: DirectCardConfig, force = false) => {
    const serialized = JSON.stringify(config)
    if (!force && serialized === lastSavedConfigRef.current) return Promise.resolve(true)
    profilePendingSavesRef.current += 1
    setProfileSaveState('saving')

    const save = async () => {
      const response = await apiFetch('/direct-card/profile', {
        method: 'PUT',
        body: JSON.stringify({
          config,
          expected_revision: Number(profileRef.current?.revision || 0),
        }),
      })
      profileRef.current = response?.profile || null
      lastSavedConfigRef.current = serialized
      setProfileUpdatedAt(String(response?.profile?.updated_at || new Date().toISOString()))
      return true
    }

    const pending = profileSaveQueueRef.current.then(save, save)
    profileSaveQueueRef.current = pending.catch(() => undefined)
    return pending.then(
      (result) => {
        profilePendingSavesRef.current = Math.max(0, profilePendingSavesRef.current - 1)
        if (profilePendingSavesRef.current === 0) setProfileSaveState('saved')
        return result
      },
      (error) => {
        profilePendingSavesRef.current = Math.max(0, profilePendingSavesRef.current - 1)
        if (profilePendingSavesRef.current === 0) setProfileSaveState('failed')
        throw error
      },
    )
  }, [])

  const loadLibrary = useCallback(async () => {
    setLibraryLoading(true)
    setLibraryError('')
    try {
      const params = new URLSearchParams({
        platform: 'chatgpt',
        page: String(libraryPage),
        page_size: String(libraryPageSize),
      })
      if (appliedSearch) params.set('email', appliedSearch)
      const response = await apiFetch('/accounts?' + params.toString())
      setLibraryAccounts(Array.isArray(response?.items) ? response.items : [])
      setLibraryTotal(Number(response?.total || 0))
    } catch (error) {
      setLibraryError(errorMessage(error))
    } finally {
      setLibraryLoading(false)
    }
  }, [appliedSearch, libraryPage, libraryPageSize])

  useEffect(() => {
    void loadLibrary()
  }, [loadLibrary])

  useEffect(() => {
    let active = true
    apiFetch('/direct-card/info')
      .then((response) => {
        if (!active) return
        setServiceInfo(response)
        setServiceInfoError('')
      })
      .catch((error) => {
        if (!active) return
        setServiceInfo(null)
        setServiceInfoError(errorMessage(error))
      })
    return () => {
      active = false
    }
  }, [])

  useEffect(() => {
    let active = true
    setProfileSaveState('loading')
    apiFetch('/direct-card/profile')
      .then((response) => {
        if (!active) return
        const profile = response?.profile || null
        const config = (profile?.config || response?.config || {}) as Partial<DirectCardConfig>
        const nextMode = ['full', 'bind_only', 'link_pay', 'link_only'].includes(String(config.flow_mode))
          ? config.flow_mode as FlowMode
          : 'full'
        const nextConfig: DirectCardConfig = {
          bind_proxy_pool: String(config.bind_proxy_pool || ''),
          promo_proxy_pool: String(config.promo_proxy_pool || ''),
          flow_mode: nextMode,
          concurrency: Math.max(1, Math.min(50, Number(config.concurrency || 5))),
        }
        profileRef.current = profile
        lastSavedConfigRef.current = profile ? JSON.stringify(nextConfig) : ''
        setBindProxyPool(nextConfig.bind_proxy_pool)
        setPromoProxyPool(nextConfig.promo_proxy_pool)
        setMode(nextConfig.flow_mode)
        setConcurrency(nextConfig.concurrency)
        setProfileUpdatedAt(String(profile?.updated_at || ''))
        setProfileSaveState('saved')
      })
      .catch((error) => {
        if (!active) return
        lastSavedConfigRef.current = ''
        setProfileSaveState('failed')
        setPageError(errorMessage(error))
      })
      .finally(() => {
        if (active) setProfileLoaded(true)
      })
    return () => {
      active = false
    }
  }, [])
  useEffect(() => {
    preflightRef.current.clear()
  }, [bindProxyPool, promoProxyPool, mode])

  useEffect(() => {
    if (mode === 'link_only') resetStripeCard()
  }, [mode, resetStripeCard])

  useEffect(() => () => {
    stopRequestedRef.current = true
    unmountStripeCard()
  }, [unmountStripeCard])

  const queuedKeys = useMemo(() => new Set(queue.map((item) => item.key)), [queue])
  const totalPages = Math.max(1, Math.ceil(libraryTotal / libraryPageSize))
  const selectedMode = MODE_OPTIONS.find((item) => item.value === mode) || MODE_OPTIONS[0]
  const bindProxyCountry = String(serviceInfo?.proxy_regions?.bind_payment?.country || 'US').toUpperCase()
  const bindProxyCurrency = String(serviceInfo?.proxy_regions?.bind_payment?.currency || 'USD').toUpperCase()
  const promoProxyCountry = String(serviceInfo?.proxy_regions?.link_extraction?.country || 'PH').toUpperCase()
  const promoProxyCurrency = String(serviceInfo?.proxy_regions?.link_extraction?.currency || 'PHP').toUpperCase()
  const directCardConfig = useMemo<DirectCardConfig>(() => ({
    bind_proxy_pool: bindProxyPool,
    promo_proxy_pool: promoProxyPool,
    flow_mode: mode,
    concurrency,
  }), [bindProxyPool, concurrency, mode, promoProxyPool])
  const profileBusy = !profileLoaded || profileSaveState === 'loading' || profileSaveState === 'saving'

  useEffect(() => {
    if (!profileLoaded || running || profileSaveState === 'loading' || profileSaveState === 'saving') return
    if (JSON.stringify(directCardConfig) === lastSavedConfigRef.current) return
    const timer = window.setTimeout(() => {
      void persistProfile(directCardConfig).catch((error) => setPageError(errorMessage(error)))
    }, 750)
    return () => window.clearTimeout(timer)
  }, [directCardConfig, persistProfile, profileLoaded, profileSaveState, running])

  const saveProxyPool = useCallback(async (key: 'bind_proxy_pool' | 'promo_proxy_pool', value: string) => {
    const nextConfig = { ...directCardConfig, [key]: value }
    if (key === 'bind_proxy_pool') setBindProxyPool(value)
    else setPromoProxyPool(value)
    try {
      return await persistProfile(nextConfig, true)
    } catch (error) {
      setPageError(errorMessage(error))
      return false
    }
  }, [directCardConfig, persistProfile])

  const addLibraryAccount = (account: any) => {
    const token = accessTokenFromAccount(account)
    if (!token) {
      setPageError(tr(language, '该账号没有可用 Access Token。', 'This account has no usable Access Token.'))
      return
    }
    const context = accountContext(token, account)
    const item: QueueAccount = {
      key: 'library:' + String(account.id),
      email: String(account.email || context.email || 'account-' + account.id),
      accountId: String(account.user_id || context.accountId || ''),
      accessToken: token,
      source: 'library',
      storedId: Number(account.id),
      tokenPreview: tokenPreview(token),
    }
    setQueue((current) => current.some((entry) => entry.key === item.key) ? current : [...current, item])
    setPageError('')
  }

  const toggleLibraryAccount = (account: any) => {
    const key = 'library:' + String(account.id)
    if (queuedKeys.has(key)) {
      setQueue((current) => current.filter((item) => item.key !== key))
      setQueueSelection((current) => {
        const next = new Set(current)
        next.delete(key)
        return next
      })
      return
    }
    addLibraryAccount(account)
  }

  const importManual = () => {
    const parsed = parseManualTokens(manualInput)
    if (parsed.length === 0) {
      setPageError(tr(language, '没有识别到有效 AT，请每行粘贴一条 AT 或 Session JSON。', 'No valid token found. Paste one AT or session JSON per line.'))
      return
    }
    setQueue((current) => {
      const identities = new Set(current.map((item) => item.accountId || item.accessToken))
      const additions = parsed.filter((item) => {
        const identity = item.accountId || item.accessToken
        if (identities.has(identity)) return false
        identities.add(identity)
        return true
      })
      return [...current, ...additions]
    })
    setManualInput('')
    setPageError('')
  }

  const removeQueueSelection = () => {
    setQueue((current) => current.filter((item) => !queueSelection.has(item.key)))
    setQueueSelection(new Set())
  }

  const ensurePreflight = useCallback(async (account: QueueAccount, absoluteIndex: number) => {
    const cacheKey = account.key + ':slot:' + absoluteIndex
    const cached = preflightRef.current.get(cacheKey)
    if (cached) return cached
    const assignedBindPool = assignedProxyPool(bindProxyPool, absoluteIndex)
    const assignedPromoPool = assignedProxyPool(promoProxyPool, absoluteIndex)
    const response = await apiFetch('/direct-card/preflight', {
      method: 'POST',
      body: JSON.stringify({
        access_token: account.accessToken,
        bind_proxy_pool: assignedBindPool,
        promo_proxy_pool: assignedPromoPool,
        flow_mode: mode,
      }),
    }) as Preflight
    preflightRef.current.set(cacheKey, response)
    return response
  }, [bindProxyPool, mode, promoProxyPool])

  const initializeCard = async () => {
    const first = queue[0]
    if (!first) {
      setPageError(tr(language, '请先加入至少一个账号。', 'Add at least one account first.'))
      return
    }
    if (!bindProxyPool.trim() || !promoProxyPool.trim()) {
      setPageError(tr(language, '加载卡片前请先填写两个代理池。', 'Enter both proxy pools before loading the card.'))
      return
    }
    resetStripeCard()
    setStripeLoading(true)
    setPageError('')
    try {
      await persistProfile(directCardConfig)
      const preflight = await ensurePreflight(first, 0)
      const publishableKey = String(preflight.publishable_key || '')
      if (!publishableKey.startsWith('pk_')) throw new Error('Preflight did not return a Stripe publishable key')
      await loadStripeScript()
      if (!window.Stripe || !stripeHostRef.current) throw new Error('Stripe Elements is unavailable')
      const stripe = window.Stripe(publishableKey)
      const elements = stripe.elements()
      const light = document.documentElement.classList.contains('light')
      const card = elements.create('card', {
        hidePostalCode: true,
        style: {
          base: {
            color: light ? '#172033' : '#edf2ff',
            iconColor: light ? '#52617a' : '#a8b3c7',
            fontFamily: 'Inter, system-ui, sans-serif',
            fontSize: '15px',
            '::placeholder': { color: light ? '#8792a8' : '#6f7b91' },
          },
          invalid: { color: '#ef4444', iconColor: '#ef4444' },
        },
      })
      card.on('change', (event) => {
        setCardComplete(Boolean(event.complete))
        setCardError(String(event.error?.message || ''))
      })
      stripeHostRef.current.replaceChildren()
      card.mount(stripeHostRef.current)
      stripeRef.current = stripe
      stripeCardRef.current = card
      setStripeKey(publishableKey)
      setCardComplete(false)
    } catch (error) {
      setPageError(errorMessage(error))
    } finally {
      setStripeLoading(false)
    }
  }

  const updateRow = useCallback((key: string, update: Partial<RunRow>) => {
    setRows((current) => current.map((row) => row.key === key ? { ...row, ...update } : row))
  }, [])

  const fetchBilling = async (account: QueueAccount) => {
    const response = await apiFetch('/direct-card/billing-address', {
      method: 'POST',
      body: JSON.stringify({ email: account.email }),
    })
    const billing = { ...(response?.billing || {}) } as Billing
    if (!billing.email && account.email) billing.email = account.email
    return billing
  }

  const createPaymentMethod = async (billing: Billing) => {
    if (!stripeRef.current || !stripeCardRef.current || !cardComplete) {
      throw new Error(tr(language, 'Stripe 卡片尚未填写完整。', 'The Stripe card form is incomplete.'))
    }
    const response = await stripeRef.current.createPaymentMethod({
      type: 'card',
      card: stripeCardRef.current,
      billing_details: {
        name: billing.name,
        email: billing.email,
        phone: billing.phone,
        address: {
          line1: billing.line1,
          line2: billing.line2,
          city: billing.city,
          state: billing.state,
          postal_code: billing.postal_code,
          country: billing.country,
        },
      },
    })
    if (response.error || !response.paymentMethod?.id) {
      throw new Error(response.error?.message || 'Stripe could not create the PaymentMethod')
    }
    return {
      id: response.paymentMethod.id,
      last4: String(response.paymentMethod.card?.last4 || ''),
    }
  }

  const pollWave = useCallback(async (items: Array<{ client_id: string; task_id: string }>) => {
    const active = new Map(items.map((item) => [item.client_id, { taskId: item.task_id, failures: 0 }]))
    while (active.size > 0) {
      await Promise.all(Array.from(active.entries()).map(async ([key, meta]) => {
        try {
          const response = await apiFetch('/direct-card/tasks/' + encodeURIComponent(meta.taskId))
          const task = response?.task || response
          const status = String(task?.status || 'running')
          const terminalStatus: RowStatus = status === 'done' ? 'done' : status === 'error' ? 'error' : status === 'queued' ? 'queued' : 'running'
          updateRow(key, {
            taskId: meta.taskId,
            status: terminalStatus,
            progress: Number(task?.progress || 0),
            stage: String(task?.stage || ''),
            steps: Array.isArray(task?.steps) ? task.steps : [],
            error: String(task?.error || ''),
            link: String(task?.result?.checkout_link || task?.result?.link || ''),
            startedAt: Number(task?.started_at || 0) || undefined,
            finishedAt: Number(task?.finished_at || 0) || undefined,
          })
          if (status === 'done' || status === 'error') active.delete(key)
          else meta.failures = 0
        } catch (error) {
          meta.failures += 1
          if (meta.failures >= 5) {
            updateRow(key, {
              status: 'error',
              progress: 100,
              error: tr(language, '任务轮询失败：', 'Task polling failed: ') + errorMessage(error),
              finishedAt: Date.now() / 1000,
            })
            active.delete(key)
          }
        }
      }))
      if (active.size > 0) await new Promise((resolve) => window.setTimeout(resolve, 900))
    }
  }, [language, updateRow])

  const validateRun = () => {
    if (queue.length === 0) return tr(language, '请先加入至少一个账号。', 'Add at least one account.')
    if (queue.length > 500) return tr(language, '单次运行最多加入 500 个账号。', 'A run can contain at most 500 accounts.')
    if (!promoProxyPool.trim()) return tr(language, '请填写提链代理池。', 'Enter the link proxy pool.')
    if (mode !== 'link_only' && !bindProxyPool.trim()) return tr(language, '请填写绑卡/支付代理池。', 'Enter the bind/payment proxy pool.')
    if (mode !== 'link_only' && (!stripeKey || !cardComplete)) {
      return tr(language, '请先加载 Stripe Elements 并完整填写卡片。', 'Load Stripe Elements and complete the card form first.')
    }
    return ''
  }

  const startRun = async () => {
    const validation = validateRun()
    if (validation) {
      setPageError(validation)
      return
    }
    try {
      await persistProfile(directCardConfig)
    } catch (error) {
      setPageError(errorMessage(error))
      return
    }
    const accounts = [...queue]
    const waveSize = Math.max(1, Math.min(50, Number(concurrency) || 1))
    const initialRows: RunRow[] = accounts.map((account, index) => ({
      key: account.key,
      email: account.email,
      accountId: account.accountId,
      source: account.source,
      wave: Math.floor(index / waveSize) + 1,
      status: 'pending',
      progress: 0,
      stage: tr(language, '等待波次', 'Waiting for wave'),
      steps: [],
    }))
    setRows(initialRows)
    setRunning(true)
    setStopRequested(false)
    stopRequestedRef.current = false
    setPageError('')

    try {
      for (let offset = 0; offset < accounts.length; offset += waveSize) {
        if (offset > 0 && stopRequestedRef.current) break
        const wave = accounts.slice(offset, offset + waveSize)
        const batchTasks: Array<{ client_id: string; payload: Record<string, unknown> }> = []

        for (let waveIndex = 0; waveIndex < wave.length; waveIndex += 1) {
          const account = wave[waveIndex]
          const absoluteIndex = offset + waveIndex
          updateRow(account.key, {
            status: 'preparing',
            progress: 2,
            stage: tr(language, '运行预检并准备支付方式', 'Running preflight and preparing payment method'),
          })
          try {
            const preflight = await ensurePreflight(account, absoluteIndex)
            let billing: Billing = {}
            let paymentMethod = { id: '', last4: '' }
            if (mode !== 'link_only') {
              const accountKey = String(preflight.publishable_key || '')
              if (accountKey && accountKey !== stripeKey) {
                throw new Error(tr(
                  language,
                  '该账号返回了不同的 Stripe 公钥，无法复用当前卡片输入。',
                  'This account returned a different Stripe key, so the current card element cannot be reused.',
                ))
              }
              billing = await fetchBilling(account)
              paymentMethod = await createPaymentMethod(billing)
            }
            batchTasks.push({
              client_id: account.key,
              payload: {
                access_token: account.accessToken,
                bind_proxy_pool: assignedProxyPool(bindProxyPool, absoluteIndex),
                promo_proxy_pool: assignedProxyPool(promoProxyPool, absoluteIndex),
                flow_mode: mode,
                payment_method_id: paymentMethod.id,
                card_last4: paymentMethod.last4,
                billing,
              },
            })
            updateRow(account.key, {
              status: 'queued',
              progress: 4,
              stage: tr(language, '支付方式已就绪，等待同波次起跑', 'Payment method ready; waiting for aligned start'),
            })
          } catch (error) {
            updateRow(account.key, {
              status: 'error',
              progress: 100,
              stage: tr(language, '准备失败', 'Preparation failed'),
              error: errorMessage(error),
              finishedAt: Date.now() / 1000,
            })
          }
        }

        if (batchTasks.length > 0) {
          try {
            const response = await apiFetch('/direct-card/tasks/batch', {
              method: 'POST',
              body: JSON.stringify({ tasks: batchTasks, start_delay_ms: 250 }),
            })
            const items = Array.isArray(response?.items) ? response.items : []
            items.forEach((item: any) => updateRow(String(item.client_id), {
              taskId: String(item.task_id),
              status: 'queued',
              stage: tr(language, '同波次任务已提交', 'Aligned wave submitted'),
            }))
            await pollWave(items)
          } catch (error) {
            batchTasks.forEach((item) => updateRow(item.client_id, {
              status: 'error',
              progress: 100,
              stage: tr(language, '批量提交失败', 'Batch submission failed'),
              error: errorMessage(error),
              finishedAt: Date.now() / 1000,
            }))
          }
        }
      }

      if (stopRequestedRef.current) {
        setRows((current) => current.map((row) => TERMINAL.has(row.status) ? row : {
          ...row,
          status: 'stopped',
          stage: tr(language, '停止后未再启动此波次', 'Not started after stop request'),
        }))
      }
    } finally {
      setRunning(false)
    }
  }

  const requestStop = () => {
    stopRequestedRef.current = true
    setStopRequested(true)
  }

  const exportResults = () => {
    const header = ['email', 'account_id', 'source', 'wave', 'status', 'progress', 'stage', 'link', 'error', 'started_at', 'finished_at']
    const lines = rows.map((row) => [
      row.email,
      row.accountId,
      row.source,
      row.wave,
      row.status,
      row.progress,
      row.stage,
      row.link || '',
      row.error || '',
      formatTimestamp(row.startedAt),
      formatTimestamp(row.finishedAt),
    ].map(escapeCsv).join(','))
    const blob = new Blob(['\ufeff' + [header.join(','), ...lines].join('\r\n')], { type: 'text/csv;charset=utf-8' })
    triggerBrowserDownload(blob, 'direct-card-results-' + new Date().toISOString().replace(/[:.]/g, '-') + '.csv')
  }

  const completedCount = rows.filter((row) => TERMINAL.has(row.status)).length
  const successCount = rows.filter((row) => row.status === 'done').length
  const failedCount = rows.filter((row) => row.status === 'error').length
  const runningCount = rows.filter((row) => ['preparing', 'queued', 'running'].includes(row.status)).length
  const aggregateProgress = rows.length
    ? Math.round(rows.reduce((sum, row) => sum + Math.max(0, Math.min(100, row.progress)), 0) / rows.length)
    : 0

  return (
    <div className="workbench-page space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]">
              <CreditCard className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-xl font-semibold text-[var(--text-primary)]">
                {tr(language, '直卡协议工作台', 'Direct-card workbench')}
              </h1>
              <p className="mt-0.5 text-xs text-[var(--text-muted)]">
                {tr(
                  language,
                  '沿用韩国提链的账号队列、双代理与分账号进度交互；协议运行时保持独立。',
                  'Uses the Kakao-style account queue, dual proxies, and per-account progress while keeping the protocol runtime isolated.',
                )}
              </p>
            </div>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={profileSaveState === 'failed' ? 'danger' : profileSaveState === 'saved' ? 'success' : 'default'}>
            {profileSaveState === 'loading' || profileSaveState === 'saving' ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : profileSaveState === 'saved' ? <Check className="mr-1 h-3 w-3" /> : <AlertCircle className="mr-1 h-3 w-3" />}
            {profileSaveState === 'loading'
              ? tr(language, '正在加载配置', 'Loading configuration')
              : profileSaveState === 'saving'
                ? tr(language, '正在保存配置', 'Saving configuration')
                : profileSaveState === 'saved'
                  ? tr(language, '配置已存数据库', 'Configuration saved in database')
                  : tr(language, '配置保存失败', 'Configuration save failed')}
          </Badge>
          <Badge variant={serviceInfo?.raw_card_data_on_server === false ? 'success' : 'secondary'}><ShieldCheck className="mr-1 h-3 w-3" />{tr(language, '卡号仅进入 Stripe iframe', 'Card data stays in Stripe iframe')}</Badge>
          <Badge variant={serviceInfo?.task_persistence === 'memory' ? 'success' : 'secondary'}>
            {serviceInfo?.task_persistence === 'memory' ? tr(language, '任务仅存内存', 'Memory-only tasks') : tr(language, '正在确认任务存储', 'Checking task storage')}
          </Badge>
          <Badge variant={serviceInfo?.aligned_batch_limit ? 'default' : 'secondary'}>
            {tr(language, '单波上限', 'Wave limit')} {serviceInfo?.aligned_batch_limit || '—'}
          </Badge>
          {serviceInfo?.isolated_runtime ? <Badge variant="success">{tr(language, '独立扩展已挂载', 'Isolated extension online')}</Badge> : null}
          {serviceInfoError ? <Badge variant="danger">{tr(language, '扩展未响应', 'Extension unavailable')}</Badge> : null}
        </div>
      </div>

      {pageError ? (
        <div className="flex items-start gap-2 rounded-lg border border-red-500/25 bg-red-500/10 px-3 py-2.5 text-sm text-red-500">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
          <span className="min-w-0 flex-1 break-words">{pageError}</span>
          <button type="button" onClick={() => setPageError('')}><XCircle className="h-4 w-4" /></button>
        </div>
      ) : null}

      <div className="grid gap-4 xl:grid-cols-[1.18fr_0.82fr]">
        <Card className="min-w-0">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
                <Users className="h-4 w-4 text-sky-500" />
                {tr(language, '账号库', 'Account library')}
              </h2>
              <p className="mt-1 text-xs text-[var(--text-muted)]">
                {tr(language, '分页读取 ChatGPT 账号；勾选只加入本页内存队列，不修改账号库。', 'Loads ChatGPT accounts page by page; selection only changes this in-memory queue.')}
              </p>
            </div>
            <Button variant="outline" size="sm" onClick={() => void loadLibrary()} disabled={libraryLoading}>
              {libraryLoading ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 h-3.5 w-3.5" />}
              {tr(language, '刷新', 'Refresh')}
            </Button>
          </div>

          <form
            className="mt-3 flex gap-2"
            onSubmit={(event) => {
              event.preventDefault()
              setLibraryPage(1)
              setAppliedSearch(librarySearch.trim())
            }}
          >
            <div className="relative min-w-0 flex-1">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--text-muted)]" />
              <input
                value={librarySearch}
                onChange={(event) => setLibrarySearch(event.target.value)}
                placeholder={tr(language, '按邮箱搜索', 'Search by email')}
                className="control-surface pl-9"
              />
            </div>
            <Button type="submit" variant="outline">{tr(language, '搜索', 'Search')}</Button>
          </form>

          <div className="mt-3 overflow-x-auto rounded-lg border border-[var(--border)]">
            <table className="w-full min-w-[620px] text-left text-xs">
              <thead className="bg-[var(--bg-input)] text-[var(--text-muted)]">
                <tr>
                  <th className="w-10 px-3 py-2" />
                  <th className="px-3 py-2">{tr(language, '账号', 'Account')}</th>
                  <th className="px-3 py-2">{tr(language, '套餐 / 状态', 'Plan / status')}</th>
                  <th className="px-3 py-2">AT</th>
                </tr>
              </thead>
              <tbody>
                {libraryLoading ? (
                  <tr><td colSpan={4} className="px-3 py-10 text-center text-[var(--text-muted)]"><Loader2 className="mx-auto h-5 w-5 animate-spin" /></td></tr>
                ) : libraryError ? (
                  <tr><td colSpan={4} className="px-3 py-8 text-center text-red-500">{libraryError}</td></tr>
                ) : libraryAccounts.length === 0 ? (
                  <tr><td colSpan={4} className="px-3 py-8 text-center text-[var(--text-muted)]">{tr(language, '没有账号', 'No accounts')}</td></tr>
                ) : libraryAccounts.map((account) => {
                  const key = 'library:' + String(account.id)
                  const token = accessTokenFromAccount(account)
                  const checked = queuedKeys.has(key)
                  return (
                    <tr key={key} className="border-t border-[var(--border)] hover:bg-[var(--bg-hover)]">
                      <td className="px-3 py-2.5">
                        <input
                          type="checkbox"
                          className="checkbox-accent"
                          checked={checked}
                          disabled={running || !token}
                          onChange={() => toggleLibraryAccount(account)}
                        />
                      </td>
                      <td className="px-3 py-2.5">
                        <div className="max-w-64 truncate font-medium text-[var(--text-primary)]">{account.email || '—'}</div>
                        <div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">#{account.id} · {account.user_id || 'no account id'}</div>
                      </td>
                      <td className="px-3 py-2.5">
                        <div>{account.plan_name || account.plan_state || '—'}</div>
                        <div className="mt-0.5 text-[10px] text-[var(--text-muted)]">{account.validity_status || account.lifecycle_status || '—'}</div>
                      </td>
                      <td className="px-3 py-2.5">
                        <Badge variant={token ? 'success' : 'warning'}>{token ? tr(language, '可用', 'Ready') : tr(language, '缺失', 'Missing')}</Badge>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>

          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-muted)]">
            <span>{tr(language, '共', 'Total')} {libraryTotal} · {tr(language, '已入队', 'Queued')} {queue.length}</span>
            <div className="flex items-center gap-2">
              <select
                value={libraryPageSize}
                disabled={running}
                onChange={(event) => {
                  setLibraryPageSize(Number(event.target.value))
                  setLibraryPage(1)
                }}
                className="control-surface control-surface-compact !w-auto"
              >
                {[10, 20, 50, 100].map((size) => <option key={size} value={size}>{size} / page</option>)}
              </select>
              <Button variant="outline" size="icon" disabled={libraryPage <= 1} onClick={() => setLibraryPage((page) => page - 1)}><ChevronLeft className="h-4 w-4" /></Button>
              <span>{libraryPage} / {totalPages}</span>
              <Button variant="outline" size="icon" disabled={libraryPage >= totalPages} onClick={() => setLibraryPage((page) => page + 1)}><ChevronRight className="h-4 w-4" /></Button>
            </div>
          </div>
        </Card>

        <Card className="min-w-0">
          <div>
            <h2 className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
              <FileKey2 className="h-4 w-4 text-violet-500" />
              {tr(language, '手动 AT 导入', 'Manual AT import')}
            </h2>
            <p className="mt-1 text-xs text-[var(--text-muted)]">
              {tr(language, '支持每行一条 AT、单个 Session JSON 或 JSON 数组；解析后立即清空输入框。', 'Accepts one AT per line, one session JSON, or a JSON array; the input is cleared after parsing.')}
            </p>
          </div>
          <textarea
            value={manualInput}
            disabled={running}
            autoComplete="off"
            spellCheck={false}
            onChange={(event) => setManualInput(event.target.value)}
            placeholder={tr(language, '每行一条 eyJ...，或粘贴 Session JSON', 'One eyJ... token per line, or paste session JSON')}
            className="control-surface control-surface-mono mt-3 min-h-36 resize-y"
          />
          <div className="mt-2 flex items-center justify-between gap-2">
            <span className="text-[11px] text-[var(--text-muted)]">
              {tr(language, 'AT 仅保存在当前页面内存，不写 localStorage。', 'ATs stay only in this page memory and are never written to localStorage.')}
            </span>
            <Button type="button" onClick={importManual} disabled={running || !manualInput.trim()}>
              <FileKey2 className="mr-1.5 h-4 w-4" />
              {tr(language, '解析并入队', 'Parse & queue')}
            </Button>
          </div>

          <div className="mt-4 border-t border-[var(--border)] pt-4">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-semibold text-[var(--text-primary)]">{tr(language, '运行队列', 'Run queue')} · {queue.length}</h3>
              <Button
                variant="destructive"
                size="sm"
                disabled={running || queueSelection.size === 0}
                onClick={removeQueueSelection}
              >
                <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                {tr(language, '移除所选', 'Remove selected')}
              </Button>
            </div>
            <div className="mt-2 max-h-56 overflow-auto rounded-lg border border-[var(--border)]">
              {queue.length === 0 ? (
                <div className="px-3 py-8 text-center text-xs text-[var(--text-muted)]">{tr(language, '从账号库勾选或手动导入 AT。', 'Select library accounts or import ATs.')}</div>
              ) : queue.map((account, index) => (
                <label key={account.key} className="flex items-center gap-3 border-b border-[var(--border)] px-3 py-2.5 last:border-0">
                  <input
                    type="checkbox"
                    className="checkbox-accent"
                    disabled={running}
                    checked={queueSelection.has(account.key)}
                    onChange={() => setQueueSelection((current) => {
                      const next = new Set(current)
                      if (next.has(account.key)) next.delete(account.key)
                      else next.add(account.key)
                      return next
                    })}
                  />
                  <span className="w-6 shrink-0 font-mono text-[10px] text-[var(--text-muted)]">#{index + 1}</span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-xs font-medium text-[var(--text-primary)]">{account.email}</span>
                    <span className="block truncate font-mono text-[10px] text-[var(--text-muted)]">{account.tokenPreview}</span>
                  </span>
                  <Badge variant="secondary">{account.source === 'library' ? tr(language, '账号库', 'Library') : tr(language, '手动', 'Manual')}</Badge>
                </label>
              ))}
            </div>
          </div>
        </Card>
      </div>

      <div className="grid gap-4 xl:grid-cols-[1fr_1fr]">
        <Card>
          <div className="flex items-start justify-between gap-3">
            <div>
              <h2 className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
                <Network className="h-4 w-4 text-amber-500" />
                {tr(language, '双代理池', 'Dual proxy pools')}
              </h2>
              <p className="mt-1 text-xs text-[var(--text-muted)]">
                {tr(
                  language,
                  `国家要求：代理池 1 使用 ${bindProxyCountry}，代理池 2 使用 ${promoProxyCountry}；系统不会自动识别出口国家。代理按行、逗号或分号分隔，并保存到项目数据库；CONNECT 外层路由读取设置页的完整通用代理 URL。`,
                  `Country requirement: Pool 1 uses ${bindProxyCountry}; Pool 2 uses ${promoProxyCountry}. Exit countries are not detected automatically. Separate proxies by line, comma, or semicolon; values are saved in the project database. The CONNECT outer route uses the complete general proxy URL from settings.`,
                )}
              </p>
            </div>
            <Badge variant="secondary">{proxyCount(bindProxyPool)} + {proxyCount(promoProxyPool)}</Badge>
          </div>
          <div className="mt-3 overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--bg-input)]">
            <CompactProxyPoolRow
              label={`${tr(language, '代理池 1', 'Pool 1')} · ${proxyCountryLabel(bindProxyCountry, language)} · ${tr(language, '绑卡 / 支付', 'Bind / payment')}`}
              description={tr(
                language,
                `${bindProxyCountry} 出口 · ${bindProxyCurrency} 绑卡区域；用于 US 指纹、SetupIntent 与支付确认。`,
                `${bindProxyCountry} exit · ${bindProxyCurrency} binding region; used for the US fingerprint, SetupIntent, and payment confirmation.`,
              )}
              routeLabel={`${proxyCountryLabel(bindProxyCountry, language)} · ${bindProxyCurrency} · SetupIntent / Payment`}
              value={bindProxyPool}
              savedAt={profileUpdatedAt}
              disabled={running || profileBusy}
              placeholder={`${bindProxyCountry} · http://user:pass@host:port`}
              language={language}
              testKind="direct_card_us"
              persistenceLabel={tr(language, '保存到项目数据库', 'Saved in the project database')}
              onSave={(value) => saveProxyPool('bind_proxy_pool', value)}
            />
            <CompactProxyPoolRow
              label={`${tr(language, '代理池 2', 'Pool 2')} · ${proxyCountryLabel(promoProxyCountry, language)} · ${tr(language, '提链', 'Link extraction')}`}
              description={tr(
                language,
                `${promoProxyCountry} 出口 · ${promoProxyCurrency} 提链区域；用于首次与二次 checkout 提取。`,
                `${promoProxyCountry} exit · ${promoProxyCurrency} link region; used for initial and refreshed checkout extraction.`,
              )}
              routeLabel={`${proxyCountryLabel(promoProxyCountry, language)} · ${promoProxyCurrency} · Checkout`}
              value={promoProxyPool}
              savedAt={profileUpdatedAt}
              disabled={running || profileBusy}
              placeholder={`${promoProxyCountry} · http://user:pass@host:port`}
              language={language}
              testKind="direct_card_ph"
              persistenceLabel={tr(language, '保存到项目数据库', 'Saved in the project database')}
              onSave={(value) => saveProxyPool('promo_proxy_pool', value)}
            />
          </div>
        </Card>

        <Card>
          <div className="flex items-start justify-between gap-3">
            <div>
              <h2 className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
                <Layers3 className="h-4 w-4 text-emerald-500" />
                {tr(language, '模式与波次', 'Mode and waves')}
              </h2>
              <p className="mt-1 text-xs text-[var(--text-muted)]">{tr(language, '每波 1–50 个账号同批起跑；上一波收尾后才启动下一波。', 'Each wave aligns 1–50 accounts; the next wave starts only after the current wave drains.')}</p>
            </div>
            <Badge variant="default">{concurrency}×</Badge>
          </div>
          <div className="mt-3 grid gap-2 sm:grid-cols-2">
            {MODE_OPTIONS.map((item) => (
              <button
                key={item.value}
                type="button"
                disabled={running || profileBusy}
                onClick={() => setMode(item.value)}
                className={cn(
                  'rounded-lg border px-3 py-2.5 text-left transition-colors',
                  mode === item.value
                    ? 'border-[var(--accent)] bg-[var(--accent-soft)]'
                    : 'border-[var(--border)] bg-[var(--bg-input)] hover:bg-[var(--bg-hover)]',
                )}
              >
                <span className="block text-xs font-semibold text-[var(--text-primary)]">{tr(language, item.zh, item.en)}</span>
                <span className="mt-1 block text-[10px] leading-4 text-[var(--text-muted)]">{tr(language, item.zhHelp, item.enHelp)}</span>
              </button>
            ))}
          </div>
          <div className="mt-3 grid gap-3 sm:grid-cols-2">
            <label>
              <span className="text-xs font-medium text-[var(--text-secondary)]">{tr(language, '每波并发账号', 'Accounts per wave')}</span>
              <input
                type="number"
                min={1}
                max={50}
                disabled={running || profileBusy}
                value={concurrency}
                onChange={(event) => setConcurrency(Math.max(1, Math.min(50, Number(event.target.value) || 1)))}
                className="control-surface mt-1.5"
              />
            </label>
            <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2">
              <div className="text-[10px] uppercase tracking-wide text-[var(--text-muted)]">{tr(language, '预计波次', 'Estimated waves')}</div>
              <div className="mt-1 text-lg font-semibold text-[var(--text-primary)]">{queue.length ? Math.ceil(queue.length / concurrency) : 0}</div>
              <div className="text-[10px] text-[var(--text-muted)]">{tr(language, selectedMode.zhHelp, selectedMode.enHelp)}</div>
            </div>
          </div>
        </Card>
      </div>

      {mode !== 'link_only' ? (
        <Card>
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h2 className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
                <CreditCard className="h-4 w-4 text-indigo-500" />
                Stripe Elements
              </h2>
              <p className="mt-1 text-xs text-[var(--text-muted)]">
                {tr(language, '先对队首账号执行预检取得 pk，再动态加载 Stripe.js。原始卡号、有效期和 CVC 不进入本项目 API。', 'Preflight the first account for its pk, then load Stripe.js dynamically. Raw PAN, expiry, and CVC never enter this application API.')}
              </p>
            </div>
            <Button variant="outline" onClick={() => void initializeCard()} disabled={running || stripeLoading}>
              {stripeLoading ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-1.5 h-4 w-4" />}
              {stripeKey ? tr(language, '重新加载卡片', 'Reload card') : tr(language, '预检并加载卡片', 'Preflight & load card')}
            </Button>
          </div>
          <div className="mt-3 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-3">
            <div ref={stripeHostRef} className="min-h-6" />
            {!stripeKey && !stripeLoading ? <div className="text-xs text-[var(--text-muted)]">{tr(language, '尚未加载 Stripe Elements。', 'Stripe Elements has not been loaded.')}</div> : null}
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
            <Badge variant={cardComplete ? 'success' : stripeKey ? 'warning' : 'secondary'}>
              {cardComplete ? <Check className="mr-1 h-3 w-3" /> : null}
              {cardComplete ? tr(language, '卡片输入完整', 'Card complete') : stripeKey ? tr(language, '等待填写卡片', 'Waiting for card') : tr(language, '未初始化', 'Not initialized')}
            </Badge>
            {stripeKey ? <span className="font-mono text-[10px] text-[var(--text-muted)]">{stripeKey.slice(0, 12)}••••{stripeKey.slice(-4)}</span> : null}
            {cardError ? <span className="text-red-500">{cardError}</span> : null}
          </div>
        </Card>
      ) : null}

      <Card>
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex min-w-0 flex-1 items-center gap-3">
            <div className={cn(
              'flex h-10 w-10 shrink-0 items-center justify-center rounded-lg',
              running ? 'bg-sky-500/12 text-sky-500' : rows.length && failedCount === 0 ? 'bg-emerald-500/12 text-emerald-500' : 'bg-[var(--chip-bg)] text-[var(--text-muted)]',
            )}>
              {running ? <Loader2 className="h-5 w-5 animate-spin" /> : rows.length && failedCount === 0 ? <CheckCircle2 className="h-5 w-5" /> : <Play className="h-5 w-5" />}
            </div>
            <div>
              <h2 className="text-sm font-semibold text-[var(--text-primary)]">
                {running
                  ? stopRequested
                    ? tr(language, '已请求停止，当前波次继续收尾', 'Stop requested; current wave is draining')
                    : tr(language, '直卡协议运行中', 'Direct-card run in progress')
                  : tr(language, '运行控制', 'Run control')}
              </h2>
              <p className="mt-0.5 text-xs text-[var(--text-muted)]">
                {tr(language, '停止不会取消已经提交的任务，只阻止后续波次。', 'Stop never cancels submitted tasks; it only prevents later waves.')}
              </p>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            {rows.length ? <Button variant="outline" onClick={exportResults}><Download className="mr-1.5 h-4 w-4" />CSV</Button> : null}
            {running ? (
              <Button variant="destructive" onClick={requestStop} disabled={stopRequested}>
                <CircleStop className="mr-1.5 h-4 w-4" />
                {stopRequested ? tr(language, '等待收尾', 'Draining') : tr(language, '停止后续波次', 'Stop future waves')}
              </Button>
            ) : (
              <Button onClick={() => void startRun()} disabled={queue.length === 0 || profileBusy}>
                <Play className="mr-1.5 h-4 w-4" />
                {tr(language, '开始运行', 'Start run')}
              </Button>
            )}
          </div>
        </div>

        <div className="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-5">
          {[
            [tr(language, '总进度', 'Progress'), aggregateProgress + '%'],
            [tr(language, '已完成', 'Completed'), completedCount + '/' + rows.length],
            [tr(language, '运行中', 'Running'), runningCount],
            [tr(language, '成功', 'Success'), successCount],
            [tr(language, '失败', 'Failed'), failedCount],
          ].map(([label, value]) => (
            <div key={String(label)} className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2 text-center">
              <div className="text-[10px] text-[var(--text-muted)]">{label}</div>
              <div className="mt-0.5 text-sm font-semibold text-[var(--text-primary)]">{value}</div>
            </div>
          ))}
        </div>
        <div className="mt-3 h-1.5 overflow-hidden rounded-full bg-[var(--bg-input)]">
          <div className={cn('h-full rounded-full transition-all duration-500', failedCount ? 'bg-amber-500' : 'bg-[var(--accent)]')} style={{ width: Math.max(running ? 2 : 0, aggregateProgress) + '%' }} />
        </div>
      </Card>

      {rows.length > 0 ? (
        <div className="space-y-3">
          {rows.map((row) => (
            <Card key={row.key} className="overflow-hidden">
              <div className="flex flex-wrap items-start gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="truncate text-sm font-semibold text-[var(--text-primary)]">{row.email}</span>
                    <StatusBadge status={row.status} language={language} />
                    <Badge variant="secondary">{tr(language, '波次', 'Wave')} {row.wave}</Badge>
                    <Badge variant="secondary">{row.source === 'library' ? tr(language, '账号库', 'Library') : tr(language, '手动', 'Manual')}</Badge>
                  </div>
                  <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 font-mono text-[10px] text-[var(--text-muted)]">
                    <span>{row.accountId || 'no-account-id'}</span>
                    {row.taskId ? <span>{row.taskId.slice(0, 12)}</span> : null}
                    <span>{formatTimestamp(row.startedAt)} → {formatTimestamp(row.finishedAt)}</span>
                  </div>
                </div>
                {row.link ? (
                  <div className="flex gap-2">
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={async () => {
                        await copyText(row.link || '')
                        setCopiedKey(row.key)
                        window.setTimeout(() => setCopiedKey(''), 1200)
                      }}
                    >
                      <Copy className="mr-1.5 h-3.5 w-3.5" />
                      {copiedKey === row.key ? tr(language, '已复制', 'Copied') : tr(language, '复制链接', 'Copy link')}
                    </Button>
                    <Button variant="outline" size="sm" onClick={() => window.open(row.link, '_blank', 'noopener,noreferrer')}>
                      <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
                      {tr(language, '打开', 'Open')}
                    </Button>
                  </div>
                ) : null}
              </div>

              <div className="mt-3 h-1.5 overflow-hidden rounded-full bg-[var(--bg-input)]">
                <div className={cn('h-full rounded-full transition-all', row.status === 'error' ? 'bg-red-500' : row.status === 'done' ? 'bg-emerald-500' : 'bg-[var(--accent)]')} style={{ width: Math.max(['preparing', 'queued', 'running'].includes(row.status) ? 2 : 0, row.progress) + '%' }} />
              </div>
              <div className={cn('mt-2 text-xs', row.error ? 'text-red-500' : 'text-[var(--text-muted)]')}>
                {row.error || row.stage || tr(language, '等待', 'Waiting')}
              </div>

              {row.steps.length > 0 ? (
                <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-4 xl:grid-cols-5">
                  {row.steps.map((step, index) => {
                    const labels = STEP_LABELS[step.key]
                    return (
                      <div
                        key={step.key + ':' + index}
                        className={cn(
                          'rounded-lg border px-2.5 py-2',
                          step.status === 'done' && 'border-emerald-500/25 bg-emerald-500/8',
                          step.status === 'running' && 'border-[var(--accent)] bg-[var(--accent-soft)]',
                          step.status === 'error' && 'border-red-500/25 bg-red-500/8',
                          step.status === 'pending' && 'border-[var(--border)] bg-[var(--bg-input)]',
                        )}
                      >
                        <div className="flex items-center gap-2">
                          {step.status === 'done' ? <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" /> : step.status === 'error' ? <AlertCircle className="h-3.5 w-3.5 text-red-500" /> : step.status === 'running' ? <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" /> : <span className="flex h-3.5 w-3.5 items-center justify-center rounded-full border border-[var(--border)] text-[8px] text-[var(--text-muted)]">{index + 1}</span>}
                          <span className="truncate text-[11px] font-medium text-[var(--text-secondary)]">{labels ? tr(language, labels[0], labels[1]) : step.label || step.key}</span>
                        </div>
                        <div title={step.detail} className="mt-1 truncate pl-5.5 text-[10px] text-[var(--text-muted)]">{step.detail || tr(language, '等待执行', 'Waiting')}</div>
                      </div>
                    )
                  })}
                </div>
              ) : null}
            </Card>
          ))}
        </div>
      ) : (
        <Card className="flex min-h-36 items-center justify-center text-center">
          <div>
            <Link2 className="mx-auto h-6 w-6 text-[var(--text-muted)]" />
            <p className="mt-2 text-sm font-medium text-[var(--text-secondary)]">{tr(language, '尚无运行结果', 'No run results yet')}</p>
            <p className="mt-1 text-xs text-[var(--text-muted)]">{tr(language, '配置账号、代理和模式后开始任务。', 'Configure accounts, proxies, and mode, then start the run.')}</p>
          </div>
        </Card>
      )}
    </div>
  )
}
