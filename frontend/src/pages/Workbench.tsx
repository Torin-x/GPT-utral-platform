/* eslint-disable @typescript-eslint/no-explicit-any */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import {
  Activity,
  AlertCircle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  CircleStop,
  Clipboard,
  Clock3,
  Copy,
  Cpu,
  CreditCard,
  Download,
  Ellipsis,
  ExternalLink,
  FileKey2,
  Filter,
  Fingerprint,
  Loader2,
  Mail,
  Minus,
  Network,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Route,
  ScanSearch,
  Search,
  Save,
  Settings2,
  ShieldCheck,
  TerminalSquare,
  Timer,
  Trash2,
  UserRound,
  UserRoundPlus,
  Users,
  X,
  XCircle,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { KakaoAccountResults } from '@/components/kakao/KakaoAccountResults'
import { UpiAccountResults } from '@/components/upi/UpiAccountResults'
import { useI18n } from '@/lib/i18n-context'
import {
  EMPTY_ACCOUNT_FILTER_OPTIONS,
  accountFilterLabel,
  normalizeAccountFilterOptions,
  type AccountFilterOptions,
} from '@/lib/account-filter-options'
import { KAKAO_PROGRESS_STAGES, buildKakaoProgress } from '@/lib/kakao-progress'
import { GCASH_PROGRESS_STAGES, buildGcashProgress } from '@/lib/gcash-progress'
import { MAX_CODEX_OAUTH_CONCURRENCY, MAX_WORKBENCH_CONCURRENCY } from '@/lib/task-limits'
import { UPI_PROGRESS_STAGES, buildUpiProgress } from '@/lib/upi-progress'
import { API_BASE, apiDownload, apiFetch, cn, getAuthToken, triggerBrowserDownload } from '@/lib/utils'
import {
  FALLBACK_WORKBENCHES,
  normalizeList,
  normalizeParsedCredentials,
  normalizeProfile,
  normalizeRun,
  parseCredentialsLocally,
  type ParsedCredential,
  type WorkbenchEntryMode,
  type WorkbenchKey,
} from '@/lib/workbenches'

type WorkbenchProps = {
  moduleKey: WorkbenchKey
}

type SaveState = 'loading' | 'saved' | 'dirty' | 'saving' | 'failed'
type LogConnection = 'idle' | 'connecting' | 'connected' | 'polling' | 'closed'
type LogAccountScope = 'all' | 'selected'
type PaypalExtractionMode = 'auto' | 'oaics' | 'cs'

type MailboxPoolItem = {
  id: number
  email: string
  source: 'outlook' | 'generic_api' | 'icloud'
  status: string
  imported_at?: string
}

type StructuredLog = {
  id: number | string
  time: string
  level: string
  stage: string
  item: string
  subtaskId: string
  runItemId: string
  accountId: string
  message: string
  elapsed: string
}

const TERMINAL_RUN_STATUSES = new Set([
  'succeeded',
  'failed',
  'cancelled',
  'interrupted',
  'partially_succeeded',
])

const GOPAY_PROGRESS_STAGES = [
  'gopay_proxy',
  'gopay_checkout',
  'gopay_methods',
  'gopay_promotion',
  'gopay_confirm',
  'gopay_complete',
] as const

const MODE_META: Array<{
  key: WorkbenchEntryMode
  icon: typeof UserRoundPlus
  zh: string
  en: string
  descriptionZh: string
  descriptionEn: string
}> = [
  {
    key: 'auto_register',
    icon: UserRoundPlus,
    zh: '自动注册',
    en: 'Auto register',
    descriptionZh: '注册成功后自动进入当前工作台流程',
    descriptionEn: 'Register accounts and continue the current workflow',
  },
  {
    key: 'existing_accounts',
    icon: Users,
    zh: '已有账号',
    en: 'Existing accounts',
    descriptionZh: '从账号库选择一个或多个账号继续处理',
    descriptionEn: 'Select one or more stored accounts',
  },
  {
    key: 'manual_token',
    icon: FileKey2,
    zh: '手动多 AT',
    en: 'Manual tokens',
    descriptionZh: '粘贴多条 AT 或 Session JSON，解析后批量执行',
    descriptionEn: 'Paste multiple tokens or session JSON objects',
  },
]

const MODULE_META: Record<WorkbenchKey, {
  titleZh: string
  titleEn: string
  descriptionZh: string
  descriptionEn: string
  actionZh: string
  actionEn: string
}> = {
  register: {
    titleZh: '注册工作台',
    titleEn: 'Registration workbench',
    descriptionZh: '可选择省流无头或 Roxy 指纹流程，按邮箱池顺序领取并注册',
    descriptionEn: 'Choose the low-traffic headless or Roxy fingerprint flow and claim mailboxes in order',
    actionZh: '开始注册',
    actionEn: 'Start registration',
  },
  pix: {
    titleZh: 'PIX 提链工作台',
    titleEn: 'PIX link workbench',
    descriptionZh: '通过自动注册、已有账号或手动凭证批量提取 PIX 链接',
    descriptionEn: 'Extract PIX links from new, stored, or manual credentials',
    actionZh: '开始提取 PIX',
    actionEn: 'Extract PIX links',
  },
  upi: {
    titleZh: 'UPI 提链工作台',
    titleEn: 'UPI link workbench',
    descriptionZh: '印度入口/出口共用代理，中间 Promotion 使用独立代理',
    descriptionEn: 'Shared India ingress/egress pool with a separate promotion pool',
    actionZh: '开始提取 UPI',
    actionEn: 'Extract UPI links',
  },
  kakao: {
    titleZh: '韩国提链工作台',
    titleEn: 'Kakao/Nicepay link workbench',
    descriptionZh: 'KR/VN 本地提链后通过可切换的支付 API 完成付款，确认 Plus 并补跑 Codex',
    descriptionEn: 'Extract through KR/VN, pay with the selected API, confirm Plus, and follow up with Codex',
    actionZh: '开始韩国支付流程',
    actionEn: 'Start Kakao payment flow',
  },
  gopay: {
    titleZh: 'GoPay 提链工作台',
    titleEn: 'GoPay link workbench',
    descriptionZh: '参照韩国提链工作台操作，ID 用于 Checkout/Provider，TH 用于 Promotion，输出 GoPay 0 IDR 链接',
    descriptionEn: 'Kakao-style GoPay extraction with Indonesia checkout/provider and Thailand promotion proxies',
    actionZh: '开始 GoPay 提链',
    actionEn: 'Extract GoPay links',
  },
  ideal: {
    titleZh: 'iDEAL 提链工作台',
    titleEn: 'iDEAL link workbench',
    descriptionZh: '荷兰 NL Checkout/Provider、越南 VN Promotion；无优惠在 VN 阶段最多尝试 2 次后停止账号',
    descriptionEn: 'NL checkout/provider with VN promotion; accounts stop after two no-discount promotion attempts',
    actionZh: '开始 iDEAL 提链',
    actionEn: 'Extract iDEAL links',
  },
  gcash: {
    titleZh: '菲律宾 GCash 提链工作台',
    titleEn: 'GCash link workbench',
    descriptionZh: 'PH/PHP Checkout、菲律宾资料填写、GCash 提交与扫码链接提取',
    descriptionEn: 'PH/PHP checkout, Philippines billing, GCash submission, and QR link extraction',
    actionZh: '开始 GCash 提链',
    actionEn: 'Extract GCash links',
  },
  paypal: {
    titleZh: 'PayPal 提链工作台',
    titleEn: 'PayPal link workbench',
    descriptionZh: '按账号检测结果自动选择 OAI 或 CS 提链，也可强制指定其中一种模式',
    descriptionEn: 'Select OAI or CS extraction from the account audit, or force either flow',
    actionZh: '开始 PayPal 提链',
    actionEn: 'Extract PayPal links',
  },
}

const DEFAULT_POST_REGISTRATION_CONFIG = {
  post_registration_trial_check: false,
  post_registration_oai_chain_audit: false,
}

const DEFAULT_CONFIG: Record<WorkbenchKey, Record<string, any>> = {
  register: {
    count: 1,
    concurrency: 1,
    registration_driver: 'headless',
    low_traffic: true,
    static_cache: true,
    headless: true,
    registration_proxy_pool: '',
    registration_proxy_quality_check: true,
    registration_proxy_probe_nodes: 3,
    registration_proxy_probe_retries: 2,
    roxy_verify_proxy_exit: false,
    trial_proxy_pool: '',
    roxy_api_base: 'http://127.0.0.1:50000',
    roxy_one_profile_per_account: true,
    roxy_delete_profile_after_run: true,
    roxy_keep_browser_open: false,
    roxy_default_os: 'random',
    roxy_selenium_timeout: 90,
    roxy_create_wait_timeout: 900,
    roxy_create_retry_delay: 5,
    cloak_random_fingerprint: true,
    cloak_humanize: true,
    cloak_geoip: true,
    cloak_use_proxy: true,
    cloak_headless: false,
    cloak_keep_browser_open: false,
    cloak_license_key: '',
    cloak_fingerprint_seed: '',
    cloak_locale: '',
    cloak_timezone: '',
    cloak_selenium_timeout: 90,
    max_retries: 2,
  },
  pix: {
    count: 1,
    concurrency: 1,
    low_traffic: true,
    static_cache: true,
    headless: true,
    registration_proxy_pool: '',
    pix_proxy_pool: '',
    pix_max_attempts: 5,
  },
  upi: {
    count: 1,
    concurrency: 1,
    low_traffic: true,
    static_cache: true,
    headless: true,
    registration_proxy_pool: '',
    upi_inout_proxy_pool: '',
    upi_promotion_proxy_pool: '',
    upi_billing_mode: 'trial',
    smart_account_refill: true,
    account_batch_target: 10,
    account_scan_limit: 200,
    account_inventory_target: 1,
    account_dispatch_order: ['newest_within_limit', 'dynamic_register'],
    api_payment: {
      enabled: false,
      credential: '',
      base_url: 'https://foarge.com/api/publisher/v1',
      markup_cny: 0,
      queue_timeout: 1800,
      payment_timeout: 1800,
      poll_interval: 10,
      plus_verify_timeout: 90,
      plus_verify_interval: 5,
    },
    codex_followup: {
      enabled: false,
      browser_mode: 'legacy_cloak',
      cloak_headed: false,
      bit_profile_id: '',
      concurrency: 1,
    },
  },
  kakao: {
    count: 1,
    concurrency: 1,
    low_traffic: true,
    static_cache: true,
    headless: true,
    registration_proxy_pool: '',
    kakao_kr_proxy_pool: '',
    kakao_vn_proxy_pool: '',
    kakao_max_attempts: 5,
    kakao_preflight_workers: 3,
    kakao_approve_workers: 6,
    kakao_timeout: 30,
    kakao_poll_timeout: 45,
    smart_account_refill: true,
    account_batch_target: 10,
    account_scan_limit: 200,
    account_inventory_target: 1,
    account_dispatch_order: ['newest_within_limit', 'dynamic_register'],
    api_payment: {
      enabled: false,
      provider: 'customer_api',
      cdk_pool: '',
      used_cdk_pool: '',
      payment_link_cdk_pool: '',
      base_url: 'https://customer.i7wap.xyz',
      payment_link_base_url: 'https://kakao.546789.shop',
      submit_timeout: 75,
      status_timeout: 30,
      poll_interval: 15,
      payment_link_submit_timeout: 30,
      payment_link_status_timeout: 30,
      payment_link_poll_interval: 5,
      plus_verify_timeout: 90,
      plus_verify_interval: 5,
    },
    codex_followup: {
      enabled: false,
      browser_mode: 'legacy_cloak',
      cloak_headed: false,
      bit_profile_id: '',
      concurrency: 1,
    },
  },
  gopay: {
    count: 1,
    concurrency: 1,
    low_traffic: true,
    static_cache: true,
    headless: true,
    gopay_id_proxy_pool: '',
    gopay_th_proxy_pool: '',
    gopay_max_retries: 20,
    gopay_timeout: 120,
  },
  ideal: {
    count: 1,
    concurrency: 1,
    ideal_nl_proxy_pool: '',
    ideal_vn_proxy_pool: '',
    ideal_max_attempts: 3,
    ideal_timeout: 240,
    ideal_approve_workers: 6,
    ideal_approve_attempts: 8,
    ideal_poll_seconds: 40,
    ideal_outer_proxy: 'auto',
    ideal_no_discount_attempts: 2,
    api_payment: {
      enabled: false,
      configured: false,
      provider: 'pending_documentation',
      base_url: '',
      credential: '',
    },
  },
  gcash: {
    count: 1,
    concurrency: 1,
    low_traffic: true,
    static_cache: true,
    headless: true,
    registration_proxy_pool: '',
    gcash_checkout_proxy_pool: '',
    gcash_promotion_proxy_pool: '',
    gcash_max_attempts: 3,
    gcash_browser_headless: true,
    gcash_at_poll_interval: 10,
    gcash_payment_timeout: 3600,
    gcash_qr_page_timeout: 120,
    gcash_session_refresh_timeout: 180,
    gcash_plus_verify_timeout: 180,
    codex_followup: {
      enabled: false,
      browser_mode: 'legacy_cloak',
      cloak_headed: false,
      bit_profile_id: '',
      concurrency: 1,
    },
    smart_account_refill: true,
    account_batch_target: 10,
    account_scan_limit: 200,
    account_inventory_target: 1,
    account_dispatch_order: ['newest_within_limit', 'dynamic_register'],
  },
  paypal: {
    count: 1,
    concurrency: 1,
    paypal_extraction_mode: 'auto',
    paypal_main_proxy_pool: '',
    paypal_promotion_proxy_pool: '',
    paypal_max_attempts: 100,
    paypal_billing_country: 'JP',
    paypal_payment_locale: 'en',
    paypal_billing_email: '',
    paypal_chatgpt_cookie: '',
    paypal_main_country: 'JP',
    paypal_result_mode: 'ba',
    codex_followup: {
      enabled: false,
      browser_mode: 'legacy_cloak',
      cloak_headed: false,
      bit_profile_id: '',
      concurrency: 1,
    },
  },
}

const PAYPAL_BILLING_COUNTRIES = [
  ['JP', '日本', 'Japan'], ['BR', '巴西', 'Brazil'], ['US', '美国', 'United States'], ['GB', '英国', 'United Kingdom'],
  ['IN', '印度', 'India'], ['ID', '印尼', 'Indonesia'], ['TH', '泰国', 'Thailand'], ['KR', '韩国', 'South Korea'],
  ['CH', '瑞士', 'Switzerland'], ['SG', '新加坡', 'Singapore'], ['PL', '波兰', 'Poland'], ['MY', '马来西亚', 'Malaysia'],
  ['NL', '荷兰', 'Netherlands'], ['AE', '阿联酋', 'United Arab Emirates'], ['AT', '奥地利', 'Austria'], ['DE', '德国', 'Germany'],
  ['UA', '乌克兰', 'Ukraine'], ['VN', '越南', 'Vietnam'], ['PH', '菲律宾', 'Philippines'], ['BA', '波黑', 'Bosnia and Herzegovina'],
  ['BH', '巴林', 'Bahrain'],
] as const

const PAYPAL_PAYMENT_LOCALES = [
  ['en', 'English'], ['zh-CN', '简体中文'], ['zh-TW', '繁體中文'], ['ja', '日本語'], ['ko', '한국어'],
  ['nl', 'Nederlands'], ['de', 'Deutsch'], ['fr', 'Français'], ['es', 'Español'], ['id', 'Bahasa Indonesia'],
  ['pt-BR', 'Português (BR)'],
] as const

const PAYPAL_COUNTRY_CURRENCIES: Record<string, string> = {
  JP: 'JPY', BR: 'BRL', US: 'USD', GB: 'GBP', IN: 'INR', ID: 'IDR', TH: 'THB', KR: 'KRW', CH: 'CHF',
  SG: 'SGD', PL: 'PLN', MY: 'MYR', NL: 'EUR', AE: 'AED', AT: 'EUR', DE: 'EUR', UA: 'USD', VN: 'VND',
  PH: 'PHP', BA: 'USD', BH: 'USD',
}

function text(language: string, zh: string, en: string) {
  return language === 'zh-CN' ? zh : en
}

function paypalExtractionMode(value: unknown): PaypalExtractionMode {
  const normalized = String(value || 'auto').trim().toLowerCase()
  if (normalized === 'global_rotation') return 'cs'
  return normalized === 'oaics' || normalized === 'cs' ? normalized : 'auto'
}

function isProfileRevisionConflict(error: unknown) {
  return error instanceof Error && error.message.includes('profile_revision_conflict')
}

function activityWorkbenchName(moduleKey: WorkbenchKey | undefined, language: string) {
  const names: Partial<Record<WorkbenchKey, [string, string]>> = {
    pix: ['PIX 提链', 'PIX runs'],
    upi: ['UPI 提链', 'UPI runs'],
    kakao: ['韩国提链', 'Kakao runs'],
    gopay: ['GoPay 提链', 'GoPay runs'],
    ideal: ['iDEAL 提链', 'iDEAL runs'],
    gcash: ['GCash 提链', 'GCash runs'],
    paypal: ['PayPal 提链', 'PayPal runs'],
  }
  const label = moduleKey ? names[moduleKey] : undefined
  return label ? text(language, label[0], label[1]) : text(language, '活动', 'activity')
}

function shortId(value: unknown) {
  const id = String(value || '')
  if (!id) return '-'
  return id.length > 14 ? `${id.slice(0, 5)}…${id.slice(-7)}` : id
}

function parseApiDate(value: unknown) {
  if (!value) return null
  const raw = String(value).trim()
  if (!raw) return null
  const normalized = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(raw)
    ? `${raw.replace(' ', 'T')}Z`
    : raw
  const date = new Date(normalized)
  return Number.isNaN(date.getTime()) ? null : date
}

function formatTime(value: unknown) {
  const date = parseApiDate(value)
  if (!date) return value ? String(value) : '-'
  return date.toLocaleString(undefined, {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

function effectiveFinishedAt(status: unknown, finishedAt: unknown, updatedAt: unknown) {
  if (finishedAt) return finishedAt
  const normalized = String(status || '').trim().toLowerCase()
  return TERMINAL_RUN_STATUSES.has(normalized) ? updatedAt : undefined
}

function runItemResult(item: any) {
  if (item?.result && typeof item.result === 'object') return item.result
  if (item?.result_summary_json && typeof item.result_summary_json === 'object') return item.result_summary_json
  return {}
}

function runItemUpiState(item: any) {
  const result = runItemResult(item)
  return result.upi_state && typeof result.upi_state === 'object' ? result.upi_state : {}
}

function isPlusConfirmedRunItem(item: any) {
  const result = runItemResult(item)
  const state = runItemUpiState(item)
  const terminal = String(state.terminal || '').toLowerCase()
  const postflightPlan = String(result.postflight_plan || state.postflight_plan || state.postcheck?.plan || '').toLowerCase()
  return terminal === 'plus_confirmed' || postflightPlan === 'plus'
}

function isBannedRunItem(item: any) {
  const result = runItemResult(item)
  const state = runItemUpiState(item)
  const bridgeError = result.bridge_error && typeof result.bridge_error === 'object'
    ? result.bridge_error
    : state.bridge_evidence?.bridge_error && typeof state.bridge_evidence.bridge_error === 'object'
      ? state.bridge_evidence.bridge_error
      : {}
  const code = String(item?.error_code || bridgeError.error_code || state.error?.code || '').toLowerCase()
  const statusCode = Number(result.account_banned?.status_code || bridgeError.status_code || 0)
  const message = String(item?.error_message || bridgeError.message || '').toLowerCase()
  return Boolean(result.account_banned?.banned) || statusCode === 401 || code === 'account_banned_401' || code === 'unauthorized' || message.includes('http 401')
}

function formatDuration(startedAt: unknown, finishedAt?: unknown, now = Date.now()) {
  const startDate = parseApiDate(startedAt)
  const endDate = finishedAt ? parseApiDate(finishedAt) : null
  if (!startDate || (finishedAt && !endDate)) return '-'
  const start = startDate.getTime()
  const end = endDate?.getTime() ?? now
  const seconds = Math.max(0, Math.round((end - start) / 1000))
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  return `${minutes}m ${rest}s`
}

function LiveDuration({ startedAt, finishedAt, active, className = '' }: { startedAt: unknown; finishedAt?: unknown; active?: boolean; className?: string }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active || finishedAt) return undefined
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [active, finishedAt])
  return <span className={className}>{formatDuration(startedAt, finishedAt, now)}</span>
}

function LiveCountdown({ expiry, fallbackSeconds, className = '' }: { expiry?: unknown; fallbackSeconds?: number; className?: string }) {
  const [now, setNow] = useState(() => Date.now())
  const [fallbackRemaining, setFallbackRemaining] = useState(() => Math.max(0, Number(fallbackSeconds) || 0))
  const expiryMs = (() => {
    const numeric = Number(expiry)
    if (Number.isFinite(numeric) && numeric > 0) return numeric > 10_000_000_000 ? numeric : numeric * 1000
    return parseApiDate(expiry)?.getTime() || 0
  })()
  useEffect(() => {
    if (!expiryMs && !Number.isFinite(Number(fallbackSeconds))) return undefined
    const timer = window.setInterval(() => {
      if (expiryMs) setNow(Date.now())
      else setFallbackRemaining((current) => Math.max(0, current - 1))
    }, 1000)
    return () => window.clearInterval(timer)
  }, [expiryMs, fallbackSeconds])
  const seconds = expiryMs ? Math.max(0, Math.floor((expiryMs - now) / 1000)) : fallbackRemaining
  return <span className={className}>{formatCountdown(seconds)}</span>
}

function formatCountdown(seconds: number) {
  const safe = Math.max(0, Math.floor(seconds))
  const minutes = Math.floor(safe / 60)
  return `${String(minutes).padStart(2, '0')}:${String(safe % 60).padStart(2, '0')}`
}

function paymentStatusLabel(status: unknown, language: string) {
  const normalized = String(status || '').trim().toLowerCase()
  const labels: Record<string, [string, string]> = {
    queued: ['排队中', 'Queued'],
    awaiting_checkout: ['等待提链', 'Awaiting checkout'],
    pending: ['待领取', 'Waiting pickup'],
    assigned: ['支付中', 'Paying'],
    processing: ['支付中', 'Processing'],
    refresh_required: ['等待刷新链接', 'Refresh required'],
    refreshing: ['正在刷新链接', 'Refreshing link'],
    completed: ['支付完成', 'Paid'],
    succeeded: ['支付完成', 'Paid'],
    paid: ['支付完成', 'Paid'],
    expired: ['链接已过期', 'Link expired'],
    failed: ['支付失败', 'Payment failed'],
    cancelled: ['已取消', 'Cancelled'],
  }
  const pair = labels[normalized]
  return pair ? text(language, pair[0], pair[1]) : normalized || '-'
}

function upiItemProgressMeta(
  item: any,
  language: string,
  paymentEnabled: boolean,
  codexEnabled: boolean,
  codex: any,
  now: number,
) {
  const model = buildUpiProgress(item, { now, paymentEnabled, codexEnabled, codex })
  const result = runItemResult(item)
  const state = result.upi_state && typeof result.upi_state === 'object' ? result.upi_state : {}
  const status = String(item?.status || '')
  const stage = model.currentStage
  const rawExpiry = result.link_expires_at
    || state.link_window?.deadline_at
    || state.link_expires_at
    || item?.link_expires_at
  const expiryMs = rawExpiry
    ? (() => {
        const numeric = Number(rawExpiry)
        if (Number.isFinite(numeric) && numeric > 0) return numeric > 10_000_000_000 ? numeric : numeric * 1000
        return parseApiDate(rawExpiry)?.getTime() || 0
      })()
    : 0
  const explicitRemaining = Number(result.link_remaining_seconds ?? item?.link_remaining_seconds)
  const remainingSeconds = expiryMs
    ? Math.max(0, Math.floor((expiryMs - now) / 1000))
    : Number.isFinite(explicitRemaining)
      ? Math.max(0, explicitRemaining)
      : 0
  const paymentTaskId = String(result.payment_task_id || item?.payment_task_id || '-')
  const remoteStatus = String(result.remote_status || item?.remote_status || '-')
  const stageResults: Record<string, any> = {
    upi_free_preflight: result.preflight_plan || item?.preflight_plan,
    upi_generate_link: result.url || result.link || result.long_link
      ? text(language, '链接已生成', 'Link generated')
      : result.generate_link,
    upi_api_payment: !model.paymentReached
      ? {
          state: model.stageStates.upi_api_payment,
          message: model.stageStates.upi_api_payment === 'skipped'
            ? text(language, '提链未成功，未进入 API 支付', 'Link extraction did not succeed; API payment was not entered')
            : text(language, '等待 UPI 链接生成', 'Waiting for the UPI link'),
        }
      : remoteStatus !== '-'
        ? `${paymentStatusLabel(remoteStatus, language)}${paymentTaskId !== '-' ? ` · ${shortId(paymentTaskId)}` : ''}`
        : result.payment_status,
    upi_plus_recheck: !model.plusRecheckReached
      ? {
          state: model.stageStates.upi_plus_recheck,
          message: model.stageStates.upi_plus_recheck === 'skipped'
            ? text(language, '前序流程未完成，未执行 Plus 复检', 'The previous step did not complete; Plus recheck was not run')
            : text(language, '等待支付结果', 'Waiting for the payment result'),
        }
      : result.postflight_plan || item?.postflight_plan,
    upi_codex_followup: codex?.error
      || codex?.message
      || text(language, getCodexFollowupStatus(model.codexStatus).zh, getCodexFollowupStatus(model.codexStatus).en),
    upi_complete: model.linkOnlyComplete
      ? text(language, '链接已就绪', 'Link ready')
      : model.currentStage === 'upi_codex_followup'
        ? text(language, '等待 Codex 补跑结束', 'Waiting for Codex follow-up')
      : status === 'succeeded'
        ? text(language, '账号流程完成', 'Account completed')
        : result.final_status,
  }
  UPI_PROGRESS_STAGES.forEach((stageId) => {
    const existing = stageResults[stageId]
    const stateValue = model.stageStates[stageId] === 'success' ? 'completed' : model.stageStates[stageId]
    stageResults[stageId] = {
      state: stateValue,
      message: typeof existing === 'string'
        ? existing
        : existing?.message || existing?.result || existing?.status || '',
    }
  })
  return {
    result,
    stage,
    progress: model.progress,
    codexStatus: model.codexStatus,
    stageResults,
    rawExpiry,
    explicitRemaining,
    remainingSeconds,
    paymentTaskId,
    remoteStatus,
    paymentReached: model.paymentReached,
  }
}

function kakaoItemProgressMeta(
  item: any,
  language: string,
  paymentEnabled: boolean,
  codexEnabled: boolean,
  codex: any,
) {
  const model = buildKakaoProgress(item, { paymentEnabled, codexEnabled, codex })
  const result = runItemResult(item)
  const payment = result.payment && typeof result.payment === 'object' ? result.payment : {}
  const cancellation = payment.cancellation && typeof payment.cancellation === 'object' ? payment.cancellation : {}
  const stageResults: Record<string, any> = {
    kakao_account_setup: result.account_id || item?.account_id,
    kakao_preflight: result.preflight_plan || item?.plan_state,
    kakao_generate_link: model.url ? text(language, '链接已生成', 'Link generated') : '',
    kakao_api_payment: payment.status || payment.message,
    kakao_plus_recheck: payment.plus_confirmed
      ? text(language, 'Plus 已确认', 'Plus confirmed')
      : payment.at_verification?.plan || payment.remote_plan,
    kakao_subscription_cancel: payment.cancellation_confirmed || cancellation.will_renew === false
      ? text(language, '自动续订已取消', 'Auto-renewal cancelled')
      : cancellation.status,
    kakao_codex_followup: codex?.error
      || codex?.message
      || text(language, getCodexFollowupStatus(model.codexStatus).zh, getCodexFollowupStatus(model.codexStatus).en),
    kakao_complete: model.currentStage === 'kakao_codex_followup'
      ? text(language, '等待 Codex 补跑结束', 'Waiting for Codex follow-up')
      : model.linkOnlyComplete
        ? text(language, '链接已就绪', 'Link ready')
        : model.status === 'completed'
          ? text(language, '账号全流程完成', 'Account workflow completed')
          : '',
  }
  KAKAO_PROGRESS_STAGES.forEach((stageId) => {
    const existing = stageResults[stageId]
    stageResults[stageId] = {
      state: model.stageStates[stageId] === 'success' ? 'completed' : model.stageStates[stageId],
      message: typeof existing === 'string'
        ? existing
        : existing?.message || existing?.result || existing?.status || '',
    }
  })
  return {
    model,
    stage: model.currentStage,
    progress: model.progress,
    codexStatus: model.codexStatus,
    stageResults,
    paymentStatus: String(payment.status || '-'),
    paymentTaskId: String(payment.order_id || payment.cancel_job_id || payment.job_id || '-'),
  }
}

function gopayItemProgressMeta(item: any, language: string) {
  const result = runItemResult(item)
  const progress = result.gopay_progress && typeof result.gopay_progress === 'object'
    ? result.gopay_progress
    : {}
  const status = String(item?.status || 'pending')
  const stage = normalizeWorkbenchStage(
    progress.stage || item?.stage || (status === 'succeeded' ? 'gopay_complete' : 'gopay_proxy'),
    'gopay',
  )
  const stageIndex = Math.max(0, GOPAY_PROGRESS_STAGES.indexOf(stage as typeof GOPAY_PROGRESS_STAGES[number]))
  const terminalSuccess = ['succeeded', 'partially_succeeded'].includes(status)
  const eventState = String(progress.state || '').toLowerCase()
  const detail = progress.detail && typeof progress.detail === 'object' ? progress.detail : {}
  const link = String(result.link || result.provider_url || '').trim()
  const amount = result.amount === undefined || result.amount === null ? '-' : `${result.amount} ${result.currency || 'IDR'}`
  const retries = Number.isFinite(Number(result.retries)) ? String(result.retries) : '-'
  const stageResults: Record<string, any> = {}
  GOPAY_PROGRESS_STAGES.forEach((stageId, index) => {
    const explicit = stageId === stage ? (
      eventState === 'error' || status === 'failed' ? 'error' : eventState === 'done' || terminalSuccess ? 'completed' : 'active'
    ) : ''
    const state = explicit || (terminalSuccess || index < stageIndex ? 'completed' : index === stageIndex ? 'active' : 'pending')
    stageResults[stageId] = {
      state,
      message: stageId === stage
        ? String(progress.message || '')
        : stageId === 'gopay_complete' && link
          ? text(language, 'GoPay 0 IDR 链接已生成', 'GoPay 0 IDR link generated')
          : '',
    }
  })
  if (status === 'failed' && !progress.message) {
    stageResults[stage] = { state: 'error', message: String(item?.error_message || item?.error || text(language, 'GoPay 提链失败', 'GoPay extraction failed')) }
  }
  return {
    result,
    progress,
    detail,
    stage,
    stageResults,
    percent: terminalSuccess ? 100 : Math.max(status === 'running' ? 3 : 0, Math.min(99, Math.round((stageIndex / Math.max(1, GOPAY_PROGRESS_STAGES.length - 1)) * 100))),
    link,
    amount,
    retries,
    protocol: String(result.protocol || '-'),
    methods: Array.isArray(result.methods) ? result.methods.join(', ') : String(result.methods || '-'),
  }
}

function statusVariant(status: string): 'default' | 'success' | 'warning' | 'danger' | 'secondary' {
  if (status === 'succeeded') return 'success'
  if (status === 'failed' || status === 'banned') return 'danger'
  if (status === 'partially_succeeded' || status === 'cancel_requested') return 'warning'
  if (['running', 'claimed', 'pending'].includes(status)) return 'default'
  return 'secondary'
}

function statusLabel(status: string, language: string) {
  const labels: Record<string, [string, string]> = {
    pending: ['等待运行', 'Pending'],
    claimed: ['正在启动', 'Starting'],
    running: ['运行中', 'Running'],
    succeeded: ['已完成', 'Succeeded'],
    partially_succeeded: ['部分完成', 'Partially succeeded'],
    failed: ['失败', 'Failed'],
    cancel_requested: ['正在停止', 'Stopping'],
    cancelled: ['已停止', 'Cancelled'],
    interrupted: ['已中断', 'Interrupted'],
    queued: ['排队中', 'Queued'],
    banned: ['账号已封禁', 'Banned'],
  }
  const pair = labels[status] || [status || '待运行', status || 'Ready']
  return text(language, pair[0], pair[1])
}

function codexProgressLabel(status: string, language: string) {
  const labels: Record<string, [string, string]> = {
    not_run: ['等待 Codex 补跑', 'Waiting for Codex follow-up'],
    queued: ['Codex 补跑排队中', 'Codex follow-up queued'],
    running: ['Codex 补跑中', 'Codex follow-up running'],
    failed: ['Codex 补跑失败', 'Codex follow-up failed'],
    deactivated: ['Codex 补跑失败', 'Codex follow-up failed'],
    cancelled: ['Codex 补跑已停止', 'Codex follow-up cancelled'],
    interrupted: ['Codex 补跑已中断', 'Codex follow-up interrupted'],
  }
  const pair = labels[status] || labels.not_run
  return text(language, pair[0], pair[1])
}

function codexProgressVariant(status: string): 'default' | 'warning' | 'danger' | 'secondary' {
  if (['failed', 'deactivated'].includes(status)) return 'danger'
  if (['cancelled', 'interrupted'].includes(status)) return 'warning'
  if (['queued', 'running'].includes(status)) return 'default'
  return 'secondary'
}

function getStages(moduleKey: WorkbenchKey, mode: WorkbenchEntryMode) {
  if (moduleKey === 'upi') {
    return [...UPI_PROGRESS_STAGES]
  }
  if (moduleKey === 'kakao') {
    return KAKAO_PROGRESS_STAGES.filter((stage) => stage !== 'kakao_subscription_cancel')
  }
  if (moduleKey === 'gopay') {
    return [...GOPAY_PROGRESS_STAGES]
  }
  if (moduleKey === 'gcash') {
    return [...GCASH_PROGRESS_STAGES]
  }
  if (mode === 'manual_token') {
    return moduleKey === 'register'
      ? ['parse_credentials', 'validate_credentials', 'save_account']
      : ['parse_credentials', 'preflight', 'extracting', 'saving']
  }
  if (mode === 'existing_accounts') {
    return moduleKey === 'register'
      ? ['select_accounts', 'validate_credentials', 'save_account']
      : ['select_accounts', 'preflight', 'extracting', 'saving']
  }
  return moduleKey === 'register'
    ? ['preparing', 'registering', 'credential_ready', 'save_account']
    : ['preparing', 'registering', 'credential_ready', 'extracting', 'saving']
}

const STAGE_LABELS: Record<string, [string, string]> = {
  preparing: ['准备素材', 'Prepare'],
  registering: ['注册账号', 'Register'],
  credential_ready: ['获取凭证', 'Credential'],
  parse_credentials: ['解析凭证', 'Parse'],
  validate_credentials: ['校验凭证', 'Validate'],
  select_accounts: ['选择账号', 'Select'],
  preflight: ['运行预检', 'Preflight'],
  extracting: ['提取链接', 'Extract'],
  saving: ['保存结果', 'Save'],
  save_account: ['账号入库', 'Save account'],
  upi_free_preflight: ['账号准备', 'Account setup'],
  upi_generate_link: ['生成链接', 'Generate link'],
  upi_api_payment: ['API 支付', 'API payment'],
  upi_plus_recheck: ['Plus 复检', 'Plus recheck'],
  upi_codex_followup: ['Codex 补跑', 'Codex follow-up'],
  upi_complete: ['完成', 'Complete'],
  kakao_account_setup: ['账号准备', 'Account setup'],
  kakao_preflight: ['运行预检', 'Preflight'],
  kakao_generate_link: ['韩国提链', 'Kakao link'],
  kakao_api_payment: ['支付 API', 'Payment API'],
  kakao_plus_recheck: ['Plus 复检', 'Plus recheck'],
  kakao_subscription_cancel: ['取消续订', 'Cancel renewal'],
  kakao_codex_followup: ['Codex 补跑', 'Codex follow-up'],
  kakao_complete: ['完成', 'Complete'],
  gopay_account_setup: ['GoPay \u8d26\u53f7\u51c6\u5907', 'Account setup'],
  gopay_proxy: ['\u5206\u914d ID/TH \u4ee3\u7406', 'Assign ID/TH proxies'],
  gopay_checkout: ['\u521b\u5efa Checkout', 'Create checkout'],
  gopay_methods: ['\u9a8c\u8bc1 GoPay \u65b9\u5f0f', 'Verify GoPay method'],
  gopay_promotion: ['\u63d0\u4ea4 TH Promotion', 'Submit TH promotion'],
  gopay_confirm: ['\u786e\u8ba4 0 IDR \u94fe\u63a5', 'Confirm 0 IDR link'],
  gopay_complete: ['\u5b8c\u6210', 'Complete'],
  gcash_account_setup: ['账号准备', 'Account setup'],
  gcash_subscription_check: ['验证 AT 与 Free', 'Verify AT and Free'],
  gcash_preflight: ['AT 与代理预检', 'AT and proxy preflight'],
  gcash_checkout: ['创建 PH Checkout', 'Create PH checkout'],
  gcash_promo: ['提交 Promotion', 'Submit promotion'],
  gcash_promotion: ['提交 Promotion', 'Submit promotion'],
  gcash_billing: ['填写菲律宾资料', 'Fill PH billing'],
  gcash_action: ['提交 GCash', 'Submit GCash'],
  gcash_qr: ['提取扫码链接', 'Extract QR link'],
  gcash_done: ['扫码链接已生成', 'QR link generated'],
  gcash_saving: ['保存提链结果', 'Save link result'],
  gcash_browser_login: ['Roxy 登录账号', 'Roxy account login'],
  gcash_browser_open: ['登录态打开链接', 'Open link while signed in'],
  gcash_qr_captured: ['保存完整二维码', 'Save complete QR image'],
  gcash_payment_wait: ['等待扫码到账', 'Wait for QR payment'],
  gcash_session_refresh: ['读取新会话', 'Read refreshed session'],
  gcash_plus_verify: ['新 AT 验证 Plus', 'Verify Plus with new AT'],
  gcash_browser_done: ['保存新 AT', 'Save refreshed AT'],
  gcash_codex_followup: ['Codex 补跑接码', 'Codex OAuth and SMS'],
  gcash_complete: ['完成', 'Complete'],
  retrying: ['更换代理重试', 'Retry with new proxies'],
  failed: ['提链失败', 'Link failed'],
  api_payment: ['提交支付 API', 'Submit payment API'],
  promotion: ['VN 优惠验证', 'VN promotion check'],
  provider: ['NL iDEAL Provider', 'NL iDEAL provider'],
  approval: ['NL Approve / 跳转', 'NL approve / redirect'],
  plus_recheck: ['Plus 双源复检', 'Dual Plus verification'],
  subscription_cancel: ['取消自动续订', 'Cancel renewal'],
  codex_followup: ['Codex 补跑', 'Codex follow-up'],
  completed: ['完成', 'Complete'],
}

function normalizeStage(value: unknown) {
  const raw = String(value || '').toLowerCase()
  const aliases: Record<string, string> = {
    registration: 'registering',
    register: 'registering',
    credential: 'credential_ready',
    credentials: 'credential_ready',
    parse: 'parse_credentials',
    validate: 'validate_credentials',
    checkout: 'extracting',
    promotion: 'extracting',
    provider: 'extracting',
    extract: 'extracting',
    result: 'saving',
    persisted: 'saving',
  }
  return aliases[raw] || raw
}

function normalizeWorkbenchStage(value: unknown, moduleKey: WorkbenchKey) {
  const raw = String(value || '').trim().toLowerCase()
  if (moduleKey === 'gcash') {
    const aliases: Record<string, string> = {
      pending: 'gcash_account_setup',
      queued: 'gcash_account_setup',
      claimed: 'gcash_account_setup',
      preparing: 'gcash_account_setup',
      registering: 'gcash_account_setup',
      credential_ready: 'gcash_account_setup',
      parse_credentials: 'gcash_account_setup',
      select_accounts: 'gcash_account_setup',
      gcash_subscription_check: 'gcash_preflight',
      subscription_check: 'gcash_preflight',
      gcash_eligibility: 'gcash_preflight',
      preflight: 'gcash_preflight',
      retrying: 'gcash_preflight',
      gcash_checkout: 'gcash_checkout',
      gcash_promo: 'gcash_promotion',
      gcash_promotion: 'gcash_promotion',
      gcash_billing: 'gcash_billing',
      extracting: 'gcash_action',
      gcash_action: 'gcash_action',
      gcash_qr: 'gcash_qr',
      gcash_done: 'gcash_saving',
      saving: 'gcash_saving',
      gcash_browser_login: 'gcash_browser_login',
      gcash_browser_open: 'gcash_browser_open',
      gcash_qr_captured: 'gcash_qr_captured',
      gcash_payment_wait: 'gcash_payment_wait',
      gcash_session_refresh: 'gcash_session_refresh',
      gcash_plus_verify: 'gcash_plus_verify',
      gcash_browser_done: 'gcash_browser_done',
      completed: 'gcash_complete',
    }
    return aliases[raw] || raw
  }
  const stage = normalizeStage(value)
  if (moduleKey === 'kakao') {
    const aliases: Record<string, string> = {
      pending: 'kakao_account_setup',
      queued: 'kakao_account_setup',
      preparing: 'kakao_account_setup',
      registering: 'kakao_account_setup',
      credential_ready: 'kakao_account_setup',
      parse_credentials: 'kakao_account_setup',
      select_accounts: 'kakao_account_setup',
      preflight: 'kakao_preflight',
      extracting: 'kakao_generate_link',
      saving: 'kakao_generate_link',
      api_payment: 'kakao_api_payment',
      plus_recheck: 'kakao_plus_recheck',
      plus_confirmed: 'kakao_plus_recheck',
      subscription_cancel: 'kakao_subscription_cancel',
      codex_followup: 'kakao_codex_followup',
      completed: 'kakao_complete',
    }
    return aliases[stage] || stage
  }
  if (moduleKey === 'gopay') {
    const aliases: Record<string, string> = {
      pending: 'gopay_proxy',
      queued: 'gopay_proxy',
      claimed: 'gopay_proxy',
      preparing: 'gopay_proxy',
      registering: 'gopay_proxy',
      credential_ready: 'gopay_proxy',
      parse_credentials: 'gopay_proxy',
      select_accounts: 'gopay_proxy',
      gopay_account_setup: 'gopay_proxy',
      preflight: 'gopay_proxy',
      proxy: 'gopay_proxy',
      extracting: 'gopay_checkout',
      checkout: 'gopay_checkout',
      methods: 'gopay_methods',
      promotion: 'gopay_promotion',
      confirm: 'gopay_confirm',
      saving: 'gopay_complete',
      completed: 'gopay_complete',
      complete: 'gopay_complete',
    }
    return aliases[stage] || stage
  }
  if (moduleKey !== 'upi') return stage
  const aliases: Record<string, string> = {
    preparing: 'upi_free_preflight',
    registering: 'upi_free_preflight',
    credential_ready: 'upi_free_preflight',
    parse_credentials: 'upi_free_preflight',
    validate_credentials: 'upi_free_preflight',
    select_accounts: 'upi_free_preflight',
    preflight: 'upi_free_preflight',
    free_preflight: 'upi_free_preflight',
    free_check: 'upi_free_preflight',
    preflight_checking: 'upi_free_preflight',
    preflight_free: 'upi_free_preflight',
    extracting: 'upi_generate_link',
    checkout: 'upi_generate_link',
    promotion: 'upi_generate_link',
    provider: 'upi_generate_link',
    generate_link: 'upi_generate_link',
    link_ready: 'upi_api_payment',
    countdown: 'upi_api_payment',
    waiting_scan: 'upi_api_payment',
    waiting_payment: 'upi_api_payment',
    payment_window: 'upi_api_payment',
    api_payment: 'upi_api_payment',
    paying: 'upi_api_payment',
    payment: 'upi_api_payment',
    callback: 'upi_api_payment',
    awaiting_callback: 'upi_api_payment',
    bridge_terminal: 'upi_api_payment',
    bridge_uncertain: 'upi_api_payment',
    paid_remote: 'upi_api_payment',
    payment_uncertain: 'upi_api_payment',
    plus_recheck: 'upi_plus_recheck',
    plus_verify: 'upi_plus_recheck',
    recheck: 'upi_plus_recheck',
    verify: 'upi_plus_recheck',
    postflight_checking: 'upi_plus_recheck',
    plus_confirmed: 'upi_plus_recheck',
    plus_not_confirmed: 'upi_plus_recheck',
    codex_followup: 'upi_codex_followup',
    codex_oauth: 'upi_codex_followup',
    saving: 'upi_complete',
    persisted: 'upi_complete',
    completed: 'upi_complete',
    done: 'upi_complete',
    terminal_plus_confirmed: 'upi_complete',
    terminal_link_ready: 'upi_complete',
  }
  return aliases[stage] || stage
}

function resolveItemStage(item: any, moduleKey: WorkbenchKey, stages: string[]) {
  if (moduleKey === 'gcash') return buildGcashProgress(item).currentStage
  const result = runItemResult(item)
  const status = String(item?.status || '')
  const persistedFailureStage = ['failed', 'cancelled', 'interrupted'].includes(status) ? result.failed_stage || result.last_stage : ''
  const stage = normalizeWorkbenchStage(persistedFailureStage || item?.stage || stages[0], moduleKey)
  if (stages.includes(stage)) return stage
  if (moduleKey === 'upi') {
    if (status === 'succeeded') return 'upi_complete'
    if (result.postflight_plan) return 'upi_plus_recheck'
    if (result.payment_task_id || result.remote_status) return 'upi_api_payment'
    if (result.link_expires_at || result.upi_state?.link_window) return 'upi_api_payment'
    if (result.url || result.link || result.long_link) return 'upi_generate_link'
    return 'upi_free_preflight'
  }
  if (status === 'succeeded' || status === 'partially_succeeded') return stages[stages.length - 1]
  return stages[0]
}

function itemProgressPercent(item: any, moduleKey: WorkbenchKey, stages: string[]) {
  if (moduleKey === 'gcash') return buildGcashProgress(item).progress
  const status = String(item?.status || '')
  if (status === 'succeeded') return 100
  const stage = resolveItemStage(item, moduleKey, stages)
  const index = Math.max(0, stages.indexOf(stage))
  const base = stages.length > 0 ? Math.round((index / stages.length) * 100) : 0
  return Math.max(['running', 'claimed'].includes(status) ? 3 : 0, Math.min(99, base))
}

function proxyLineStats(value: string) {
  const lines = value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
  const unique = new Set(lines)
  const invalid = lines.filter((line) => !/^(https?|socks5h?):\/\//i.test(line) && !/^[^\s:@]+:[^\s@]+@[^\s:]+:\d+$/.test(line))
  return { total: lines.length, unique: unique.size, duplicates: lines.length - unique.size, invalid: invalid.length }
}

type ProxyPreflightProgress = {
  completed: number
  total: number
  success_count: number
  failure_count: number
  concurrency: number
  elapsed_ms: number
}

async function streamProxyPoolTest(
  payload: Record<string, any>,
  onProgress: (progress: ProxyPreflightProgress) => void,
) {
  const response = await fetch(`${API_BASE}/workbenches/upi/proxy-test/stream`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(getAuthToken() ? { Authorization: `Bearer ${getAuthToken()}` } : {}),
    },
    body: JSON.stringify(payload),
  })
  if (!response.ok) throw new Error(await response.text())
  if (!response.body) throw new Error('The proxy preflight progress stream is unavailable.')

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  const finalResultRef: { value: Record<string, any> | null } = { value: null }
  const consume = (line: string) => {
    if (!line.trim()) return
    const event = JSON.parse(line) as Record<string, any>
    if (event.type === 'progress') {
      onProgress({
        completed: Number(event.completed || 0),
        total: Number(event.total || 0),
        success_count: Number(event.success_count || 0),
        failure_count: Number(event.failure_count || 0),
        concurrency: Number(event.concurrency || 1),
        elapsed_ms: Number(event.elapsed_ms || 0),
      })
    } else if (event.type === 'completed') {
      finalResultRef.value = event.result && typeof event.result === 'object' ? event.result : null
    } else if (event.type === 'error') {
      throw new Error(String(event.error || 'Proxy preflight failed.'))
    }
  }

  while (true) {
    const { value, done } = await reader.read()
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done })
    const lines = buffer.split('\n')
    buffer = lines.pop() || ''
    lines.forEach(consume)
    if (done) break
  }
  if (buffer.trim()) consume(buffer)
  const finalResult = finalResultRef.value
  if (!finalResult) throw new Error('The proxy preflight stream ended before completion.')
  return finalResult
}

function Checkbox({ checked, onChange, label, description, disabled = false }: { checked: boolean; onChange: (checked: boolean) => void; label: string; description?: string; disabled?: boolean }) {
  return (
    <label className="flex min-h-16 cursor-pointer items-start gap-2.5 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2.5 text-sm text-[var(--text-secondary)] transition-colors hover:bg-[var(--bg-hover)]">
      <input
        type="checkbox"
        className="checkbox-accent mt-0.5 h-4 w-4 shrink-0"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
      <span><span className="block font-medium text-[var(--text-primary)]">{label}</span>{description ? <span className="mt-0.5 block text-xs leading-5 text-[var(--text-muted)]">{description}</span> : null}</span>
    </label>
  )
}

function SaveIndicator({ state, updatedAt, language, onRetry }: {
  state: SaveState
  updatedAt?: string
  language: string
  onRetry: () => void
}) {
  const meta = {
    loading: { label: text(language, '载入配置', 'Loading profile'), icon: Loader2, tone: 'text-[var(--text-muted)]' },
    dirty: { label: text(language, '有未保存修改', 'Unsaved changes'), icon: Clock3, tone: 'text-amber-500' },
    saving: { label: text(language, '保存中', 'Saving'), icon: Loader2, tone: 'text-[var(--accent)]' },
    saved: { label: updatedAt ? `${text(language, '已保存', 'Saved')} · ${formatTime(updatedAt)}` : text(language, '已保存', 'Saved'), icon: Check, tone: 'text-emerald-500' },
    failed: { label: text(language, '保存失败，点击重试', 'Save failed, retry'), icon: AlertCircle, tone: 'text-red-500' },
  }[state]
  const Icon = meta.icon
  return (
    <button
      type="button"
      onClick={() => state === 'failed' && onRetry()}
      className={cn('inline-flex items-center gap-1.5 text-xs', meta.tone, state === 'failed' && 'cursor-pointer hover:underline')}
    >
      <Icon className={cn('h-3.5 w-3.5', ['loading', 'saving'].includes(state) && 'animate-spin')} />
      {meta.label}
    </button>
  )
}

function ModeSwitch({ mode, modes, onChange, disabled, language, moduleKey, upiLibraryMode }: {
  mode: WorkbenchEntryMode
  modes: WorkbenchEntryMode[]
  onChange: (mode: WorkbenchEntryMode) => void
  disabled: boolean
  language: string
  moduleKey?: WorkbenchKey
  upiLibraryMode?: WorkbenchEntryMode
}) {
  if (['upi', 'kakao', 'gopay', 'ideal', 'gcash', 'paypal'].includes(moduleKey || '')) {
    const accountLibraryActive = mode !== 'manual_token'
    const existingAccountsOnly = moduleKey === 'gopay'
    return (
      <div className="grid gap-1 rounded-xl border border-[var(--border)] bg-[var(--bg-input)] p-1 sm:grid-cols-2">
        <button
          type="button"
          disabled={disabled}
          onClick={() => onChange(upiLibraryMode || (existingAccountsOnly ? 'existing_accounts' : 'auto_register'))}
          className={cn('flex items-center gap-3 rounded-lg px-4 py-3 text-left transition-colors', accountLibraryActive ? 'bg-[var(--accent)] text-white shadow-sm' : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]')}
        >
          <Users className="h-4 w-4 shrink-0" />
          <span><span className="block text-sm font-semibold">{text(language, existingAccountsOnly ? '已有账号' : '账号库', existingAccountsOnly ? 'Existing accounts' : 'Account library')}</span><span className={cn('mt-0.5 hidden text-xs xl:block', accountLibraryActive ? 'text-white/75' : 'text-[var(--text-muted)]')}>{text(language, existingAccountsOnly ? '从账号库选择一个或多个账号' : '自动注册或选择已有账号', existingAccountsOnly ? 'Select one or more stored accounts' : 'Register automatically or select stored accounts')}</span></span>
        </button>
        <button
          type="button"
          disabled={disabled}
          onClick={() => onChange('manual_token')}
          className={cn('flex items-center gap-3 rounded-lg px-4 py-3 text-left transition-colors', mode === 'manual_token' ? 'bg-[var(--accent)] text-white shadow-sm' : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]')}
        >
          <FileKey2 className="h-4 w-4 shrink-0" />
          <span><span className="block text-sm font-semibold">{text(language, '手动多 AT', 'Manual tokens')}</span><span className={cn('mt-0.5 hidden text-xs xl:block', mode === 'manual_token' ? 'text-white/75' : 'text-[var(--text-muted)]')}>{text(language, '粘贴并解析多条凭证', 'Paste and parse credentials')}</span></span>
        </button>
      </div>
    )
  }
  return (
    <div className="grid gap-1 rounded-xl border border-[var(--border)] bg-[var(--bg-input)] p-1 sm:grid-cols-3">
      {MODE_META.filter((item) => modes.includes(item.key)).map((item) => {
        const Icon = item.icon
        const active = mode === item.key
        return (
          <button
            key={item.key}
            type="button"
            disabled={disabled}
            onClick={() => onChange(item.key)}
            className={cn(
              'flex min-w-0 items-center gap-3 rounded-lg px-4 py-3 text-left transition-colors',
              active
                ? 'bg-[var(--accent)] text-white shadow-sm'
                : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
            )}
          >
            <Icon className="h-4 w-4 shrink-0" />
            <span className="min-w-0">
              <span className="block truncate text-sm font-semibold">{text(language, item.zh, item.en)}</span>
              <span className={cn('mt-0.5 hidden truncate text-xs xl:block', active ? 'text-white/75' : 'text-[var(--text-muted)]')}>
                {text(language, item.descriptionZh, item.descriptionEn)}
              </span>
            </span>
          </button>
        )
      })}
    </div>
  )
}

function PaypalExtractionModeSwitch({ mode, onChange, disabled, language }: {
  mode: PaypalExtractionMode
  onChange: (mode: PaypalExtractionMode) => void
  disabled: boolean
  language: string
}) {
  const options: Array<{
    key: PaypalExtractionMode
    icon: typeof Cpu
    zh: string
    en: string
    badge: string
  }> = [
    { key: 'auto', icon: Cpu, zh: '自动选择', en: 'Automatic', badge: 'Audit' },
    { key: 'oaics', icon: Fingerprint, zh: 'OAI 九步 BA', en: 'OAI nine-step BA', badge: 'BA' },
    { key: 'cs', icon: Route, zh: 'CS 提链', en: 'CS extraction', badge: 'BA' },
  ]

  return (
    <div className="border-b border-[var(--border)] p-3">
      <FieldLabel>{text(language, '提链模式', 'Extraction mode')}</FieldLabel>
      <div role="radiogroup" aria-label={text(language, 'PayPal 提链模式', 'PayPal extraction mode')} className="grid gap-1 rounded-lg border border-[var(--border)] bg-[var(--bg-base)] p-1 sm:grid-cols-3">
        {options.map((option) => {
          const Icon = option.icon
          const active = mode === option.key
          return (
            <button
              key={option.key}
              type="button"
              role="radio"
              aria-checked={active}
              disabled={disabled}
              onClick={() => onChange(option.key)}
              className={cn(
                'flex min-w-0 items-center gap-2 rounded-md px-3 py-2 text-left transition-colors',
                active
                  ? 'bg-[var(--accent)] text-white shadow-sm'
                  : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
              )}
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span className="min-w-0 flex-1 truncate text-xs font-semibold">{text(language, option.zh, option.en)}</span>
              <span className={cn('shrink-0 font-mono text-[9px]', active ? 'text-white/75' : 'text-[var(--text-muted)]')}>{option.badge}</span>
            </button>
          )
        })}
      </div>
    </div>
  )
}

function FieldLabel({ children, hint }: { children: React.ReactNode; hint?: React.ReactNode }) {
  return (
    <div className="mb-1.5 flex items-center justify-between gap-3">
      <label className="text-sm font-medium text-[var(--text-secondary)]">{children}</label>
      {hint ? <span className="text-xs text-[var(--text-muted)]">{hint}</span> : null}
    </div>
  )
}

function ProxyTextarea({ label, value, onChange, placeholder, disabled, helper, language }: {
  label: string
  value: string
  onChange: (value: string) => void
  placeholder: string
  disabled: boolean
  helper?: string
  language: string
}) {
  const stats = proxyLineStats(value)
  return (
    <div>
      <FieldLabel
        hint={text(
          language,
          `${stats.unique} 有效 · ${stats.duplicates} 重复 · ${stats.invalid} 格式待检查`,
          `${stats.unique} unique · ${stats.duplicates} duplicates · ${stats.invalid} invalid`,
        )}
      >
        {label}
      </FieldLabel>
      <textarea
        value={value}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder}
        rows={5}
        className="control-surface control-surface-mono resize-y"
      />
      {helper ? <p className="mt-1 text-[11px] leading-4 text-[var(--text-muted)]">{helper}</p> : null}
    </div>
  )
}

export function CompactProxyPoolRow({
  label,
  description,
  routeLabel,
  value,
  savedAt,
  disabled,
  placeholder,
  language,
  onSave,
  testKind = 'upi',
  compact = false,
  persistenceLabel,
}: {
  label: string
  description: string
  routeLabel: string
  value: string
  savedAt?: string
  disabled: boolean
  placeholder: string
  language: string
  onSave: (value: string) => Promise<boolean>
  testKind?: string
  compact?: boolean
  persistenceLabel?: string
}) {
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState(value)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [testing, setTesting] = useState(false)
  const [cleaning, setCleaning] = useState(false)
  const [testState, setTestState] = useState<'idle' | 'success' | 'failed'>('idle')
  const [testResult, setTestResult] = useState<any>(null)
  const [preflightProgress, setPreflightProgress] = useState<ProxyPreflightProgress | null>(null)
  const stats = proxyLineStats(value)
  const draftStats = proxyLineStats(draft)
  const configured = stats.unique > 0
  const needsAttention = stats.invalid > 0
  const supportsBulkPreflight = ['kakao_kr', 'kakao_vn', 'gopay_id', 'gopay_th', 'ideal_nl', 'ideal_vn', 'paypal_main', 'paypal_auto_main', 'paypal_oaics_main', 'paypal_promotion', 'paypal_gb', 'paypal_jp', 'direct_card_us', 'direct_card_ph'].includes(testKind)

  const handleOpenChange = (next: boolean) => {
    if (saving || testing || cleaning) return
    setOpen(next)
    if (next) {
      setDraft(value)
      setError('')
    }
  }

  const save = async () => {
    setSaving(true)
    setError('')
    try {
      const saved = await onSave(draft)
      if (saved) setOpen(false)
      else setError(text(language, '保存未完成，请重试。', 'Save did not complete. Try again.'))
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setSaving(false)
    }
  }

  const testPool = async () => {
    if (!value.trim()) return
    setTesting(true)
    setError('')
    setTestState('idle')
    setTestResult(null)
    setPreflightProgress(supportsBulkPreflight ? {
      completed: 0,
      total: Math.min(10, stats.unique),
      success_count: 0,
      failure_count: 0,
      concurrency: 20,
      elapsed_ms: 0,
    } : null)
    if (supportsBulkPreflight) setOpen(true)
    try {
      const response = supportsBulkPreflight
        ? await streamProxyPoolTest(
            { proxy_pool: value, kind: testKind, sample_size: 10, concurrency: 20 },
            setPreflightProgress,
          )
        : await apiFetch('/workbenches/upi/proxy-test', {
            method: 'POST',
            body: JSON.stringify({ proxy_pool: value, kind: testKind, sample_size: 10 }),
          })
      setTestState(response?.ok === false ? 'failed' : 'success')
      setTestResult(response)
      setOpen(true)
    } catch (caught) {
      setTestState('failed')
      setTestResult({
        total: 0,
        success_count: 0,
        failure_count: 0,
        error: caught instanceof Error ? caught.message : String(caught),
        results: [],
      })
      setOpen(true)
    } finally {
      setTesting(false)
      setPreflightProgress(null)
    }
  }

  const cleanPool = async () => {
    if (!supportsBulkPreflight || !draft.trim()) return
    setCleaning(true)
    setError('')
    setTestState('idle')
    setTestResult(null)
    setPreflightProgress({
      completed: 0,
      total: draftStats.unique,
      success_count: 0,
      failure_count: 0,
      concurrency: 20,
      elapsed_ms: 0,
    })
    try {
      const response = await streamProxyPoolTest(
        {
          proxy_pool: draft,
          kind: testKind,
          full_scan: true,
          concurrency: 20,
        },
        setPreflightProgress,
      )
      if (typeof response?.cleaned_proxy_pool === 'string') setDraft(response.cleaned_proxy_pool)
      setTestState(Number(response?.failure_count || 0) > 0 ? 'failed' : 'success')
      setTestResult(response)
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : String(caught)
      setError(message)
      setTestState('failed')
      setTestResult({ total: 0, success_count: 0, failure_count: 0, error: message, results: [] })
    } finally {
      setCleaning(false)
      setPreflightProgress(null)
    }
  }

  const testTotal = Number(testResult?.total || 0)
  const testSuccess = Number(testResult?.success_count || 0)
  const testFailure = Number(testResult?.failure_count ?? Math.max(0, testTotal - testSuccess))
  const testSummary = testResult
    ? testResult?.full_scan
      ? text(language, `预检 ${testTotal}，保留 ${testSuccess}，移除 ${testFailure}`, `Checked ${testTotal}, kept ${testSuccess}, removed ${testFailure}`)
      : text(language, `抽测 ${testTotal}，通过 ${testSuccess}，失败 ${testFailure}`, `Tested ${testTotal}, passed ${testSuccess}, failed ${testFailure}`)
    : ''

  return (
    <Dialog.Root open={open} onOpenChange={handleOpenChange}>
      <div className={cn('flex min-w-0 items-stretch', compact && 'overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--bg-input)]')}>
        <Dialog.Trigger asChild>
          <button
            type="button"
            disabled={disabled}
            className="group flex min-w-0 flex-1 items-center gap-3 px-3 py-3 text-left transition-colors hover:bg-[var(--bg-hover)] disabled:cursor-not-allowed disabled:opacity-60"
          >
          <span className={cn(
            'flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border',
            configured && !needsAttention
              ? 'border-emerald-500/25 bg-emerald-500/10 text-emerald-500'
              : needsAttention
                ? 'border-amber-500/25 bg-amber-500/10 text-amber-500'
                : 'border-[var(--border)] bg-[var(--bg-input)] text-[var(--text-muted)]',
          )}>
            <Network className="h-4 w-4" />
          </span>
          <span className="min-w-0 flex-1">
            <span className="flex min-w-0 items-center gap-2">
              <span className="truncate text-xs font-semibold text-[var(--text-primary)]">{label}</span>
              {!compact ? <Badge variant={configured ? needsAttention ? 'warning' : 'success' : 'secondary'}>
                {configured
                  ? needsAttention ? text(language, '需检查', 'Check') : text(language, '可用', 'Ready')
                  : text(language, '未配置', 'Not set')}
              </Badge> : null}
            </span>
            <span className="mt-0.5 block truncate text-[11px] text-[var(--text-muted)]">{compact ? configured ? text(language, `${stats.unique} 个节点`, `${stats.unique} nodes`) : text(language, '未配置', 'Not configured') : description}</span>
            <span className={cn('mt-0.5 truncate text-[10px] text-[var(--text-muted)] sm:hidden', compact ? 'hidden' : 'block')}>
              {text(language, `${stats.unique} 个节点`, `${stats.unique} nodes`)} · {savedAt ? `${text(language, '保存', 'Saved')} ${formatTime(savedAt)}` : text(language, '尚未保存', 'Not saved')}
            </span>
          </span>
          <span className={cn('shrink-0 text-right', compact ? 'hidden' : 'hidden sm:block')}>
            <span className="block text-xs font-semibold text-[var(--text-primary)]">
              {text(language, `${stats.unique} 个节点`, `${stats.unique} nodes`)}
            </span>
            <span className="mt-0.5 block text-[11px] text-[var(--text-muted)]">
              {savedAt ? `${text(language, '保存', 'Saved')} ${formatTime(savedAt)}` : text(language, '尚未保存', 'Not saved')}
            </span>
          </span>
            {!compact ? <Settings2 className="h-4 w-4 shrink-0 text-[var(--text-muted)] transition-colors group-hover:text-[var(--accent)]" /> : null}
          </button>
        </Dialog.Trigger>
        <button
          type="button"
          disabled={disabled || !configured || testing || cleaning}
          onClick={testPool}
          className={cn('m-2 ml-0 inline-flex shrink-0 items-center justify-center gap-1 rounded-md border px-2 text-[10px] transition-colors disabled:opacity-45', compact ? 'min-w-9' : 'min-w-14 sm:min-w-32', testState === 'success' ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-500' : testState === 'failed' ? 'border-red-500/30 bg-red-500/10 text-red-500' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}
          title={text(language, '测试此代理池', 'Test this proxy pool')}
        >
          {testing ? <Loader2 className="h-3 w-3 animate-spin" /> : <Activity className="h-3 w-3" />}
          {!compact ? <span className="sm:hidden">{testState === 'success' ? text(language, '通过', 'Passed') : testState === 'failed' ? text(language, '失败', 'Failed') : text(language, '测试', 'Test')}</span> : null}
          {!compact ? <span className="hidden sm:inline">{testSummary || text(language, '抽测代理', 'Test proxies')}</span> : null}
        </button>
      </div>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/65 backdrop-blur-[2px]" />
        <Dialog.Content className="fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100dvh-32px)] w-[min(680px,calc(100vw-32px))] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--bg-card)] shadow-2xl outline-none max-sm:bottom-0 max-sm:left-0 max-sm:top-auto max-sm:max-h-[88dvh] max-sm:w-full max-sm:translate-x-0 max-sm:translate-y-0 max-sm:rounded-b-none max-sm:rounded-t-xl">
          <div className="flex items-start gap-3 border-b border-[var(--border)] px-4 py-3.5">
            <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent)]">
              <Network className="h-4 w-4" />
            </span>
            <span className="min-w-0 flex-1">
              <Dialog.Title className="text-sm font-semibold text-[var(--text-primary)]">{label}</Dialog.Title>
              <Dialog.Description className="mt-0.5 text-[11px] text-[var(--text-muted)]">{description}</Dialog.Description>
            </span>
            <Dialog.Close asChild>
              <button type="button" disabled={saving || testing || cleaning} className="rounded-md p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] disabled:opacity-45" title={text(language, '关闭', 'Close')}>
                <X className="h-4 w-4" />
              </button>
            </Dialog.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4">
            <div className="mb-3 flex items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2 text-[11px] text-[var(--text-secondary)]">
              <Route className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
              <span className="font-medium text-[var(--text-primary)]">{routeLabel}</span>
              <span className="ml-auto text-[var(--text-muted)]">{text(language, '每行一个代理节点', 'One proxy per line')}</span>
            </div>
            <ProxyTextarea
              label={text(language, '代理池内容', 'Proxy pool')}
              value={draft}
              onChange={setDraft}
              disabled={saving || testing || cleaning}
              placeholder={placeholder}
              helper={text(language, '支持 http://、socks5://、socks5h:// 或 user:pass@host:port。', 'Supports http://, socks5://, socks5h://, or user:pass@host:port.')}
              language={language}
            />
            <div className="mt-3 grid grid-cols-4 gap-2 text-center">
              {[
                [text(language, '总行数', 'Lines'), draftStats.total],
                [text(language, '有效节点', 'Unique'), draftStats.unique],
                [text(language, '重复', 'Duplicate'), draftStats.duplicates],
                [text(language, '待检查', 'Invalid'), draftStats.invalid],
              ].map(([name, amount]) => (
                <div key={String(name)} className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-2 py-2">
                  <div className="text-[10px] text-[var(--text-muted)]">{name}</div>
                  <div className="mt-0.5 text-sm font-semibold text-[var(--text-primary)]">{amount}</div>
                </div>
              ))}
            </div>
            {supportsBulkPreflight && (testing || cleaning) && preflightProgress ? (
              <div className="mt-4 rounded-lg border border-[var(--accent)]/30 bg-[var(--accent-soft)]/40 px-3 py-3">
                <div className="flex items-center gap-2">
                  <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
                  <span className="text-xs font-semibold text-[var(--text-primary)]">
                    {cleaning ? text(language, '代理池预检中', 'Proxy pool preflight') : text(language, '代理池抽测中', 'Testing proxy pool')}
                  </span>
                  <span className="ml-auto font-mono text-xs font-semibold text-[var(--text-primary)]">
                    {preflightProgress.completed}/{preflightProgress.total}
                  </span>
                  <Badge variant="default">{preflightProgress.concurrency}×</Badge>
                </div>
                <div
                  className="mt-2 h-2 overflow-hidden rounded-full bg-[var(--border)]"
                  role="progressbar"
                  aria-valuemin={0}
                  aria-valuemax={Math.max(1, preflightProgress.total)}
                  aria-valuenow={preflightProgress.completed}
                >
                  <div
                    className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-200"
                    style={{ width: `${preflightProgress.total > 0 ? Math.min(100, (preflightProgress.completed / preflightProgress.total) * 100) : 0}%` }}
                  />
                </div>
                <div className="mt-2 flex items-center gap-4 text-[10px] text-[var(--text-muted)]">
                  <span>{text(language, '通过', 'Passed')} <strong className="text-emerald-500">{preflightProgress.success_count}</strong></span>
                  <span>{text(language, '失败', 'Failed')} <strong className="text-red-500">{preflightProgress.failure_count}</strong></span>
                  <span className="ml-auto font-mono">{Math.max(0, preflightProgress.elapsed_ms / 1000).toFixed(1)}s</span>
                </div>
              </div>
            ) : null}
            {testResult ? (
              <div className="mt-4 overflow-hidden rounded-lg border border-[var(--border)]">
                <div className="flex flex-wrap items-center gap-2 border-b border-[var(--border)] bg-[var(--bg-input)] px-3 py-2">
                  <span className="text-xs font-semibold text-[var(--text-primary)]">{text(language, '最近抽测结果', 'Latest proxy test')}</span>
                  <Badge variant={testFailure > 0 ? 'danger' : 'success'}>{testSummary}</Badge>
                  {testResult.token_account ? <span className="text-[10px] text-[var(--text-muted)]">AT · {String(testResult.token_account)}</span> : null}
                  {testResult.full_scan ? <span className="ml-auto font-mono text-[10px] text-[var(--text-muted)]">{Number(testResult.concurrency || 1)}× · {Math.max(0, Number(testResult.elapsed_ms || 0) / 1000).toFixed(1)}s</span> : null}
                </div>
                {testResult.error ? <div className="px-3 py-2 text-xs text-red-500">{String(testResult.error)}</div> : null}
                {Array.isArray(testResult.results) && testResult.results.length > 0 ? (
                  <div className="max-h-52 overflow-auto">
                    <table className="min-w-[620px] w-full text-[10px]">
                      <thead className="sticky top-0 bg-[var(--bg-pane)] text-[var(--text-muted)]"><tr><th className="px-3 py-2 text-left">#</th><th className="px-3 py-2 text-left">{text(language, '脱敏节点', 'Masked node')}</th><th className="px-3 py-2 text-left">IP / {text(language, '国家', 'Country')}</th><th className="px-3 py-2 text-left">{text(language, '延迟', 'Latency')}</th><th className="px-3 py-2 text-left">{text(language, '结果', 'Result')}</th></tr></thead>
                      <tbody>{testResult.results.map((result: any, index: number) => <tr key={`${result.index || index}-${result.host || ''}`} className="border-t border-[var(--border)]/60"><td className="px-3 py-2 text-[var(--text-muted)]">{result.index || index + 1}</td><td className="px-3 py-2 font-mono text-[var(--text-secondary)]">{result.host || result.route || '-'}</td><td className="px-3 py-2 font-mono text-[var(--text-secondary)]">{result.ip || '-'}{result.country ? ` / ${result.country}` : ''}</td><td className="px-3 py-2 text-[var(--text-secondary)]">{Number.isFinite(Number(result.latency_ms)) ? `${Number(result.latency_ms)} ms` : '-'}</td><td className="px-3 py-2"><Badge variant={result.ok ? 'success' : 'danger'}>{result.ok ? text(language, '通过', 'Passed') : String(result.error || text(language, '失败', 'Failed'))}</Badge></td></tr>)}</tbody>
                    </table>
                  </div>
                ) : null}
              </div>
            ) : null}
            {error ? <div className="mt-3 rounded-lg border border-red-500/25 bg-red-500/10 px-3 py-2 text-xs text-red-500">{error}</div> : null}
          </div>
          <div className="flex flex-wrap items-center gap-3 border-t border-[var(--border)] bg-[var(--bg-pane)]/55 px-4 py-3">
            <span className="text-[10px] text-[var(--text-muted)]">
              {persistenceLabel || (savedAt ? `${text(language, '上次保存', 'Last saved')} ${formatTime(savedAt)}` : text(language, '首次保存后将跨模式复用', 'The saved pool is shared across modes'))}
            </span>
            <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
              {supportsBulkPreflight ? <Button type="button" variant="outline" size="sm" onClick={cleanPool} disabled={saving || testing || cleaning || !draft.trim()}>{cleaning ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="mr-1.5 h-3.5 w-3.5" />}{text(language, '并发预检并清理', 'Preflight and clean')}</Button> : null}
              <Dialog.Close asChild><Button type="button" variant="outline" size="sm" disabled={saving || testing || cleaning}>{text(language, '取消', 'Cancel')}</Button></Dialog.Close>
              <Button type="button" size="sm" onClick={save} disabled={saving || testing || cleaning}>
                {saving ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Save className="mr-1.5 h-3.5 w-3.5" />}
                {text(language, '保存代理池', 'Save pool')}
              </Button>
            </div>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}

function UpiServiceDialogRow({ kind, value, savedAt, disabled, language, onSave, compact = false, foargePool = {}, onFoargePoolChange }: {
  kind: 'foarge' | 'kakao' | 'codex'
  value: Record<string, any>
  savedAt?: string
  disabled: boolean
  language: string
  onSave: (value: Record<string, any>) => Promise<boolean>
  compact?: boolean
  foargePool?: Record<string, any>
  onFoargePoolChange?: (value: Record<string, any>) => void
}) {
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState<Record<string, any>>(value)
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testMessage, setTestMessage] = useState('')
  const [cdkSearch, setCdkSearch] = useState('')
  const [newFoargeCredentials, setNewFoargeCredentials] = useState('')
  const [foargeActionId, setFoargeActionId] = useState('')
  const isFoarge = kind === 'foarge'
  const isKakao = kind === 'kakao'
  const isPaymentApi = isFoarge || isKakao
  const kakaoProvider = String(draft.provider || 'customer_api') === 'payment_link_api' ? 'payment_link_api' : 'customer_api'
  const isKakaoPaymentLink = isKakao && kakaoProvider === 'payment_link_api'
  const title = isFoarge
    ? 'Foarge API'
    : isKakao
      ? text(language, '韩国 Kakao 支付 API', 'Korea Kakao payment API')
      : text(language, 'Plus 后补跑 Codex', 'Post-Plus Codex follow-up')
  const description = isFoarge
    ? text(language, '提链后等待远端支付与回调终态', 'Wait for remote payment and callback state')
    : isKakao
      ? isKakaoPaymentLink
        ? text(language, '提交 NicePay 长链到 Payment Link 工作台，支付完成后强复检 Plus', 'Submit the NicePay link to the Payment Link workstation, then verify Plus')
        : text(language, '提交本地 NicePay 长链，通过 Customer API 完成 Kakao Pay 并确认 Plus', 'Submit a local NicePay link through the Customer API, complete Kakao Pay, and confirm Plus')
    : text(language, 'Plus 确认后进入独立 Codex OAuth 队列', 'Queue Codex OAuth independently after Plus is confirmed')
  const Icon = isPaymentApi ? CreditCard : FileKey2
  const recordedCdkUsage = Array.isArray(draft.cdk_usage_records) ? draft.cdk_usage_records.filter((item: any) => item && typeof item === 'object') : []
  const recordedCdkCodes = new Set(recordedCdkUsage.map((item: any) => String(item?.code || '').trim().toUpperCase()).filter(Boolean))
  const legacyCdkUsage = String(draft.used_cdk_pool || '').split(/\r?\n/).map((code) => code.trim().toUpperCase()).filter((code) => code && !recordedCdkCodes.has(code)).map((code) => ({ code, outcome: 'legacy_unmapped', email: '', account_id: 0, updated_at: '' }))
  const cdkUsageRecords = [...recordedCdkUsage, ...legacyCdkUsage].sort((left: any, right: any) => String(right?.updated_at || '').localeCompare(String(left?.updated_at || '')))
  const normalizedCdkSearch = cdkSearch.trim().toLowerCase()
  const filteredCdkUsage = cdkUsageRecords.filter((item: any) => !normalizedCdkSearch || [item?.code, item?.email, item?.account_id, item?.run_id, item?.provider].some((value) => String(value || '').toLowerCase().includes(normalizedCdkSearch)))
  const cdkOutcome = (value: unknown) => {
    const outcome = String(value || '').toLowerCase()
    if (outcome === 'plus_confirmed') return { label: text(language, '已确认 Plus', 'Plus confirmed'), variant: 'success' as const }
    if (outcome === 'accepted') return { label: text(language, 'API 已受理', 'API accepted'), variant: 'default' as const }
    if (outcome === 'cdk_rejected') return { label: text(language, 'CDK 已被拒绝', 'CDK rejected'), variant: 'danger' as const }
    if (outcome === 'submit_uncertain') return { label: text(language, '提交结果待确认', 'Submit uncertain'), variant: 'warning' as const }
    if (['submit_failed', 'status_failed', 'failed'].includes(outcome)) return { label: text(language, '订单失败', 'Order failed'), variant: 'danger' as const }
    if (outcome === 'expired') return { label: text(language, '链接已失效', 'Link expired'), variant: 'danger' as const }
    if (outcome === 'plus_unconfirmed') return { label: text(language, '支付成功，Plus 待确认', 'Paid, Plus unconfirmed'), variant: 'warning' as const }
    return { label: text(language, '历史记录', 'History'), variant: 'secondary' as const }
  }

  const update = (key: string, next: any) => setDraft((current) => ({ ...current, [key]: next }))
  const handleOpen = (next: boolean) => {
    if (saving) return
    setOpen(next)
    if (next) {
      setDraft(value)
      setTestMessage('')
      setCdkSearch('')
      setNewFoargeCredentials('')
    }
  }
  const save = async () => {
    setSaving(true)
    try {
      const ok = await onSave(draft)
      if (!ok) return
      if (isFoarge) {
        const credentials = Array.from(new Set(newFoargeCredentials.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)))
        if (credentials.length > 0) {
          const pool = await apiFetch('/workbenches/upi/foarge-credentials', {
            method: 'POST',
            body: JSON.stringify({ credentials, auth_mode: credentials.every((entry) => /^PBK-/i.test(entry)) ? 'pbk' : 'api_key' }),
          })
          onFoargePoolChange?.(pool)
          setNewFoargeCredentials('')
        }
      }
      setOpen(false)
    } catch (caught) {
      setTestMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setSaving(false)
    }
  }
  const testFoarge = async () => {
    const credential = newFoargeCredentials.split(/\r?\n/).map((line) => line.trim()).find(Boolean) || String(draft.credential || '')
    setTesting(true)
    setTestMessage('')
    try {
      const response = await apiFetch('/workbenches/upi/foarge-test', {
        method: 'POST',
        body: JSON.stringify({ credential, base_url: String(draft.base_url || 'https://foarge.com/api/publisher/v1') }),
      })
      setTestMessage(response?.ok === false ? text(language, '连接失败', 'Connection failed') : text(language, '连接通过', 'Connection passed'))
    } catch (caught) {
      setTestMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setTesting(false)
    }
  }
  const actOnFoargeCredential = async (credentialId: string, action: 'test' | 'reset' | 'delete') => {
    setFoargeActionId(`${action}:${credentialId}`)
    setTestMessage('')
    try {
      const response = await apiFetch(`/workbenches/upi/foarge-credentials/${encodeURIComponent(credentialId)}${action === 'delete' ? '' : `/${action}`}`, {
        method: action === 'delete' ? 'DELETE' : 'POST',
      })
      if (action === 'test') {
        setTestMessage(text(language, 'CDK 连接测试通过', 'CDK connection test passed'))
        const pool = await apiFetch('/workbenches/upi/foarge-credentials')
        onFoargePoolChange?.(pool)
      } else {
        onFoargePoolChange?.(response)
      }
    } catch (caught) {
      setTestMessage(caught instanceof Error ? caught.message : String(caught))
      const pool = await apiFetch('/workbenches/upi/foarge-credentials').catch(() => null)
      if (pool) onFoargePoolChange?.(pool)
    } finally {
      setFoargeActionId('')
    }
  }

  return (
    <Dialog.Root open={open} onOpenChange={handleOpen}>
      <Dialog.Trigger asChild>
        <button type="button" disabled={disabled} className={cn('group flex w-full items-center gap-3 px-3 py-3 text-left hover:bg-[var(--bg-hover)] disabled:opacity-60', compact && 'rounded-lg border border-[var(--border)] bg-[var(--bg-input)]')}>
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-[var(--border)] bg-[var(--bg-input)] text-[var(--accent)]"><Icon className="h-4 w-4" /></span>
          <span className="min-w-0 flex-1"><span className="flex items-center gap-2"><span className="truncate text-sm font-semibold text-[var(--text-primary)]">{title}</span>{!compact ? <Badge variant={value.enabled ? 'success' : 'secondary'}>{value.enabled ? text(language, '已启用', 'Enabled') : text(language, '未启用', 'Disabled')}</Badge> : null}</span><span className="mt-0.5 block truncate text-[11px] text-[var(--text-muted)]">{compact ? value.enabled ? text(language, '已启用', 'Enabled') : text(language, '未启用', 'Disabled') : description}</span></span>
          <span className={cn('text-right', compact ? 'hidden' : 'hidden sm:block')}><span className="block text-[11px] text-[var(--text-secondary)]">{isKakao ? (String(value.provider || 'customer_api') === 'payment_link_api' ? 'Payment Link API' : 'Customer API') : isPaymentApi ? String(value.base_url || '默认 API') : String(value.browser_mode || 'legacy_cloak')}</span><span className="mt-0.5 block text-[10px] text-[var(--text-muted)]">{savedAt ? formatTime(savedAt) : text(language, '尚未保存', 'Not saved')}</span></span>
          {!compact ? <Settings2 className="h-4 w-4 text-[var(--text-muted)] group-hover:text-[var(--accent)]" /> : null}
        </button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/65 backdrop-blur-[2px]" />
        <Dialog.Content className="fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100dvh-32px)] w-[min(680px,calc(100vw-32px))] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--bg-card)] shadow-2xl outline-none max-sm:bottom-0 max-sm:left-0 max-sm:top-auto max-sm:max-h-[88dvh] max-sm:w-full max-sm:translate-x-0 max-sm:translate-y-0 max-sm:rounded-b-none max-sm:rounded-t-xl">
          <div className="flex items-start gap-3 border-b border-[var(--border)] px-4 py-3.5"><span className="flex h-9 w-9 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent)]"><Icon className="h-4 w-4" /></span><span className="min-w-0 flex-1"><Dialog.Title className="text-sm font-semibold text-[var(--text-primary)]">{title}</Dialog.Title><Dialog.Description className="mt-0.5 text-[11px] text-[var(--text-muted)]">{description}</Dialog.Description></span><Dialog.Close asChild><button type="button" className="rounded-md p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-hover)]"><X className="h-4 w-4" /></button></Dialog.Close></div>
          <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-4 py-4">
            <Checkbox checked={Boolean(draft.enabled)} onChange={(checked) => update('enabled', checked)} label={isFoarge ? text(language, '启用 Foarge API 支付和回调等待', 'Enable Foarge payment and callback wait') : isKakao ? text(language, '启用 Kakao API 支付与 Plus 确认', 'Enable Kakao API payment and Plus confirmation') : text(language, '启用 Plus 后自动补跑 Codex OAuth', 'Enable automatic post-Plus Codex OAuth')} />
            {isFoarge ? (
              <div className="space-y-3">
                <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="min-w-0 flex-1"><div className="text-xs font-semibold text-[var(--text-primary)]">{text(language, 'Foarge CDK 池', 'Foarge CDK pool')}</div><div className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, 'CDK 可复用；容量不足时会冷却并自动切换下一条。', 'Credentials are reusable and automatically rotate when capacity is cooling down.')}</div></div>
                    <Badge variant="secondary">{text(language, `总数 ${Number(foargePool.total || 0)}`, `Total ${Number(foargePool.total || 0)}`)}</Badge>
                    <Badge variant={Number(foargePool.available || 0) > 0 ? 'success' : 'secondary'}>{text(language, `可用 ${Number(foargePool.available || 0)}`, `Ready ${Number(foargePool.available || 0)}`)}</Badge>
                    <Badge variant={Number(foargePool.cooldown || 0) > 0 ? 'warning' : 'secondary'}>{text(language, `等待释放 ${Number(foargePool.cooldown || 0)}`, `Cooling ${Number(foargePool.cooldown || 0)}`)}</Badge>
                    <Badge variant={Number(foargePool.invalid || 0) > 0 ? 'danger' : 'secondary'}>{text(language, `无效 ${Number(foargePool.invalid || 0)}`, `Invalid ${Number(foargePool.invalid || 0)}`)}</Badge>
                  </div>
                  <div className="mt-3"><FieldLabel>{text(language, '新增 CDK（每行一条）', 'Add CDKs (one per line)')}</FieldLabel><textarea rows={4} value={newFoargeCredentials} onChange={(event) => setNewFoargeCredentials(event.target.value)} className="control-surface min-h-24 font-mono text-xs" autoComplete="off" placeholder="PBK-..." /></div>
                  <div className="mt-3 max-h-56 overflow-auto rounded-md border border-[var(--border)] bg-[var(--bg-base)]/50">
                    {Array.isArray(foargePool.items) && foargePool.items.length > 0 ? foargePool.items.map((item: any) => {
                      const status = String(item?.status || 'error')
                      const statusMeta = status === 'ready' ? { label: text(language, '可用', 'Ready'), variant: 'success' as const } : status === 'cooldown' ? { label: text(language, '等待释放', 'Cooling'), variant: 'warning' as const } : status === 'invalid' ? { label: text(language, '无效', 'Invalid'), variant: 'danger' as const } : { label: text(language, '待重试', 'Retry'), variant: 'secondary' as const }
                      const busy = foargeActionId.endsWith(String(item?.id || ''))
                      return <div key={String(item?.id)} className="flex items-center gap-2 border-b border-[var(--border)]/60 px-3 py-2.5 last:border-0"><div className="min-w-0 flex-1"><div className="flex items-center gap-2"><code className="text-xs font-semibold text-[var(--text-primary)]">{item?.masked || '-'}</code><Badge variant={statusMeta.variant}>{statusMeta.label}</Badge><span className="text-[10px] uppercase text-[var(--text-muted)]">{item?.auth_mode || 'api_key'}</span></div><div className="mt-1 truncate text-[10px] text-[var(--text-muted)]" title={String(item?.last_error || '')}>{item?.last_error || (item?.last_checked_at ? `${text(language, '最近检测', 'Last checked')} ${formatTime(item.last_checked_at)}` : text(language, '尚未检测', 'Not checked yet'))}</div></div><div className="flex shrink-0 gap-1"><button type="button" className="table-action-btn" disabled={busy} onClick={() => actOnFoargeCredential(String(item.id), 'test')} title={text(language, '测试', 'Test')}><Activity className="h-3 w-3" /></button>{status !== 'ready' ? <button type="button" className="table-action-btn" disabled={busy} onClick={() => actOnFoargeCredential(String(item.id), 'reset')} title={text(language, '重新启用', 'Reset')}><RotateCcw className="h-3 w-3" /></button> : null}<button type="button" className="table-action-btn" disabled={busy} onClick={() => actOnFoargeCredential(String(item.id), 'delete')} title={text(language, '删除', 'Delete')}><Trash2 className="h-3 w-3" /></button></div></div>
                    }) : <div className="px-3 py-8 text-center text-xs text-[var(--text-muted)]">{text(language, '暂无已保存 CDK', 'No saved CDKs')}</div>}
                  </div>
                </div>
                <div className="grid gap-3 sm:grid-cols-2">
                <div><FieldLabel>{text(language, 'API 地址', 'API base URL')}</FieldLabel><input value={draft.base_url || 'https://foarge.com/api/publisher/v1'} onChange={(event) => update('base_url', event.target.value)} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '加价（CNY）', 'Markup (CNY)')}</FieldLabel><input type="number" min="0" step="0.01" value={draft.markup_cny ?? 0} onChange={(event) => update('markup_cny', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '轮询间隔（秒）', 'Poll interval (s)')}</FieldLabel><input type="number" min="3" value={draft.poll_interval || 10} onChange={(event) => update('poll_interval', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '排队超时（秒）', 'Queue timeout (s)')}</FieldLabel><input type="number" min="30" value={draft.queue_timeout || 1800} onChange={(event) => update('queue_timeout', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '支付超时（秒）', 'Payment timeout (s)')}</FieldLabel><input type="number" min="30" value={draft.payment_timeout || 1800} onChange={(event) => update('payment_timeout', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, 'Plus 复检超时（秒）', 'Plus verify timeout (s)')}</FieldLabel><input type="number" min="5" value={draft.plus_verify_timeout || 90} onChange={(event) => update('plus_verify_timeout', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, 'Plus 复检间隔（秒）', 'Plus verify interval (s)')}</FieldLabel><input type="number" min="1" value={draft.plus_verify_interval || 5} onChange={(event) => update('plus_verify_interval', Number(event.target.value))} className="control-surface" /></div>
                </div>
              </div>
            ) : isKakao ? (
              <div className="space-y-3">
                <div>
                  <FieldLabel>{text(language, '支付服务', 'Payment service')}</FieldLabel>
                  <div className="grid grid-cols-2 gap-1 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] p-1">
                    {[
                      { value: 'customer_api', label: 'Customer API' },
                      { value: 'payment_link_api', label: 'Payment Link API' },
                    ].map((option) => {
                      const selected = kakaoProvider === option.value
                      return <button key={option.value} type="button" aria-pressed={selected} onClick={() => update('provider', option.value)} className={cn('h-9 rounded-md px-3 text-xs font-semibold transition-colors', selected ? 'bg-[var(--accent)] text-white shadow-sm' : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{option.label}</button>
                    })}
                  </div>
                </div>
                <div className="grid grid-cols-2 gap-px overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--border)] sm:grid-cols-4">
                  {(isKakaoPaymentLink ? [
                    [text(language, '接口版本', 'API version'), 'Payment Link API 1.0'],
                    [text(language, '提交接口', 'Submit API'), '/payment-links/submit'],
                    [text(language, '任务模型', 'Task model'), 'WORKSTATION'],
                    [text(language, '成功终态', 'Success terminal'), 'completed'],
                  ] : [
                    [text(language, '接口版本', 'API version'), 'Customer API v1.3'],
                    [text(language, '渠道', 'Channel'), 'KAKAO_KK'],
                    [text(language, '模式', 'Mode'), 'READY_LINK'],
                    [text(language, '支付方式', 'Payment method'), 'kakao_pay'],
                  ]).map(([label, protocolValue]) => (
                    <div key={protocolValue} className="min-w-0 bg-[var(--bg-input)] px-3 py-2.5">
                      <div className="text-[10px] text-[var(--text-muted)]">{label}</div>
                      <div className="mt-1 truncate font-mono text-xs font-semibold text-[var(--text-primary)]" title={protocolValue}>{protocolValue}</div>
                    </div>
                  ))}
                </div>
                <div><FieldLabel>{isKakaoPaymentLink ? text(language, 'Payment Link CDK 池（与 Customer API 独立）', 'Payment Link CDK pool (separate from Customer API)') : text(language, 'Customer API CDK 池（与 Payment Link 独立）', 'Customer API CDK pool (separate from Payment Link)')}</FieldLabel><textarea rows={5} value={isKakaoPaymentLink ? draft.payment_link_cdk_pool || '' : draft.cdk_pool || ''} onChange={(event) => update(isKakaoPaymentLink ? 'payment_link_cdk_pool' : 'cdk_pool', event.target.value)} className="control-surface min-h-28 font-mono" placeholder={isKakaoPaymentLink ? 'PAYMENT-CDK-...' : 'XXXX-XXXX-XXXX-XXXX'} /></div>
                {!isKakaoPaymentLink ? <div><FieldLabel>{text(language, '不可再用 CDK 池（仅 Customer API 明确拒绝后移入）', 'Unavailable CDK pool (only Customer API rejection retires a CDK)')}</FieldLabel><textarea rows={4} value={draft.used_cdk_pool || ''} readOnly className="control-surface min-h-24 font-mono opacity-75" placeholder={text(language, '暂无不可再用 CDK', 'No unavailable CDKs yet')} /></div> : null}
                <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] p-3">
                  <div className="flex flex-wrap items-center gap-2"><div className="min-w-0 flex-1"><div className="text-xs font-semibold text-[var(--text-primary)]">{text(language, 'CDK 使用记录查询', 'CDK usage lookup')}</div><div className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, '按完整/部分 CDK、账号邮箱或账号 ID 查找。', 'Search by full/partial CDK, account email, or account ID.')}</div></div><Badge variant="secondary">{filteredCdkUsage.length}/{cdkUsageRecords.length}</Badge></div>
                  <label className="relative mt-2 block"><Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" /><input value={cdkSearch} onChange={(event) => setCdkSearch(event.target.value)} className="control-surface h-9 pl-8 font-mono text-xs" placeholder={text(language, '输入 CDK 或账号…', 'Enter a CDK or account…')} /></label>
                  <div className="mt-2 max-h-52 overflow-auto rounded-md border border-[var(--border)] bg-[var(--bg-base)]/50">
                    {filteredCdkUsage.length === 0 ? <div className="px-3 py-8 text-center text-xs text-[var(--text-muted)]">{text(language, '没有匹配的 CDK 记录', 'No matching CDK records')}</div> : filteredCdkUsage.map((item: any, index: number) => { const meta = cdkOutcome(item?.outcome); const providerLabel = String(item?.provider || 'customer_api') === 'payment_link_api' ? 'Payment Link' : 'Customer'; return <div key={`${String(item?.code)}:${String(item?.run_item_id || '')}:${String(item?.updated_at || index)}`} className="grid gap-1 border-b border-[var(--border)]/60 px-3 py-2.5 last:border-0 sm:grid-cols-[190px_minmax(0,1fr)_auto]"><div className="font-mono text-xs font-semibold text-[var(--text-primary)]">{item?.code}</div><div className="min-w-0"><div className="truncate text-xs text-[var(--text-secondary)]" title={String(item?.email || '')}>{item?.email || text(language, '历史记录没有账号映射', 'No account mapping in legacy record')}</div><div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">{item?.account_id ? `ID ${item.account_id}` : item?.run_item_id ? `Item ${item.run_item_id}` : '-'} · {providerLabel}</div></div><div className="flex items-start justify-end"><Badge variant={meta.variant}>{meta.label}</Badge></div></div> })}
                  </div>
                </div>
                <div className="grid gap-3 sm:grid-cols-2">
                  <div><FieldLabel>{text(language, 'API 地址', 'API base URL')}</FieldLabel><input value={isKakaoPaymentLink ? 'https://kakao.546789.shop' : 'https://customer.i7wap.xyz'} readOnly className="control-surface opacity-75" /></div>
                  <div><FieldLabel>{text(language, '提交超时（秒）', 'Submit timeout (s)')}</FieldLabel><input type="number" min="5" max={isKakaoPaymentLink ? 120 : 300} value={isKakaoPaymentLink ? draft.payment_link_submit_timeout || 30 : draft.submit_timeout || 75} onChange={(event) => update(isKakaoPaymentLink ? 'payment_link_submit_timeout' : 'submit_timeout', Number(event.target.value))} className="control-surface" /></div>
                  <div><FieldLabel>{text(language, '状态轮询间隔（秒）', 'Status poll interval (s)')}</FieldLabel><input type="number" min="1" max="60" value={isKakaoPaymentLink ? draft.payment_link_poll_interval || 5 : draft.poll_interval || 15} onChange={(event) => update(isKakaoPaymentLink ? 'payment_link_poll_interval' : 'poll_interval', Number(event.target.value))} className="control-surface" /></div>
                  <div><FieldLabel>{text(language, '单次状态请求超时（秒）', 'Status request timeout (s)')}</FieldLabel><input type="number" min="5" max="120" value={isKakaoPaymentLink ? draft.payment_link_status_timeout || 30 : draft.status_timeout || 30} onChange={(event) => update(isKakaoPaymentLink ? 'payment_link_status_timeout' : 'status_timeout', Number(event.target.value))} className="control-surface" /></div>
                  {isKakaoPaymentLink ? <><div><FieldLabel>{text(language, 'Plus 复检超时（秒）', 'Plus verify timeout (s)')}</FieldLabel><input type="number" min="5" max="300" value={draft.plus_verify_timeout || 90} onChange={(event) => update('plus_verify_timeout', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Plus 复检间隔（秒）', 'Plus verify interval (s)')}</FieldLabel><input type="number" min="1" max="60" value={draft.plus_verify_interval || 5} onChange={(event) => update('plus_verify_interval', Number(event.target.value))} className="control-surface" /></div></> : null}
                </div>
                <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2.5 text-xs leading-5 text-[var(--text-muted)]">{isKakaoPaymentLink ? text(language, '本地 NicePay 长链 → Payment Link 工作台 → completed 支付终态 → AT Plus 强复检。切换支付服务不会读取或修改 Customer API 的 CDK 池。', 'Local NicePay link → Payment Link workstation → completed payment terminal → AT Plus verification. Switching services does not read or modify the Customer API CDK pool.') : text(language, '本地 NicePay 长链 → KAKAO_KK / READY_LINK → Kakao Pay → Plus 确认。只有 Customer API 明确拒绝 CDK 时才移入不可用池；切换支付服务不会读取或修改 Payment Link CDK 池。', 'Local NicePay link → KAKAO_KK / READY_LINK → Kakao Pay → Plus confirmation. Only explicit Customer API rejection retires a CDK; switching services does not read or modify the Payment Link CDK pool.')}</div>
              </div>
            ) : <>
              <div className="grid gap-3 sm:grid-cols-2">
                <div><FieldLabel>{text(language, '执行流程', 'Execution flow')}</FieldLabel><select value={draft.browser_mode || 'legacy_cloak'} onChange={(event) => update('browser_mode', event.target.value)} className="control-surface"><option value="legacy_cloak">{text(language, '旧项目原流程（Cloak）', 'Legacy source flow (Cloak)')}</option><option value="camoufox_headed">Camoufox 前台</option><option value="camoufox_headless">Camoufox 后台</option><option value="bitbrowser_headed">BitBrowser 前台</option><option value="bitbrowser_hidden">BitBrowser 隐藏</option><option value="bitbrowser_headless">BitBrowser 后台</option></select></div>
                <div><FieldLabel>{text(language, '并发数', 'Concurrency')}</FieldLabel><input type="number" min={1} max={MAX_CODEX_OAUTH_CONCURRENCY} value={Math.max(1, Math.min(MAX_CODEX_OAUTH_CONCURRENCY, Number(draft.concurrency || 1)))} onChange={(event) => update('concurrency', Math.max(1, Math.min(MAX_CODEX_OAUTH_CONCURRENCY, Number(event.target.value || 1))))} className="control-surface" /></div>
              </div>
              {String(draft.browser_mode || 'legacy_cloak') === 'legacy_cloak' ? <Checkbox checked={Boolean(draft.cloak_headed)} onChange={(checked) => update('cloak_headed', checked)} label={text(language, '开启 Cloak 有头模式（显示浏览器窗口）', 'Enable Cloak headed mode (show browser window)')} /> : null}
              <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2.5 text-xs leading-5 text-[var(--text-muted)]">{text(language, '默认直接复用旧项目 .env 中的 Cloak、邮箱 OTP、接码平台和国家配置。开启有头后，仅对应的 Codex 补跑任务显示 Cloak 窗口。', 'By default this reuses the source project .env for Cloak, email OTP, SMS provider, and country settings. Headed mode only shows Cloak for the corresponding Codex follow-up task.')}</div>
            </>}
            {testMessage ? <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2 text-xs text-[var(--text-secondary)]">{testMessage}</div> : null}
          </div>
          <div className="flex items-center justify-end gap-2 border-t border-[var(--border)] bg-[var(--bg-pane)]/55 px-4 py-3">{isFoarge ? <Button type="button" variant="outline" size="sm" onClick={testFoarge} disabled={testing || (!newFoargeCredentials.trim() && !String(draft.credential || '').trim())}>{testing ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Activity className="mr-1.5 h-3.5 w-3.5" />}{text(language, '测试新增 CDK', 'Test new CDK')}</Button> : null}<Dialog.Close asChild><Button type="button" variant="outline" size="sm">{text(language, '取消', 'Cancel')}</Button></Dialog.Close><Button type="button" size="sm" onClick={save} disabled={saving}>{saving ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Save className="mr-1.5 h-3.5 w-3.5" />}{text(language, '保存设置', 'Save settings')}</Button></div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}

function IdealPaymentApiRow({ value, savedAt, compact = false, language }: {
  value: Record<string, any>
  savedAt?: string
  compact?: boolean
  language: string
}) {
  return (
    <div className={cn('flex w-full items-center gap-3 px-3 py-3', compact && 'rounded-lg border border-[var(--border)] bg-[var(--bg-input)]')}>
      <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-[var(--border)] bg-[var(--bg-input)] text-[var(--text-muted)]"><CreditCard className="h-4 w-4" /></span>
      <span className="min-w-0 flex-1"><span className="flex items-center gap-2"><span className="truncate text-sm font-semibold text-[var(--text-primary)]">{text(language, 'iDEAL 支付 API', 'iDEAL payment API')}</span><Badge variant="secondary">{text(language, '待对接', 'Pending')}</Badge></span><span className="mt-0.5 block text-[11px] text-[var(--text-muted)]">{text(language, '接口结构已预留，收到支付文档后再接入；当前不会发送支付请求', 'The contract is reserved; no payment request is sent until provider documentation is integrated')}</span></span>
      {!compact ? <span className="hidden text-right sm:block"><span className="block font-mono text-[11px] text-[var(--text-secondary)]">{String(value.provider || 'pending_documentation')}</span><span className="mt-0.5 block text-[10px] text-[var(--text-muted)]">{savedAt ? formatTime(savedAt) : '-'}</span></span> : null}
    </div>
  )
}

const UPI_WORKFLOW_STATUS_OPTIONS = [
  { value: 'not_run', zh: '未运行', en: 'Not run', variant: 'secondary' },
  { value: 'queued', zh: '排队中', en: 'Queued', variant: 'secondary' },
  { value: 'registering', zh: '注册中', en: 'Registering', variant: 'default' },
  { value: 'free_preflight', zh: '账号准备', en: 'Account setup', variant: 'default' },
  { value: 'extracting_link', zh: '提链中', en: 'Extracting link', variant: 'default' },
  { value: 'link_ready', zh: '链接已生成', en: 'Link ready', variant: 'success' },
  { value: 'waiting_payment', zh: '等待支付', en: 'Waiting payment', variant: 'warning' },
  { value: 'paying', zh: '支付中', en: 'Paying', variant: 'warning' },
  { value: 'plus_rechecking', zh: 'Plus 复检中', en: 'Plus rechecking', variant: 'default' },
  { value: 'not_eligible', zh: '不符合条件', en: 'Not eligible', variant: 'warning' },
  { value: 'uncertain', zh: '支付结果待核对', en: 'Payment result uncertain', variant: 'warning' },
  { value: 'link_expired', zh: '链接过期', en: 'Link expired', variant: 'danger' },
  { value: 'link_failed', zh: '提链失败', en: 'Link failed', variant: 'danger' },
  { value: 'payment_failed', zh: '支付失败', en: 'Payment failed', variant: 'danger' },
  { value: 'plus_recheck_failed', zh: 'Plus 复检失败', en: 'Plus recheck failed', variant: 'danger' },
  { value: 'banned', zh: '账号已封禁', en: 'Banned', variant: 'danger' },
  { value: 'cancelled', zh: '已取消', en: 'Cancelled', variant: 'secondary' },
  { value: 'completed', zh: '已完成', en: 'Completed', variant: 'success' },
] as const

const CODEX_FOLLOWUP_STATUS_OPTIONS = [
  { value: 'succeeded', zh: '补跑成功', en: 'Succeeded', variant: 'success', summaryKey: 'codex_succeeded' },
  { value: 'failed', zh: '补跑失败', en: 'Failed', variant: 'danger', summaryKey: 'codex_failed' },
  { value: 'running', zh: '补跑中', en: 'Running', variant: 'default', summaryKey: 'codex_running' },
  { value: 'queued', zh: '等待补跑', en: 'Queued', variant: 'warning', summaryKey: 'codex_queued' },
  { value: 'not_run', zh: '未补跑', en: 'Not run', variant: 'secondary', summaryKey: 'codex_not_run' },
  { value: 'cancelled', zh: '已取消', en: 'Cancelled', variant: 'secondary', summaryKey: 'codex_cancelled' },
  { value: 'interrupted', zh: '已中断', en: 'Interrupted', variant: 'warning', summaryKey: 'codex_interrupted' },
  { value: 'skipped', zh: '已跳过', en: 'Skipped', variant: 'secondary', summaryKey: 'codex_skipped' },
  { value: 'deactivated', zh: '账号已废', en: 'Deactivated', variant: 'danger', summaryKey: 'codex_deactivated' },
] as const

const OAI_CHAIN_STATUS_OPTIONS = [
  { value: 'oaics', zh: 'OAI 链', en: 'OAI chain', variant: 'success', summaryKey: 'oai_oaics' },
  { value: 'cs', zh: 'CS 链', en: 'CS chain', variant: 'default', summaryKey: 'oai_cs' },
  { value: 'error', zh: '检测异常', en: 'Audit error', variant: 'danger', summaryKey: 'oai_error' },
  { value: 'unverified', zh: '未检测', en: 'Not audited', variant: 'secondary', summaryKey: 'oai_unverified' },
] as const

type UpiWorkflowBadgeVariant = (typeof UPI_WORKFLOW_STATUS_OPTIONS)[number]['variant']
type CodexFollowupBadgeVariant = (typeof CODEX_FOLLOWUP_STATUS_OPTIONS)[number]['variant']
type OaiChainBadgeVariant = (typeof OAI_CHAIN_STATUS_OPTIONS)[number]['variant']

function getUpiWorkflowStatus(status: unknown) {
  const normalized = String(status || 'not_run').trim().toLowerCase()
  return UPI_WORKFLOW_STATUS_OPTIONS.find((option) => option.value === normalized) || {
    value: normalized,
    zh: normalized || '未运行',
    en: normalized || 'Not run',
    variant: 'secondary' as UpiWorkflowBadgeVariant,
  }
}

function getCodexFollowupStatus(status: unknown) {
  const raw = String(status || 'not_run').trim().toLowerCase()
  const normalized = raw === 'success' ? 'succeeded' : raw === 'retrying' ? 'running' : raw
  return CODEX_FOLLOWUP_STATUS_OPTIONS.find((option) => option.value === normalized) || {
    value: normalized || 'not_run',
    zh: normalized || '未补跑',
    en: normalized || 'Not run',
    variant: 'secondary' as CodexFollowupBadgeVariant,
    summaryKey: '',
  }
}

function getOaiChainStatus(status: unknown) {
  const normalized = String(status || 'unverified').trim().toLowerCase() || 'unverified'
  return OAI_CHAIN_STATUS_OPTIONS.find((option) => option.value === normalized) || {
    value: normalized,
    zh: normalized,
    en: normalized,
    variant: 'secondary' as OaiChainBadgeVariant,
    summaryKey: '',
  }
}

function getUpiWorkflowFallbackMessage(status: string, language: string) {
  if (status === 'waiting_payment') {
    return text(language, '提链成功，等待扫码支付或 API 支付入队。', 'Link ready; waiting for QR payment or API payment queueing.')
  }
  return ''
}

function mailboxSelectionKey(item: Pick<MailboxPoolItem, 'source' | 'id' | 'email'>) {
  return `${item.source}:${item.id}:${item.email.toLowerCase()}`
}

const MAX_SELECTED_MAILBOXES = 1000

function MailboxSelector({ selected, onSelectedChange, disabled, language }: {
  selected: Map<string, MailboxPoolItem>
  onSelectedChange: (next: Map<string, MailboxPoolItem>) => void
  disabled: boolean
  language: string
}) {
  const [items, setItems] = useState<MailboxPoolItem[]>([])
  const [source, setSource] = useState('all')
  const [search, setSearch] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [selectionError, setSelectionError] = useState('')

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const params = new URLSearchParams({ source, status_filter: 'available', limit: '5000' })
      const response = await apiFetch(`/account-tools/email-pool?${params}`)
      setItems(normalizeList(response) as MailboxPoolItem[])
    } catch (caught) {
      setItems([])
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }, [source])

  useEffect(() => { void load() }, [load])

  const normalizedSearch = search.trim().toLowerCase()
  const visible = items.filter((item) => !normalizedSearch || item.email.toLowerCase().includes(normalizedSearch))
  const visibleKeys = visible.map(mailboxSelectionKey)
  const allVisibleSelected = visibleKeys.length > 0 && visibleKeys.every((key) => selected.has(key))
  const toggle = (item: MailboxPoolItem) => {
    const next = new Map(selected)
    const key = mailboxSelectionKey(item)
    if (next.has(key)) next.delete(key)
    else if (next.size < MAX_SELECTED_MAILBOXES) next.set(key, item)
    else {
      setSelectionError(text(language, `单次最多选择 ${MAX_SELECTED_MAILBOXES} 个邮箱`, `Select up to ${MAX_SELECTED_MAILBOXES} mailboxes per run`))
      return
    }
    setSelectionError('')
    onSelectedChange(next)
  }
  const toggleVisible = () => {
    const next = new Map(selected)
    if (allVisibleSelected) visible.forEach((item) => next.delete(mailboxSelectionKey(item)))
    else visible.forEach((item) => {
      if (next.size < MAX_SELECTED_MAILBOXES) next.set(mailboxSelectionKey(item), item)
    })
    setSelectionError(!allVisibleSelected && visibleKeys.some((key) => !next.has(key))
      ? text(language, `已达到单次 ${MAX_SELECTED_MAILBOXES} 个邮箱上限`, `The ${MAX_SELECTED_MAILBOXES}-mailbox limit was reached`)
      : '')
    onSelectedChange(next)
  }

  return (
    <div className="space-y-3 rounded-lg border border-[var(--border)] p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="text-xs font-semibold text-[var(--text-primary)]">{text(language, '筛选邮箱进行注册', 'Filter mailboxes for registration')}</div>
          <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, '可选；未勾选时仍按注册数量从邮箱池自动领取。', 'Optional; without a selection, mailboxes are still claimed automatically by count.')}</div>
        </div>
        <div className="flex items-center gap-2">
          <Badge variant={selected.size ? 'default' : 'secondary'}>{text(language, `已选 ${selected.size}`, `${selected.size} selected`)}</Badge>
          {selected.size ? <Button type="button" variant="ghost" size="sm" disabled={disabled} onClick={() => onSelectedChange(new Map())}>{text(language, '清空', 'Clear')}</Button> : null}
        </div>
      </div>
      <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_160px_auto]">
        <label className="relative block">
          <Search className="absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" />
          <input value={search} onChange={(event) => setSearch(event.target.value)} disabled={disabled} className="control-surface pl-9" placeholder={text(language, '搜索邮箱', 'Search mailboxes')} />
        </label>
        <select value={source} onChange={(event) => setSource(event.target.value)} disabled={disabled} className="control-surface">
          <option value="all">{text(language, '全部来源', 'All sources')}</option>
          <option value="outlook">Outlook</option>
          <option value="generic_api">{text(language, '通用 API', 'Generic API')}</option>
          <option value="icloud">iCloud</option>
        </select>
        <Button type="button" variant="outline" size="sm" onClick={load} disabled={disabled || loading} title={text(language, '刷新邮箱池', 'Refresh mailbox pool')} aria-label={text(language, '刷新邮箱池', 'Refresh mailbox pool')}>
          <RefreshCw className={cn('h-3.5 w-3.5', loading && 'animate-spin')} />
        </Button>
      </div>
      {error ? <div className="text-xs text-red-500">{error}</div> : null}
      {selectionError ? <div className="text-xs text-amber-600 dark:text-amber-400">{selectionError}</div> : null}
      <div className="max-h-64 overflow-auto border-y border-[var(--border)]">
        <table className="w-full min-w-[560px] text-xs">
          <thead className="sticky top-0 z-10 bg-[var(--bg-pane)]">
            <tr className="border-b border-[var(--border)]">
              <th className="w-10 px-3 py-2 text-left"><input type="checkbox" checked={allVisibleSelected} disabled={disabled || visible.length === 0} onChange={toggleVisible} aria-label={text(language, '选择当前筛选结果', 'Select filtered results')} /></th>
              <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '邮箱', 'Mailbox')}</th>
              <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '来源', 'Source')}</th>
              <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '导入时间', 'Imported')}</th>
            </tr>
          </thead>
          <tbody>
            {visible.length === 0 ? <tr><td colSpan={4} className="px-3 py-8 text-center text-[var(--text-muted)]">{loading ? text(language, '正在读取邮箱池…', 'Loading mailbox pool…') : text(language, '没有匹配的可用邮箱', 'No available mailboxes match')}</td></tr> : visible.map((item) => {
              const key = mailboxSelectionKey(item)
              return <tr key={key} className="border-b border-[var(--border)]/60 hover:bg-[var(--bg-hover)]"><td className="px-3 py-2.5"><input type="checkbox" checked={selected.has(key)} disabled={disabled} onChange={() => toggle(item)} aria-label={item.email} /></td><td className="px-3 py-2.5 font-medium text-[var(--text-primary)]">{item.email}</td><td className="px-3 py-2.5"><Badge variant="secondary">{item.source === 'icloud' ? 'iCloud' : item.source === 'generic_api' ? text(language, '通用 API', 'Generic API') : 'Outlook'}</Badge></td><td className="px-3 py-2.5 font-mono text-[10px] text-[var(--text-muted)]">{formatTime(item.imported_at)}</td></tr>
            })}
          </tbody>
        </table>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[var(--text-muted)]"><span>{text(language, `当前显示 ${visible.length} 个可用邮箱`, `${visible.length} available mailboxes shown`)}</span><Button type="button" variant="outline" size="sm" disabled={disabled || visible.length === 0} onClick={toggleVisible}>{allVisibleSelected ? text(language, '取消当前结果', 'Deselect filtered') : text(language, '选择当前结果', 'Select filtered')}</Button></div>
    </div>
  )
}

function AccountSelector({ selected, onSelectedChange, disabled, language, enhanced = false, showUpiWorkflow = false, showOaiChainAudit = false, allowCodexFollowup = false, allowSubscriptionCancel = false, selectable = true, showSort = false, defaultSortBy = 'created_at', activityModule, codexFollowup = {} }: {
  selected: Set<string>
  onSelectedChange: (next: Set<string>) => void
  disabled: boolean
  language: string
  enhanced?: boolean
  showUpiWorkflow?: boolean
  showOaiChainAudit?: boolean
  allowCodexFollowup?: boolean
  allowSubscriptionCancel?: boolean
  selectable?: boolean
  showSort?: boolean
  defaultSortBy?: 'created_at' | 'recent_activity' | 'recent_plus'
  activityModule?: WorkbenchKey
  codexFollowup?: Record<string, any>
}) {
  const [items, setItems] = useState<any[]>([])
  const [total, setTotal] = useState(0)
  const [summary, setSummary] = useState<Record<string, number>>({})
  const [filterOptions, setFilterOptions] = useState<AccountFilterOptions>(EMPTY_ACCOUNT_FILTER_OPTIONS)
  const [search, setSearch] = useState('')
  const [planFilter, setPlanFilter] = useState('')
  const [validityFilter, setValidityFilter] = useState('')
  const [workflowStatusFilter, setWorkflowStatusFilter] = useState('')
  const [oaiChainStatusFilter, setOaiChainStatusFilter] = useState('')
  const [codexStatusFilter, setCodexStatusFilter] = useState('')
  const [sortBy, setSortBy] = useState<'created_at' | 'recent_activity' | 'recent_plus'>(defaultSortBy)
  const [loading, setLoading] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [codexRunning, setCodexRunning] = useState(false)
  const [oaiChainRunning, setOaiChainRunning] = useState(false)
  const [accountAction, setAccountAction] = useState('')
  const [copyingAccessTokens, setCopyingAccessTokens] = useState(false)
  const [verifyingSubscriptions, setVerifyingSubscriptions] = useState(false)
  const [gcashEligibilityRunning, setGcashEligibilityRunning] = useState(false)
  const [subscriptionResults, setSubscriptionResults] = useState<Record<string, Record<string, any>>>({})
  const [cancellingSubscriptionId, setCancellingSubscriptionId] = useState('')
  const [exportFormat, setExportFormat] = useState<'cpa' | 'sub2api'>('cpa')
  const [exporting, setExporting] = useState<'' | 'selected' | 'filtered'>('')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [error, setError] = useState('')
  const [actionMessage, setActionMessage] = useState('')
  const codexStatusCacheRef = useRef(new Map<string, string>())
  const codexExportableCacheRef = useRef(new Map<string, boolean>())

  const load = useCallback(async ({ quiet = false }: { quiet?: boolean } = {}) => {
    if (!quiet) {
      setLoading(true)
      setError('')
    }
    try {
      const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) })
      if (!quiet) params.set('include_filter_options', 'true')
      if (search.trim()) params.set('search', search.trim())
      if (planFilter) params.set('plan', planFilter)
      if (validityFilter) params.set('validity_status', validityFilter)
      if (showUpiWorkflow && workflowStatusFilter) params.set('workflow_status', workflowStatusFilter)
      if (showOaiChainAudit && oaiChainStatusFilter) params.set('oai_chain_status', oaiChainStatusFilter)
      if (allowCodexFollowup && codexStatusFilter) params.set('codex_status', codexStatusFilter)
      params.set('sort_by', sortBy)
      if (activityModule) params.set('activity_module', activityModule)
      const response = await apiFetch(`/workbenches/accounts?${params}`)
      const nextItems = normalizeList(response)
      nextItems.forEach((item: any) => {
        const id = String(item?.id || '')
        if (id) {
          codexStatusCacheRef.current.set(id, getCodexFollowupStatus(item?.latest_codex?.status).value)
          codexExportableCacheRef.current.set(id, Boolean(item?.latest_codex?.exportable))
        }
      })
      setItems(nextItems)
      setTotal(Number(response?.total || nextItems.length))
      setSummary(response?.summary && typeof response.summary === 'object' ? response.summary : {})
      if (response?.filter_options) {
        setFilterOptions(normalizeAccountFilterOptions(response.filter_options))
      }
    } catch (caught) {
      if (!quiet) {
        setError(caught instanceof Error ? caught.message : String(caught))
        setItems([])
        setSummary({})
      }
    } finally {
      if (!quiet) setLoading(false)
    }
  }, [activityModule, allowCodexFollowup, codexStatusFilter, oaiChainStatusFilter, page, pageSize, planFilter, search, showOaiChainAudit, showUpiWorkflow, sortBy, validityFilter, workflowStatusFilter])

  useEffect(() => {
    const timer = window.setTimeout(load, 250)
    return () => window.clearTimeout(timer)
  }, [load])

  useEffect(() => {
    setPage(1)
  }, [search, planFilter, validityFilter, workflowStatusFilter, oaiChainStatusFilter, codexStatusFilter, sortBy])

  const hasActiveDirectoryCodex = allowCodexFollowup && items.some((item) => ['queued', 'running'].includes(getCodexFollowupStatus(item?.latest_codex?.status).value))
  const hasActiveDirectoryOai = showOaiChainAudit && items.some((item) => ['queued', 'claimed', 'running'].includes(String(item?.oai_chain_audit?.task_status || '').trim().toLowerCase()))

  useEffect(() => {
    if (!hasActiveDirectoryCodex && !hasActiveDirectoryOai) return undefined
    const timer = window.setInterval(() => { void load({ quiet: true }) }, 2500)
    return () => window.clearInterval(timer)
  }, [hasActiveDirectoryCodex, hasActiveDirectoryOai, load])

  useEffect(() => {
    if (!showOaiChainAudit || hasActiveDirectoryOai) return undefined
    const timer = window.setInterval(() => { void load({ quiet: true }) }, 10000)
    return () => window.clearInterval(timer)
  }, [hasActiveDirectoryOai, load, showOaiChainAudit])

  const totalPages = Math.max(1, Math.ceil(total / pageSize))
  const visibleItems = items
  useEffect(() => {
    setPage((current) => Math.min(current, totalPages))
  }, [totalPages])

  const visibleIds = visibleItems.map((item) => String(item.id))
  const allVisibleSelected = visibleIds.length > 0 && visibleIds.every((id) => selected.has(id))
  const visibleSelectedCount = visibleIds.filter((id) => selected.has(id)).length
  const hiddenSelectedCount = Math.max(0, selected.size - visibleSelectedCount)
  const selectedFailedIds = Array.from(selected)
    .filter((id) => ['failed', 'cancelled', 'interrupted'].includes(codexStatusCacheRef.current.get(id) || ''))
    .map(Number)
    .filter(Number.isFinite)
  const selectedSucceededCount = Array.from(selected)
    .filter((id) => codexStatusCacheRef.current.get(id) === 'succeeded' && codexExportableCacheRef.current.get(id))
    .length

  const toggle = (id: string) => {
    const next = new Set(selected)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    onSelectedChange(next)
  }

  const toggleAll = () => {
    const next = new Set(selected)
    if (allVisibleSelected) visibleIds.forEach((id) => next.delete(id))
    else visibleIds.forEach((id) => next.add(id))
    onSelectedChange(next)
  }

  const clearAllSelected = () => onSelectedChange(new Set())

  const copySelectedAccessTokens = async () => {
    const ids = Array.from(selected).map(Number).filter(Number.isFinite)
    if (ids.length === 0) return
    setCopyingAccessTokens(true)
    setActionMessage('')
    try {
      const { blob } = await apiDownload('/accounts/export/tokens', {
        method: 'POST',
        body: JSON.stringify({ platform: 'chatgpt', ids, select_all: false }),
      })
      const tokens = (await blob.text()).split(/\r?\n/).map((token) => token.trim()).filter(Boolean)
      if (tokens.length === 0) throw new Error(text(language, '选中账号没有可复制的 Access Token', 'No Access Token is available for the selected accounts.'))
      await writeClipboard(tokens.join('\n'))
      setActionMessage(text(language, `已复制 ${tokens.length} 个账号的 AT`, `Copied AT for ${tokens.length} accounts.`))
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setCopyingAccessTokens(false)
    }
  }

  const verifySelectedSubscriptions = async () => {
    const ids = Array.from(selected).map(Number).filter(Number.isFinite)
    if (ids.length === 0) return
    setVerifyingSubscriptions(true)
    setActionMessage('')
    setSubscriptionResults((current) => {
      const next = { ...current }
      ids.forEach((id) => { next[String(id)] = { checking: true } })
      return next
    })
    try {
      const response = await fetch(`${API_BASE}/accounts/refresh-plan/stream?platform=chatgpt`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(getAuthToken() ? { Authorization: `Bearer ${getAuthToken()}` } : {}),
        },
        body: JSON.stringify({ ids }),
      })
      if (!response.ok) throw new Error(await response.text())
      if (!response.body) throw new Error(text(language, '订阅验证进度流不可用', 'The subscription verification progress stream is unavailable.'))
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      let finalResult: Record<string, any> = {}
      const consume = (line: string) => {
        if (!line.trim()) return
        const event = JSON.parse(line) as Record<string, any>
        if (event.type === 'progress' && event.item && typeof event.item === 'object') {
          const id = String(event.item.account_id || '')
          if (id) {
            const progressItem = event.item
            setSubscriptionResults((current) => ({ ...current, [id]: progressItem }))
            setItems((current) => {
              if (progressItem.deleted) return current.filter((account) => String(account?.id || '') !== id)
              return current.map((account) => String(account?.id || '') === id
                ? {
                    ...account,
                    lifecycle_status: progressItem.lifecycle_status ?? account.lifecycle_status,
                    validity_status: progressItem.validity_status ?? account.validity_status,
                    plan_state: progressItem.plan_state ?? account.plan_state,
                    plan_name: progressItem.plan_name ?? account.plan_name,
                    display_status: progressItem.display_status ?? account.display_status,
                    checked_at: progressItem.checked_at ?? account.checked_at,
                    subscription_check: progressItem.subscription_check ?? account.subscription_check,
                  }
                : account)
            })
            if (progressItem.deleted) setTotal((current) => Math.max(0, current - 1))
          }
        } else if (event.type === 'completed' && event.result && typeof event.result === 'object') {
          finalResult = event.result
        }
      }
      while (true) {
        const { done, value } = await reader.read()
        buffer += decoder.decode(value || new Uint8Array(), { stream: !done })
        const lines = buffer.split('\n')
        buffer = lines.pop() || ''
        lines.forEach(consume)
        if (done) break
      }
      consume(buffer)
      const finalItems = Array.isArray(finalResult.items) ? finalResult.items : []
      if (finalItems.length > 0) {
        setSubscriptionResults((current) => {
          const next = { ...current }
          finalItems.forEach((result: any) => {
            const id = String(result?.account_id || '')
            if (id) next[id] = result
          })
          return next
        })
      }
      const success = Number(finalResult.success ?? finalResult.updated ?? 0)
      const failed = Number(finalResult.failed ?? Math.max(0, ids.length - success))
      const unauthorized = Number(finalResult.unauthorized ?? 0)
      setActionMessage(text(
        language,
        `订阅验证完成：成功 ${success}/${ids.length}${failed ? `，失败 ${failed}` : ''}${unauthorized ? `，401 ${unauthorized}` : ''}`,
        `Subscription verification finished: ${success}/${ids.length} succeeded${failed ? `, ${failed} failed` : ''}${unauthorized ? `, ${unauthorized} unauthorized` : ''}`,
      ))
      await load()
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : String(caught)
      setSubscriptionResults((current) => {
        const next = { ...current }
        ids.forEach((id) => {
          if (next[String(id)]?.checking) next[String(id)] = { ok: false, error: message }
        })
        return next
      })
      setActionMessage(message)
    } finally {
      setVerifyingSubscriptions(false)
    }
  }

  const verifyAccountSubscription = async (item: any) => {
    const id = Number(item?.id || 0)
    if (!id) return
    const actionKey = `verify-${id}`
    setAccountAction(actionKey)
    setActionMessage('')
    setSubscriptionResults((current) => ({ ...current, [String(id)]: { checking: true } }))
    try {
      const response = await apiFetch(`/workbenches/accounts/${id}/subscription/verify`, { method: 'POST' })
      const plan = String(response?.plan || response?.plan_name || 'unknown').trim().toLowerCase()
      setSubscriptionResults((current) => ({ ...current, [String(id)]: { ...response, account_id: id, ok: true, plan } }))
      setItems((current) => current.map((account) => Number(account?.id || 0) === id
        ? {
            ...account,
            validity_status: 'valid',
            plan_state: plan === 'plus' ? 'subscribed' : plan,
            plan_name: plan === 'plus' ? 'Plus' : plan === 'free' ? 'Free' : response?.plan_name || account.plan_name,
            checked_at: response?.checked_at || account.checked_at,
          }
        : account))
      setActionMessage(text(language, `${item?.email || id} 验证结果：${plan === 'plus' ? 'Plus' : plan === 'free' ? 'Free' : plan}`, `${item?.email || id} verified as ${plan}.`))
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : String(caught)
      const unauthorized = /(?:401|unauthorized|access token.*(?:invalid|expired)|token.*(?:失效|过期))/i.test(message)
      setSubscriptionResults((current) => ({
        ...current,
        [String(id)]: { ok: false, error: message, error_code: unauthorized ? 'unauthorized' : 'subscription_verify_failed', checked_at: new Date().toISOString() },
      }))
      if (unauthorized) {
        setItems((current) => current.map((account) => Number(account?.id || 0) === id
          ? { ...account, validity_status: 'invalid', lifecycle_status: 'invalid', display_status: 'invalid' }
          : account))
      }
      setActionMessage(message)
    } finally {
      setAccountAction('')
      await load()
    }
  }

  const checkSelectedGcashEligibility = async () => {
    const ids = Array.from(selected).map(Number).filter((id) => Number.isFinite(id) && id > 0)
    if (ids.length === 0) return
    setGcashEligibilityRunning(true)
    setActionMessage(text(language, `正在处理 ${ids.length} 个账号：已明确资格的会自动跳过…`, `Processing ${ids.length} account(s); already-confirmed results will be skipped…`))
    const apply = (payload: any) => {
      const byId = new Map((Array.isArray(payload?.items) ? payload.items : []).map((item: any) => [Number(item.account_id), item]))
      setItems((current) => current.map((account) => {
        const state = byId.get(Number(account?.id || 0))
        return state ? { ...account, gcash_eligibility: state } : account
      }))
      return Number(payload?.pending || 0)
    }
    try {
      const initial = await apiFetch('/workbenches/accounts/gcash-eligibility', {
        method: 'POST',
        body: JSON.stringify({ ids }),
      })
      let pending = apply(initial)
      const skipped = Number(initial?.cached || 0)
      const queued = Number(initial?.scheduled || 0)
      for (let attempt = 0; pending > 0 && attempt < 120; attempt += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, 3000))
        const params = new URLSearchParams()
        ids.forEach((id) => params.append('ids', String(id)))
        pending = apply(await apiFetch(`/workbenches/accounts/gcash-eligibility?${params}`))
      }
      const checked = queued
      setActionMessage(text(
        language,
        `GCash 资格检测完成：检测 ${checked} 个，跳过已确认 ${skipped} 个`,
        `GCash eligibility check completed: checked ${checked}, skipped ${skipped} already-confirmed account(s).`,
      ))
      await load({ quiet: true })
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setGcashEligibilityRunning(false)
    }
  }

  const refreshPlans = async () => {
    const ids = (selected.size ? Array.from(selected) : visibleIds).map(Number).filter(Number.isFinite)
    if (ids.length === 0) return
    setRefreshing(true)
    setActionMessage('')
    try {
      const response = await apiFetch('/accounts/refresh-plan?platform=chatgpt', {
        method: 'POST',
        body: JSON.stringify({ ids }),
      })
      const success = Number(response?.success ?? response?.updated ?? 0)
      const failed = Number(response?.failed ?? Math.max(0, ids.length - success))
      const unauthorized = Number(response?.unauthorized ?? 0)
      const refreshedItems = Array.isArray(response?.items) ? response.items : []
      const plans = response?.plans && typeof response.plans === 'object' ? response.plans : {}
      if (refreshedItems.length > 0) {
        setSubscriptionResults((current) => {
          const next = { ...current }
          refreshedItems.forEach((item: any) => {
            const accountId = String(item?.account_id || '')
            if (accountId) next[accountId] = item
          })
          return next
        })
        setItems((current) => refreshedItems.reduce((accounts: any[], item: any) => {
          const accountId = String(item?.account_id || '')
          return accounts.map((account) => String(account?.id || '') === accountId
            ? { ...account, validity_status: item.validity_status ?? account.validity_status, plan_state: item.plan_state ?? account.plan_state, plan_name: item.plan_name ?? account.plan_name, checked_at: item.checked_at ?? account.checked_at, subscription_check: item.subscription_check ?? account.subscription_check }
            : account)
        }, current))
      }
      setActionMessage(text(
        language,
        `套餐刷新完成：Free ${Number(plans.free || 0)}，Plus ${Number(plans.plus || 0)}，Team ${Number(plans.team || 0)}${unauthorized ? `，AT 失效 ${unauthorized}` : ''}${failed && failed !== unauthorized ? `，其他失败 ${Math.max(0, failed - unauthorized)}` : ''}`,
        `Plan refresh finished: Free ${Number(plans.free || 0)}, Plus ${Number(plans.plus || 0)}, Team ${Number(plans.team || 0)}${unauthorized ? `, ${unauthorized} AT invalid` : ''}${failed && failed !== unauthorized ? `, ${Math.max(0, failed - unauthorized)} other failures` : ''}`,
      ))
      await load()
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setRefreshing(false)
    }
  }

  const cancelSubscription = async (item: any) => {
    const id = String(item?.id || '')
    if (!id) return
    const accountLabel = String(item?.email || id)
    const confirmed = window.confirm(text(
      language,
      `确认取消 ${accountLabel} 的自动续订？账号会保留 Plus 到当前有效期结束。`,
      `Cancel auto-renewal for ${accountLabel}? Plus remains active until the current period ends.`,
    ))
    if (!confirmed) return
    setCancellingSubscriptionId(id)
    setActionMessage('')
    try {
      const response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(id)}/subscription/cancel`, {
        method: 'POST',
      })
      setActionMessage(response?.already_cancelled
        ? text(language, `${accountLabel} 已经处于取消续订状态。`, `${accountLabel} was already set not to renew.`)
        : text(language, `${accountLabel} 已取消续订。`, `${accountLabel} auto-renewal was cancelled.`))
      await load()
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setCancellingSubscriptionId('')
    }
  }

  const submitCodex = async (ids: number[], retryFailedOnly = false) => {
    if (ids.length === 0) {
      setActionMessage(retryFailedOnly
        ? text(language, '选中账号中没有失败、取消或中断的补跑记录。', 'No selected account has a failed, cancelled, or interrupted follow-up.')
        : text(language, '请先选择需要补跑 Codex 授权的账号。', 'Select accounts for Codex OAuth.'))
      return
    }
    setCodexRunning(true)
    setActionMessage('')
    try {
      const response = await apiFetch('/tasks/codex-oauth', {
        method: 'POST',
        body: JSON.stringify({
          platform: 'chatgpt',
          ids,
          browser_mode: String(codexFollowup.browser_mode || 'legacy_cloak'),
          cloak_headed: Boolean(codexFollowup.cloak_headed),
          bit_profile_id: String(codexFollowup.bit_profile_id || ''),
          concurrency: Math.max(1, Number(codexFollowup.concurrency || 1)),
        }),
      })
      const skippedIds = Array.isArray(response?.skipped_ids) ? response.skipped_ids.map(String) : []
      ids.filter((id) => !skippedIds.includes(String(id))).forEach((id) => {
        codexStatusCacheRef.current.set(String(id), 'queued')
        codexExportableCacheRef.current.set(String(id), false)
      })
      const reusedSuffix = response?.reused
        ? text(language, ' · 已复用正在执行的任务', ' · reused active task')
        : skippedIds.length
          ? text(language, ` · 跳过 ${skippedIds.length} 个已在队列中的账号`, ` · skipped ${skippedIds.length} already queued`)
          : ''
      setActionMessage(`${retryFailedOnly ? text(language, '失败账号重新补跑已提交', 'Failed-account retry submitted') : text(language, 'Codex 补跑任务已提交', 'Codex follow-up submitted')} · ${shortId(response?.task_id || response?.id)}${reusedSuffix}`)
      await load()
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setCodexRunning(false)
    }
  }

  const runSelectedCodex = () => submitCodex(Array.from(selected).map(Number).filter(Number.isFinite))
  const rerunSelectedFailedCodex = () => submitCodex(selectedFailedIds, true)

  const copyAccountMaterial = async (item: any, kind: 'email' | 'token' | 'line') => {
    const id = Number(item?.id || 0)
    if (!id && kind !== 'email') return
    const actionKey = `copy-${kind}-${id}`
    setAccountAction(actionKey)
    setActionMessage('')
    try {
      let value = ''
      if (kind === 'email') {
        value = String(item?.email || '')
      } else if (kind === 'line') {
        const response = await apiFetch(`/workbenches/accounts/${id}/export-line`)
        value = String(response?.line || '')
      } else {
        const account = await apiFetch(`/accounts/${id}`)
        value = getAccountPrimaryToken(account)
      }
      if (!value) throw new Error(text(language, '未找到可复制的内容', 'No copyable content found'))
      await writeClipboard(value)
      setActionMessage(text(
        language,
        kind === 'email'
          ? `已复制邮箱：${item?.email || id}`
          : kind === 'line'
            ? `已复制账号 ${item?.email || id} 的整行凭证`
            : `已复制账号 ${item?.email || id} 的 Access Token`,
        kind === 'email'
          ? `Copied email for ${item?.email || id}`
          : kind === 'line'
            ? `Copied full credential row for ${item?.email || id}`
            : `Copied Access Token for ${item?.email || id}`,
      ))
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setAccountAction('')
    }
  }

  const monitorOaiChainAudit = async (taskId: string, expectedTotal: number) => {
    for (let attempt = 0; attempt < 600; attempt += 1) {
      const task = await apiFetch(`/tasks/${encodeURIComponent(taskId)}`)
      const terminal = Boolean(task?.terminal) || ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(String(task?.status || '').toLowerCase())
      const progress = task?.progress_detail || {}
      const completed = Number(progress.current || 0)
      const totalCount = Number(progress.total || 0) || expectedTotal
      if (!terminal) {
        setActionMessage(text(language, `试用 / 链接检测中：${completed}/${totalCount}`, `Auditing trial / link format: ${completed}/${totalCount}`))
        if (attempt % 2 === 0) await load({ quiet: true })
        await new Promise((resolve) => window.setTimeout(resolve, 1000))
        continue
      }

      const data = task?.data || task?.result?.data || {}
      const resultItems = Array.isArray(data?.items) ? data.items : []
      const counts = resultItems.reduce((current: Record<string, number>, item: any) => {
        const status = getOaiChainStatus(item?.status).value
        current[status] = Number(current[status] || 0) + 1
        return current
      }, {})
      const failedTask = String(task?.status || '').toLowerCase() !== 'succeeded'
      setActionMessage(failedTask
        ? text(language, `试用 / 链接检测任务结束：${task?.error || task?.status || 'failed'}`, `Trial / link audit ended: ${task?.error || task?.status || 'failed'}`)
        : text(language, `试用 / 链接检测完成：OAI 链 ${Number(counts.oaics || 0)}，CS 链 ${Number(counts.cs || 0)}，异常 ${Number(counts.error || 0)}`, `Trial / link audit finished: ${Number(counts.oaics || 0)} OAI, ${Number(counts.cs || 0)} CS, ${Number(counts.error || 0)} errors`))
      await load({ quiet: true })
      return
    }
    throw new Error(text(language, 'OAI 链检测等待超时，请稍后刷新查看结果。', 'OAI chain audit timed out; refresh later to view the result.'))
  }

  const auditOaiChain = async (accountIds: number[], actionKey = '') => {
    const ids = Array.from(new Set(accountIds.filter((id) => Number.isFinite(id) && id > 0)))
    if (ids.length === 0) return
    if (actionKey) setAccountAction(actionKey)
    else setOaiChainRunning(true)
    setActionMessage(text(language, `正在提交 ${ids.length} 个账号的 OAI 链检测…`, `Submitting OAI chain audits for ${ids.length} account(s)…`))
    try {
      const response = ids.length === 1
        ? await apiFetch(`/accounts/${encodeURIComponent(ids[0])}/oai-chain/audit?force=true`, { method: 'POST' })
        : await apiFetch('/accounts/oai-chain/audit', {
          method: 'POST',
          body: JSON.stringify({ ids, force: true, billing_country: 'DE' }),
        })
      const task = response?.task || null
      const taskId = String(task?.task_id || task?.id || '')
      const queuedCount = Array.isArray(response?.queued_ids) ? response.queued_ids.length : 0
      const skippedCount = Array.isArray(response?.skipped_ids) ? response.skipped_ids.length : 0
      await load({ quiet: true })
      if (!taskId) {
        setActionMessage(text(language, `OAI 链检测未新增任务：${skippedCount} 个账号被跳过。`, `No OAI chain audit was queued; ${skippedCount} account(s) were skipped.`))
        return
      }
      setActionMessage(text(language, `OAI 链检测已提交：${queuedCount || ids.length} 个账号 · Task ${shortId(taskId)}`, `OAI chain audit submitted for ${queuedCount || ids.length} account(s) · Task ${shortId(taskId)}`))
      await monitorOaiChainAudit(taskId, Math.max(queuedCount, ids.length - skippedCount, 1))
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
      await load({ quiet: true })
    } finally {
      if (actionKey) setAccountAction('')
      else setOaiChainRunning(false)
    }
  }

  const exportCodexSucceeded = async (scope: 'selected' | 'filtered') => {
    if (scope === 'selected' && selectedSucceededCount === 0) {
      setActionMessage(text(language, '选中账号中没有补跑成功且凭证完整的账号。', 'No selected account has a successful follow-up with complete credentials.'))
      return
    }
    setExporting(scope)
    setActionMessage('')
    try {
      const { blob, filename } = await apiDownload('/workbenches/accounts/codex-export', {
        method: 'POST',
        body: JSON.stringify({
          format: exportFormat,
          ids: scope === 'selected' ? Array.from(selected).map(Number).filter(Number.isFinite) : [],
          select_all_filtered: scope === 'filtered',
          search: search.trim(),
          plan: planFilter,
          validity_status: validityFilter,
          codex_status: 'succeeded',
        }),
      })
      triggerBrowserDownload(blob, filename)
      setActionMessage(scope === 'selected'
        ? text(language, `已导出选中的 ${selectedSucceededCount} 个成功账号。`, `Exported ${selectedSucceededCount} selected successful accounts.`)
        : text(language, '已导出当前筛选范围内的全部成功账号。', 'Exported all successful accounts in the current filters.'))
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setExporting('')
    }
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2">
        <div className="relative flex-1">
          <Search className="absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" />
          <input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder={text(language, '搜索邮箱或账号', 'Search email or account')}
            className="control-surface pl-9"
          />
        </div>
        <Button variant="outline" size="sm" onClick={() => { void load() }} disabled={loading} title={text(language, '刷新账号目录', 'Refresh account directory')} aria-label={text(language, '刷新账号目录', 'Refresh account directory')}>
          <RefreshCw className={cn('h-3.5 w-3.5', loading && 'animate-spin')} />
        </Button>
      </div>
      {enhanced ? (
        <div className="flex flex-wrap items-center gap-2">
          <select value={planFilter} onChange={(event) => setPlanFilter(event.target.value)} className="control-surface control-surface-compact min-w-24 flex-1">
            <option value="">{text(language, '全部套餐 / 资格', 'All plans / eligibility')}</option>
            {filterOptions.plan.map((option) => <option key={option.value} value={option.value}>{accountFilterLabel('plan', option, language)} ({option.count})</option>)}
          </select>
          <select value={validityFilter} onChange={(event) => setValidityFilter(event.target.value)} className="control-surface control-surface-compact min-w-24 flex-1">
            <option value="">{text(language, '全部 AT 有效性', 'All AT validity')}</option>
            {filterOptions.validity_status.map((option) => <option key={option.value} value={option.value}>{accountFilterLabel('validity_status', option, language)} ({option.count})</option>)}
          </select>
          {showSort ? <select value={sortBy} onChange={(event) => setSortBy(event.target.value as 'created_at' | 'recent_activity' | 'recent_plus')} className="control-surface control-surface-compact min-w-32 flex-1" aria-label={text(language, '账号排序', 'Account sorting')}>
            <option value="recent_activity">{activityModule === 'kakao' ? text(language, '最近韩国提链优先', 'Latest Kakao run first') : activityModule === 'gopay' ? text(language, '最近 GoPay 提链优先', 'Latest GoPay run first') : text(language, '最近活动优先', 'Recent activity first')}</option><option value="created_at">{text(language, '最近注册优先', 'Newest registration first')}</option><option value="recent_plus">{text(language, '最近生成 Plus 优先', 'Recently generated Plus first')}</option>
          </select> : null}
          {showUpiWorkflow ? <select value={workflowStatusFilter} onChange={(event) => setWorkflowStatusFilter(event.target.value)} className="control-surface control-surface-compact min-w-32 flex-1">
            <option value="">{text(language, '全部 UPI 进度', 'All UPI progress')}</option>
            {UPI_WORKFLOW_STATUS_OPTIONS.map((option) => <option key={option.value} value={option.value}>{text(language, option.zh, option.en)}</option>)}
          </select> : null}
          {showOaiChainAudit ? <select value={oaiChainStatusFilter} onChange={(event) => setOaiChainStatusFilter(event.target.value)} className="control-surface control-surface-compact min-w-32 flex-1">
            <option value="">{text(language, '全部链接检测状态', 'All link audit status')}</option>
            {filterOptions.oai_chain_status.map((option) => <option key={option.value} value={option.value}>{accountFilterLabel('oai_chain_status', option, language)} ({option.count})</option>)}
          </select> : null}
        </div>
      ) : null}
      {enhanced ? (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2">
          <div className="flex min-w-0 flex-1 flex-wrap gap-1.5">
            <Badge variant="secondary">{text(language, `匹配 ${total} / 总计 ${summary.total ?? total}`, `${total} matched / ${summary.total ?? total} total`)}</Badge>
            {filterOptions.plan.map((option) => <Badge key={option.value} variant={option.value === 'plus' ? 'success' : option.value === 'free:eligible' ? 'default' : 'secondary'}>{accountFilterLabel('plan', option, language)} {option.count}</Badge>)}
            {filterOptions.validity_status.map((option) => <Badge key={option.value} variant={option.value === 'valid' ? 'success' : option.value === 'invalid' && option.count ? 'danger' : 'secondary'}>{accountFilterLabel('validity_status', option, language)} {option.count}</Badge>)}
            {showOaiChainAudit ? filterOptions.oai_chain_status.map((option) => {
              const meta = getOaiChainStatus(option.value)
              return <Badge key={option.value} variant={meta.variant}>{accountFilterLabel('oai_chain_status', option, language)} {option.count}</Badge>
            }) : null}
          </div>
          <Button type="button" variant="outline" size="sm" onClick={refreshPlans} disabled={refreshing || loading}>
            <RefreshCw className={cn('mr-1.5 h-3.5 w-3.5', refreshing && 'animate-spin')} />{text(language, '刷新套餐', 'Refresh plan')}
          </Button>
          {selectable ? <Button type="button" variant="outline" size="sm" onClick={() => { void verifySelectedSubscriptions() }} disabled={verifyingSubscriptions || loading || selected.size === 0}>
            {verifyingSubscriptions ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="mr-1.5 h-3.5 w-3.5" />}{text(language, `一键验证订阅 (${selected.size})`, `Verify subscriptions (${selected.size})`)}
          </Button> : null}
          {selectable ? <Button type="button" variant="outline" size="sm" onClick={() => { void copySelectedAccessTokens() }} disabled={copyingAccessTokens || loading || selected.size === 0}>
            {copyingAccessTokens ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Copy className="mr-1.5 h-3.5 w-3.5" />}{text(language, `复制已选 AT (${selected.size})`, `Copy selected AT (${selected.size})`)}
          </Button> : null}
          {activityModule === 'gcash' ? <Button type="button" variant="outline" size="sm" onClick={() => { void checkSelectedGcashEligibility() }} disabled={gcashEligibilityRunning || loading || selected.size === 0}>
            {gcashEligibilityRunning ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="mr-1.5 h-3.5 w-3.5" />}{text(language, `GCash 资格检测(${selected.size})`, `Check GCash eligibility (${selected.size})`)}
          </Button> : null}
          {showOaiChainAudit ? <Button type="button" variant="outline" size="sm" onClick={() => { void auditOaiChain(Array.from(selected).map(Number).filter(Number.isFinite)) }} disabled={oaiChainRunning || codexRunning || selected.size === 0}>
            {oaiChainRunning ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <ScanSearch className="mr-1.5 h-3.5 w-3.5" />}{text(language, `检测选中账号 (${selected.size})`, `Audit selected accounts (${selected.size})`)}
          </Button> : null}
          {allowCodexFollowup ? <Button type="button" variant="outline" size="sm" onClick={runSelectedCodex} disabled={codexRunning || selected.size === 0}>
            {codexRunning ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <FileKey2 className="mr-1.5 h-3.5 w-3.5" />}{text(language, `选中账号补跑 Codex (${selected.size})`, `Run Codex for selected (${selected.size})`)}
          </Button> : null}
        </div>
      ) : null}
      {enhanced && allowCodexFollowup ? (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2">
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
            <span className="mr-1 text-[11px] font-medium text-[var(--text-muted)]">{text(language, '补跑状态', 'Follow-up')}</span>
            <button type="button" onClick={() => setCodexStatusFilter('')} aria-pressed={!codexStatusFilter} className={cn('rounded-md border px-2 py-1 text-[11px] font-medium transition-colors', !codexStatusFilter ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-muted)] hover:text-[var(--text-primary)]')}>
              {text(language, '全部', 'All')}
            </button>
            {filterOptions.codex_status.map((option) => (
              <button key={option.value} type="button" onClick={() => setCodexStatusFilter(option.value)} aria-pressed={codexStatusFilter === option.value} className={cn('rounded-md border px-2 py-1 text-[11px] font-medium transition-colors', codexStatusFilter === option.value ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-muted)] hover:text-[var(--text-primary)]')}>
                {accountFilterLabel('codex_status', option, language)} {option.count}
              </button>
            ))}
            <Badge variant="success">{text(language, `可导出 ${summary.codex_exportable ?? 0}`, `Exportable ${summary.codex_exportable ?? 0}`)}</Badge>
            {Number(summary.codex_incomplete || 0) > 0 ? <Badge variant="warning">{text(language, `凭证不完整 ${summary.codex_incomplete}`, `Incomplete ${summary.codex_incomplete}`)}</Badge> : null}
          </div>
          <Button type="button" variant="outline" size="sm" onClick={rerunSelectedFailedCodex} disabled={codexRunning || selectedFailedIds.length === 0}>
            <RotateCcw className="mr-1.5 h-3.5 w-3.5" />{text(language, `重跑选中失败 ${selectedFailedIds.length}`, `Retry selected failures ${selectedFailedIds.length}`)}
          </Button>
          <select value={exportFormat} onChange={(event) => setExportFormat(event.target.value as 'cpa' | 'sub2api')} className="control-surface control-surface-compact w-auto min-w-24" aria-label={text(language, '成功账号导出格式', 'Successful account export format')}>
            <option value="cpa">CPA</option><option value="sub2api">Sub2Api</option>
          </select>
          <Button type="button" variant="outline" size="sm" onClick={() => exportCodexSucceeded('selected')} disabled={Boolean(exporting) || selectedSucceededCount === 0}>
            {exporting === 'selected' ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Download className="mr-1.5 h-3.5 w-3.5" />}{text(language, `导出选中可用 ${selectedSucceededCount}`, `Export selected ready ${selectedSucceededCount}`)}
          </Button>
          <Button type="button" variant="outline" size="sm" onClick={() => exportCodexSucceeded('filtered')} disabled={Boolean(exporting)}>
            {exporting === 'filtered' ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Download className="mr-1.5 h-3.5 w-3.5" />}{text(language, '导出全部筛选可用', 'Export all filtered ready')}
          </Button>
        </div>
      ) : null}
      {actionMessage ? <div className="text-[11px] text-[var(--text-secondary)]">{actionMessage}</div> : null}
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-muted)]">
        {selectable ? <Button type="button" variant="outline" size="sm" onClick={toggleAll} disabled={disabled || visibleItems.length === 0}>
          {allVisibleSelected ? <Check className="mr-1.5 h-3.5 w-3.5" /> : null}
          {allVisibleSelected ? text(language, '取消当前页', 'Clear page') : text(language, '选择当前页', 'Select page')}
        </Button> : <span>{text(language, '账号目录只读', 'Read-only account directory')}</span>}
        <div className="flex flex-wrap items-center justify-end gap-2">
          {enhanced && selectable ? (
            <span className="text-right">{text(language, `已选总数 ${selected.size} · 当前可见已选 ${visibleSelectedCount}/${items.length} · 隐藏已选 ${hiddenSelectedCount}`, `${selected.size} selected · ${visibleSelectedCount}/${items.length} visible selected · ${hiddenSelectedCount} selected hidden`)}</span>
          ) : <span>{selectable ? text(language, `已选 ${selected.size} / 共 ${total}`, `${selected.size} selected / ${total} total`) : text(language, `共 ${total}`, `${total} total`)}</span>}
          {selectable && selected.size > 0 ? <button type="button" onClick={clearAllSelected} disabled={disabled} className="inline-flex items-center gap-1 text-red-500 hover:text-red-400"><X className="h-3 w-3" />{text(language, '清空全部已选', 'Clear all selected')}</button> : null}
        </div>
      </div>
      {enhanced && hiddenSelectedCount > 0 ? <div className="rounded-md border border-amber-500/20 bg-amber-500/10 px-3 py-2 text-[10px] text-amber-500">{text(language, `当前筛选隐藏了 ${hiddenSelectedCount} 个已选账号，启动时仍会一起运行。`, `${hiddenSelectedCount} selected accounts are hidden by filters and will still run when started.`)}</div> : null}
      <div className="max-h-[520px] overflow-y-auto rounded-lg border border-[var(--border)]">
        {error ? (
          <div className={cn('p-4 text-red-500', enhanced ? 'text-sm' : 'text-xs')}>{error}</div>
        ) : items.length === 0 ? (
          <div className={cn('flex min-h-32 items-center justify-center text-[var(--text-muted)]', enhanced ? 'text-sm' : 'text-xs')}>
            {loading ? text(language, '载入账号…', 'Loading accounts…') : text(language, '没有匹配账号', 'No matching accounts')}
          </div>
        ) : (
          <table className={cn('w-full', enhanced ? showOaiChainAudit && allowCodexFollowup ? 'min-w-[1600px] text-sm' : showOaiChainAudit ? 'min-w-[1320px] text-sm' : allowCodexFollowup ? 'min-w-[1360px] text-sm' : allowSubscriptionCancel ? 'min-w-[1240px] text-sm' : 'min-w-[1100px] text-sm' : 'text-xs')}>
            <thead className="sticky top-0 z-10 bg-[var(--bg-pane)]">
              <tr className="border-b border-[var(--border)]">
                <th className="w-9 px-3 py-2 text-left">
                  {selectable ? <input ref={(input) => { if (input) input.indeterminate = visibleSelectedCount > 0 && !allVisibleSelected }} type="checkbox" checked={allVisibleSelected} disabled={disabled || visibleItems.length === 0} onChange={toggleAll} className="checkbox-accent h-4 w-4" aria-label={allVisibleSelected ? text(language, '取消选择当前页账号', 'Clear current page accounts') : text(language, '选择当前页账号', 'Select current page accounts')} /> : null}
                </th>
                <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '账号', 'Account')}</th>
                {enhanced ? <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '套餐', 'Plan')}</th> : null}
                {enhanced ? <th className="min-w-32 px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '订阅验证', 'Subscription check')}</th> : null}
                {enhanced ? <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '有效性', 'Validity')}</th> : null}
                <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '状态', 'Status')}</th>
                {showOaiChainAudit ? <th className="min-w-52 px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '试用 / 链接检测', 'Trial / link audit')}</th> : null}
                {allowCodexFollowup ? <th className="min-w-56 px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, 'Codex 补跑', 'Codex follow-up')}</th> : null}
                {showUpiWorkflow ? <th className="min-w-52 px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '最近 UPI 自动化', 'Latest UPI workflow')}</th> : null}
                <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{enhanced ? text(language, '汇总', 'Summary') : 'Token'}</th>
                {enhanced && selectable ? <th className="sticky right-0 min-w-20 bg-[var(--bg-pane)] px-3 py-2 text-right font-medium text-[var(--text-muted)]">{text(language, '操作', 'Actions')}</th> : null}
                {allowSubscriptionCancel ? <th className="min-w-40 px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '订阅操作', 'Subscription action')}</th> : null}
              </tr>
            </thead>
            <tbody>
              {visibleItems.map((item) => {
                const id = String(item.id)
                const persistedSubscriptionResult = item.subscription_check && typeof item.subscription_check === 'object'
                  ? { ...item.subscription_check, ok: item.subscription_check.ok ?? item.subscription_check.status === 'succeeded' }
                  : {}
                const subscriptionResult = subscriptionResults[id] || persistedSubscriptionResult
                const subscriptionErrorCode = String(subscriptionResult.error_code || subscriptionResult.subscription_check?.error_code || '').trim().toLowerCase()
                const subscriptionAtInvalid = subscriptionErrorCode === 'unauthorized' || item.validity_status === 'invalid'
                const subscriptionSucceeded = subscriptionResult.ok === true || subscriptionResult.status === 'succeeded'
                const trialEligibility = item.trial_eligibility && typeof item.trial_eligibility === 'object' ? item.trial_eligibility : {}
                const trialEligible = subscriptionResult.trial_eligible === true || trialEligibility.eligible === true
                const subscriptionPlanRaw = String(subscriptionResult.plan || item.plan_name || item.plan_state || '').trim().toLowerCase()
                const subscriptionPlanLabel = subscriptionPlanRaw === 'plus' || subscriptionPlanRaw === 'subscribed'
                  ? 'Plus'
                  : ['team', 'business', 'enterprise'].includes(subscriptionPlanRaw)
                    ? 'Team'
                    : subscriptionPlanRaw === 'free' || subscriptionPlanRaw === 'trial'
                      ? subscriptionSucceeded
                        ? trialEligible
                          ? text(language, 'Free（有试用）', 'Free (trial)')
                          : text(language, 'Free（无试用）', 'Free (not trial eligible)')
                        : 'Free'
                      : String(subscriptionResult.plan || item.plan_name || item.plan_state || 'unknown')
                const accountPlanLabel = String(item.plan_state || '').toLowerCase() === 'subscribed' || String(item.plan_name || '').toLowerCase() === 'plus'
                  ? 'Plus'
                  : trialEligible && (String(item.plan_state || '').toLowerCase() === 'free' || String(item.plan_name || '').toLowerCase() === 'free')
                    ? text(language, 'Free（有试用）', 'Free (trial)')
                    : subscriptionSucceeded && (String(item.plan_state || '').toLowerCase() === 'free' || String(item.plan_name || '').toLowerCase() === 'free')
                      ? text(language, 'Free（无试用）', 'Free (not trial eligible)')
                      : String(item.plan_state || 'Unknown')
                const latestWorkflow = item.latest_workflow && typeof item.latest_workflow === 'object' ? item.latest_workflow : {}
                const workflowStatus = getUpiWorkflowStatus(latestWorkflow.status)
                const workflowLabel = latestWorkflow.label || text(language, workflowStatus.zh, workflowStatus.en)
                const workflowMessage = latestWorkflow.message || getUpiWorkflowFallbackMessage(workflowStatus.value, language)
                const latestCodex = item.latest_codex && typeof item.latest_codex === 'object' ? item.latest_codex : {}
                const codexStatus = getCodexFollowupStatus(latestCodex.status)
                const codexMessage = String(latestCodex.error || latestCodex.message || '')
                const codexUpdatedAt = latestCodex.finished_at || latestCodex.updated_at || latestCodex.started_at || latestCodex.queued_at
                const accountCodexActive = ['queued', 'running'].includes(codexStatus.value)
                const accountCodexRetry = ['failed', 'cancelled', 'interrupted'].includes(codexStatus.value)
                const oaiChainAudit = item.oai_chain_audit && typeof item.oai_chain_audit === 'object' ? item.oai_chain_audit : {}
                const oaiChainStatus = getOaiChainStatus(oaiChainAudit.status)
                const oaiChainTaskStatus = String(oaiChainAudit.task_status || '').trim().toLowerCase()
                const accountOaiChainActive = ['queued', 'claimed', 'running'].includes(oaiChainTaskStatus)
                const oaiChainCompleted = Boolean(oaiChainAudit.checked_at)
                  && ['oaics', 'cs'].includes(oaiChainStatus.value)
                  && !accountOaiChainActive
                const oaiTrialChecked = oaiChainCompleted
                  && Number(oaiChainAudit.trial_http || 0) === 200
                  && typeof oaiChainAudit.trial_eligible === 'boolean'
                const subscriptionTrialChecked = subscriptionSucceeded
                  && typeof subscriptionResult.trial_eligible === 'boolean'
                const persistedTrialChecked = Boolean(trialEligibility.checked_at)
                  && typeof trialEligibility.eligible === 'boolean'
                const displayedTrialChecked = subscriptionTrialChecked || persistedTrialChecked || oaiTrialChecked
                const displayedTrialEligible = subscriptionTrialChecked
                  ? subscriptionResult.trial_eligible
                  : persistedTrialChecked
                    ? trialEligibility.eligible
                    : oaiChainAudit.trial_eligible
                const oaiPaymentMethods = Array.isArray(oaiChainAudit.payment_methods)
                  ? oaiChainAudit.payment_methods.map((method: unknown) => String(method || '').trim()).filter(Boolean)
                  : []
                const accountActionBusy = accountAction.endsWith(`-${id}`) || (codexRunning && accountCodexActive) || (oaiChainRunning && accountOaiChainActive)
                const cancellation = item.subscription_cancellation && typeof item.subscription_cancellation === 'object' ? item.subscription_cancellation : {}
                const subscriptionCancelled = cancellation.status === 'cancelled' || cancellation.will_renew === false
                const workbenchFailures = item.link_workbench_failures && typeof item.link_workbench_failures === 'object' ? item.link_workbench_failures : {}
                const moduleFailure = activityModule ? workbenchFailures[activityModule] : null
                const upiPool = item.upi_pool && typeof item.upi_pool === 'object' ? item.upi_pool : {}
                const gcashEligibility = item.gcash_eligibility && typeof item.gcash_eligibility === 'object' ? item.gcash_eligibility : {}
                const gcashEligibilityState = String(gcashEligibility.status || '').trim().toLowerCase()
                const gcashEligibilityRiskBlocked = String(gcashEligibility.reason || '').trim() === 'gcash_checkout_unusual_activity'
                const gcashEligibilityLabel = gcashEligibilityState === 'eligible'
                  ? text(language, 'GCash 有资格', 'GCash eligible')
                  : gcashEligibilityState === 'ineligible'
                    ? text(language, 'GCash 无资格', 'GCash not eligible')
                    : gcashEligibilityState === 'checking'
                      ? text(language, 'GCash 检测中', 'GCash checking')
                      : gcashEligibilityState === 'unknown'
                        ? text(language, 'GCash 未确认', 'GCash unknown')
                        : ''
                const gcashEligibilityBadgeLabel = gcashEligibilityRiskBlocked
                  ? text(language, 'GCash 未确认（风控拦截）', 'GCash unconfirmed (risk blocked)')
                  : gcashEligibilityLabel
                const gcashEligibilityVariant = gcashEligibilityState === 'eligible'
                  ? 'success'
                  : gcashEligibilityState === 'ineligible'
                    ? 'danger'
                    : gcashEligibilityState === 'checking'
                      ? 'warning'
                      : gcashEligibilityRiskBlocked
                        ? 'warning'
                        : 'secondary'
                const upiPoolUnavailable = activityModule === 'upi' && upiPool.selectable === false
                const selectionBlocked = activityModule === 'upi' ? upiPoolUnavailable : Boolean(moduleFailure?.retry_blocked)
                const upiPoolLabel = ({
                  in_use: text(language, '运行中', 'In use'),
                  holding_link: text(language, '链接有效', 'Link active'),
                  reconciling: text(language, '支付核对中', 'Reconciling'),
                  completed: text(language, '已完成', 'Completed'),
                  blocked: text(language, '不可用', 'Blocked'),
                } as Record<string, string>)[String(upiPool.status || '')]
                const upiPoolReason = ({
                  active_run_item: text(language, '账号正在其他 UPI 任务中', 'Account is active in another UPI run'),
                  link_still_active: text(language, '当前支付链接仍在有效期内', 'The current payment link is still active'),
                  payment_closed_link_still_active: text(language, '支付任务已关闭，等待当前链接失效', 'Payment closed; waiting for the current link to expire'),
                  payment_task_active: text(language, '远端支付任务仍在处理', 'The remote payment task is still active'),
                  payment_result_unknown: text(language, '支付结果待核对', 'Payment result requires reconciliation'),
                  payment_failure_not_terminal: text(language, '支付失败尚未得到远端终态确认', 'Payment failure is not terminal yet'),
                  payment_succeeded_plus_unconfirmed: text(language, '支付已完成，等待确认 Plus', 'Payment completed; Plus confirmation is pending'),
                  plus_confirmation_required: text(language, '需要继续核对 Plus 状态', 'Plus status requires reconciliation'),
                  plus_confirmed: text(language, '账号已确认升级', 'Account upgrade is confirmed'),
                  workflow_completed: text(language, 'UPI 流程已经完成', 'UPI workflow is completed'),
                  account_banned_401: text(language, '账号返回 HTTP 401', 'Account returned HTTP 401'),
                  account_subscribed: text(language, '账号已经订阅', 'Account is already subscribed'),
                  account_ineligible: text(language, '账号当前不可用于 UPI', 'Account is not eligible for UPI'),
                  missing_access_token: text(language, '账号缺少 Access Token', 'Account is missing an access token'),
                } as Record<string, string>)[String(upiPool.reason || '')]
                const selectionReason = activityModule === 'upi'
                  ? upiPoolReason || String(upiPool.reason || upiPool.status || '')
                  : String(moduleFailure?.error || '')
                return (
                  <tr key={id} className={cn('border-b border-[var(--border)]/50 hover:bg-[var(--bg-hover)]', selectionBlocked && 'bg-red-500/[0.035]')}>
                    <td className="px-3 py-2.5">
                      <input
                        type="checkbox"
                        checked={selected.has(id)}
                        disabled={disabled || !selectable || selectionBlocked}
                        onChange={() => toggle(id)}
                        className="checkbox-accent h-4 w-4"
                        aria-label={text(language, `选择账号 ${item.email || id}`, `Select account ${item.email || id}`)}
                      />
                    </td>
                    <td className="px-3 py-2.5">
                      <div className="max-w-[280px] truncate font-medium text-[var(--text-primary)]">{item.email || id}</div>
                      <div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">{shortId(id)}</div>
                    </td>
                    {enhanced ? <td className="px-3 py-2.5"><Badge variant={accountPlanLabel === 'Plus' ? 'success' : trialEligible ? 'default' : 'secondary'}>{accountPlanLabel}</Badge></td> : null}
                    {enhanced ? <td className="px-3 py-2.5 align-top">
                      <Badge variant={subscriptionResult.checking ? 'warning' : subscriptionAtInvalid ? 'danger' : subscriptionSucceeded ? subscriptionPlanLabel === 'Plus' || subscriptionPlanLabel === 'Team' ? 'success' : 'default' : subscriptionResult.error ? 'danger' : 'secondary'}>{subscriptionResult.checking ? text(language, '验证中', 'Checking') : subscriptionAtInvalid ? text(language, 'AT 失效', 'AT invalid') : subscriptionSucceeded ? subscriptionPlanLabel : subscriptionResult.error ? text(language, '验证失败', 'Failed') : text(language, '未验证', 'Not checked')}</Badge>
                      <div className="mt-1 flex items-center gap-1">
                        <ShieldCheck className={cn('h-3 w-3', item.two_factor_enabled ? 'text-emerald-500' : 'text-[var(--text-muted)]')} aria-hidden="true" />
                        <span className={cn('text-[10px]', item.two_factor_enabled ? 'text-emerald-500' : 'text-[var(--text-muted)]')}>
                          {item.two_factor_enabled ? text(language, '2FA 已开启', '2FA enabled') : text(language, '2FA 未开启', '2FA disabled')}
                        </span>
                      </div>
                      {subscriptionResult.checked_at ? <div className="mt-1 font-mono text-[10px] text-[var(--text-muted)]">{formatTime(subscriptionResult.checked_at)}</div> : null}
                      {subscriptionResult.error ? <div className="mt-1 max-w-56 truncate text-[10px] text-red-500" title={String(subscriptionResult.error)}>{String(subscriptionResult.error)}</div> : null}
                    </td> : null}
                    {enhanced ? <td className="px-3 py-2.5"><Badge variant={item.validity_status === 'valid' ? 'success' : item.validity_status === 'invalid' ? 'danger' : 'secondary'}>{item.validity_status || 'unknown'}</Badge></td> : null}
                    <td className="px-3 py-2.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge variant={selectionBlocked ? 'danger' : 'secondary'}>{selectionBlocked ? upiPoolLabel || text(language, '提链失败', 'Link failed') : item.display_status || item.plan_state || '-'}</Badge>
                        {activityModule === 'gcash' && gcashEligibilityBadgeLabel ? <Badge variant={gcashEligibilityVariant}>{gcashEligibilityBadgeLabel}</Badge> : null}
                      </div>
                      {selectionBlocked ? <div className="mt-1 max-w-56 truncate text-[10px] text-red-500" title={selectionReason}>{selectionReason || text(language, '当前不可选择', 'Selection disabled')}</div> : null}
                      {activityModule === 'gcash' && gcashEligibility?.reason ? <div className="mt-1 max-w-64 truncate text-[10px] text-[var(--text-muted)]" title={String(gcashEligibility.message || gcashEligibility.reason)}>{String(gcashEligibility.message || gcashEligibility.reason)}</div> : null}
                    </td>
                    {showOaiChainAudit ? (
                      <td className="px-3 py-2.5 align-top">
                        <div className="flex items-center gap-1.5">
                          <Badge variant={accountOaiChainActive ? 'warning' : oaiChainCompleted || oaiChainStatus.value === 'error' ? oaiChainStatus.variant : 'secondary'}>
                            {accountOaiChainActive
                              ? text(language, '检测中', 'Auditing')
                              : oaiChainCompleted || oaiChainStatus.value === 'error'
                                ? text(language, oaiChainStatus.zh, oaiChainStatus.en)
                                : text(language, '未检测', 'Not audited')}
                          </Badge>
                          {accountOaiChainActive ? <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" aria-label={text(language, '检测中', 'Auditing')} /> : null}
                        </div>
                        {oaiChainCompleted ? <div className="mt-1 space-y-0.5 text-[10px] text-[var(--text-secondary)]">
                          <div>{text(language, '试用', 'Trial')} · {displayedTrialChecked ? displayedTrialEligible ? text(language, '可试用', 'Eligible') : text(language, '不可试用', 'Not eligible') : text(language, '未检测', 'Not audited')}</div>
                          <div>{text(language, '链接格式', 'Link format')} · {text(language, oaiChainStatus.zh, oaiChainStatus.en)}</div>
                          {oaiPaymentMethods.length > 0 ? <div className="max-w-56 truncate" title={oaiPaymentMethods.join(', ')}>{text(language, '支付方式', 'Methods')} · {oaiPaymentMethods.join(' · ')}</div> : null}
                        </div> : null}
                        {oaiChainAudit.error ? <div className="mt-1 max-w-56 truncate text-[10px] text-red-500" title={String(oaiChainAudit.error)}>{String(oaiChainAudit.error)}</div> : null}
                        <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                          <span>{oaiChainAudit.checked_at ? formatTime(oaiChainAudit.checked_at) : accountOaiChainActive ? text(language, '检测中', 'Auditing') : text(language, '暂无检测记录', 'No audit yet')}</span>
                          {oaiChainAudit.task_id ? <span title={String(oaiChainAudit.task_id)}>Task {shortId(oaiChainAudit.task_id)}</span> : null}
                        </div>
                      </td>
                    ) : null}
                    {allowCodexFollowup ? (
                      <td className="px-3 py-2.5 align-top">
                        <Badge variant={codexStatus.variant}>{text(language, codexStatus.zh, codexStatus.en)}</Badge>
                        {codexMessage ? <div className={cn('mt-1 max-w-72 whitespace-normal text-[11px] leading-4', codexStatus.value === 'failed' ? 'text-red-500' : 'text-[var(--text-secondary)]')} title={codexMessage}>{codexMessage}</div> : null}
                        <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                          <span>{codexUpdatedAt ? formatTime(codexUpdatedAt) : text(language, '暂无补跑记录', 'No follow-up yet')}</span>
                          {latestCodex.attempt_count ? <span>{text(language, `第 ${latestCodex.attempt_count} 次`, `Attempt ${latestCodex.attempt_count}`)}</span> : null}
                          {latestCodex.task_id ? <span title={String(latestCodex.task_id)}>Task {shortId(latestCodex.task_id)}</span> : null}
                        </div>
                      </td>
                    ) : null}
                    {showUpiWorkflow ? (
                      <td className="px-3 py-2.5 align-top">
                        <Badge variant={workflowStatus.variant}>{workflowLabel}</Badge>
                        {workflowMessage ? <div className="mt-1 max-w-64 whitespace-normal text-[11px] leading-4 text-[var(--text-secondary)]" title={String(workflowMessage)}>{String(workflowMessage)}</div> : null}
                        <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[10px] text-[var(--text-muted)]">
                          <span>{latestWorkflow.updated_at ? formatTime(latestWorkflow.updated_at) : text(language, '暂无运行记录', 'No run yet')}</span>
                          {latestWorkflow.run_id ? <span title={String(latestWorkflow.run_id)}>Run {shortId(latestWorkflow.run_id)}</span> : null}
                        </div>
                      </td>
                    ) : null}
                    <td className="px-3 py-2.5">
                      {enhanced ? <div><div className="text-[11px] text-[var(--text-secondary)]">{item.plan_name || '-'} · {item.has_token ? 'Token OK' : 'No token'}</div><div className="mt-0.5 text-[10px] text-[var(--text-muted)]">{showSort ? text(language, `${activityModule === 'kakao' ? '最近韩国提链' : activityModule === 'gopay' ? '最近 GoPay 提链' : '最近活动'} ${formatTime(item.last_activity_at || item.updated_at || item.created_at)}`, `${activityModule === 'kakao' ? 'Kakao' : activityModule === 'gopay' ? 'GoPay' : 'Active'} ${formatTime(item.last_activity_at || item.updated_at || item.created_at)}`) : item.checked_at ? formatTime(item.checked_at) : text(language, '未检查套餐', 'Not checked')}</div></div> : item.has_token ? <CheckCircle2 className="h-4 w-4 text-emerald-500" /> : <XCircle className="h-4 w-4 text-red-500" />}
                    </td>
                    {enhanced && selectable ? <td className="sticky right-0 bg-[var(--bg-card)] px-3 py-2.5 text-right">
                      <DropdownMenu.Root>
                        <DropdownMenu.Trigger asChild>
                          <button type="button" className="table-action-btn h-8 w-8" aria-label={text(language, '打开账号操作', 'Open account actions')} title={text(language, '账号操作', 'Account actions')}>
                            {accountActionBusy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Ellipsis className="h-4 w-4" />}
                          </button>
                        </DropdownMenu.Trigger>
                        <DropdownMenu.Portal>
                          <DropdownMenu.Content align="end" sideOffset={6} className="z-50 w-72 rounded-lg border border-[var(--border)] bg-[var(--bg-card)] p-1.5 shadow-2xl">
                            <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{text(language, '账号与订阅', 'Account and subscription')}</DropdownMenu.Label>
                            <ResultActionMenuItem icon={accountAction === `verify-${id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : <ShieldCheck className="h-4 w-4" />} title={text(language, '验证订阅', 'Verify subscription')} description={text(language, '实时显示 AT 失效、Free、Plus 或 Team', 'Show AT invalid, Free, Plus, or Team in real time')} tone="sky" disabled={!item.has_token || Boolean(accountAction) || codexRunning || oaiChainRunning} onSelect={() => { void verifyAccountSubscription(item) }} />
                            {showOaiChainAudit ? <ResultActionMenuItem icon={accountOaiChainActive || accountAction === `oai-${id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : <ScanSearch className="h-4 w-4" />} title={accountOaiChainActive ? text(language, '试用 / 链接检测中', 'Trial / link audit running') : oaiChainStatus.value === 'unverified' ? text(language, '检测链接格式', 'Audit link format') : text(language, '重新检测链接格式', 'Audit link format again')} description={accountOaiChainActive ? text(language, '检测状态会自动同步', 'Audit status refreshes automatically') : text(language, '检测 Free 试用资格和 OAI / CS 链接格式', 'Audit Free trial eligibility and the OAI / CS link format')} tone="emerald" disabled={!item.has_token || Boolean(accountAction) || oaiChainRunning || codexRunning || accountOaiChainActive} onSelect={() => { void auditOaiChain([Number(id)], `oai-${id}`) }} /> : null}
                            {allowCodexFollowup ? <ResultActionMenuItem icon={accountCodexActive || codexRunning ? <Loader2 className="h-4 w-4 animate-spin" /> : accountCodexRetry ? <RotateCcw className="h-4 w-4" /> : <FileKey2 className="h-4 w-4" />} title={accountCodexActive ? text(language, 'Codex 补跑中', 'Codex follow-up running') : accountCodexRetry ? text(language, '重新补跑 Codex', 'Retry Codex follow-up') : text(language, '补跑 Codex', 'Run Codex follow-up')} description={accountCodexActive ? text(language, '状态会自动刷新', 'Status refreshes automatically') : text(language, '把该账号加入 Codex OAuth 补跑队列', 'Queue this account for Codex OAuth')} tone="violet" disabled={!item.has_token || Boolean(accountAction) || codexRunning || oaiChainRunning || accountCodexActive} onSelect={() => { void submitCodex([Number(id)], accountCodexRetry) }} /> : null}
                            <DropdownMenu.Separator className="my-1 h-px bg-[var(--border)]" />
                            <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{text(language, '常用操作', 'Common actions')}</DropdownMenu.Label>
                            <ResultActionMenuItem icon={<Mail className="h-4 w-4" />} title={text(language, '复制邮箱', 'Copy email')} description={text(language, '只复制账号邮箱地址', 'Copy only the account email')} tone="neutral" disabled={!item.email || Boolean(accountAction)} onSelect={() => { void copyAccountMaterial(item, 'email') }} />
                            <ResultActionMenuItem icon={<FileKey2 className="h-4 w-4" />} title={text(language, '复制 Token', 'Copy token')} description={text(language, '复制 ChatGPT Access Token', 'Copy the ChatGPT access token')} tone="amber" disabled={!item.has_token || Boolean(accountAction)} onSelect={() => { void copyAccountMaterial(item, 'token') }} />
                            <ResultActionMenuItem icon={<Clipboard className="h-4 w-4" />} title={text(language, '复制整行', 'Copy full row')} description={text(language, '邮箱管理器五段格式：邮箱、密码、Client ID、Refresh Token、AT', 'Five-field mailbox-manager format')} tone="emerald" disabled={!id || Boolean(accountAction)} onSelect={() => { void copyAccountMaterial(item, 'line') }} />
                          </DropdownMenu.Content>
                        </DropdownMenu.Portal>
                      </DropdownMenu.Root>
                    </td> : null}
                    {allowSubscriptionCancel ? (
                      <td className="px-3 py-2.5 align-top">
                        {subscriptionCancelled ? (
                          <div>
                            <Badge variant="success">{text(language, '已取消续订', 'Renewal cancelled')}</Badge>
                            <div className="mt-1 text-[10px] text-[var(--text-muted)]">{cancellation.active_until ? text(language, `有效至 ${formatTime(cancellation.active_until)}`, `Active until ${formatTime(cancellation.active_until)}`) : cancellation.cancelled_at ? formatTime(cancellation.cancelled_at) : ''}</div>
                          </div>
                        ) : (
                          <Button type="button" variant="destructive" size="sm" onClick={() => cancelSubscription(item)} disabled={disabled || !item.has_token || Boolean(cancellingSubscriptionId)}>
                            {cancellingSubscriptionId === id ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <CircleStop className="mr-1.5 h-3.5 w-3.5" />}
                            {text(language, '取消订阅', 'Cancel subscription')}
                          </Button>
                        )}
                      </td>
                    ) : null}
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--border)] px-3 py-3 text-xs text-[var(--text-muted)]">
        <div className="flex items-center gap-2">
          <span>{text(language, '每页', 'Rows per page')}</span>
          <select
            value={pageSize}
            onChange={(event) => {
              setPageSize(Number(event.target.value))
              setPage(1)
            }}
            className="control-surface control-surface-compact h-7 w-auto min-w-16"
            aria-label={text(language, '每页显示数量', 'Rows per page')}
          >
            {[10, 20, 50, 100].map((size) => <option key={size} value={size}>{size}</option>)}
          </select>
          <span>{text(language, `第 ${page}/${totalPages} 页 · 共 ${total} 条`, `Page ${page}/${totalPages} · ${total} total`)}</span>
        </div>
        <div className="flex items-center gap-1.5">
          <Button type="button" variant="outline" size="sm" onClick={() => setPage((current) => Math.max(1, current - 1))} disabled={page <= 1 || loading} aria-label={text(language, '上一页', 'Previous page')}>
            <ChevronLeft className="h-3.5 w-3.5" />
          </Button>
          <Button type="button" variant="outline" size="sm" onClick={() => setPage((current) => Math.min(totalPages, current + 1))} disabled={page >= totalPages || loading} aria-label={text(language, '下一页', 'Next page')}>
            <ChevronRight className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>
    </div>
  )
}

function SubscriptionCancelDialog({ disabled, language }: { disabled: boolean; language: string }) {
  return (
    <Dialog.Root>
      <Dialog.Trigger asChild>
        <Button type="button" variant="destructive" size="sm" disabled={disabled}>
          <CircleStop className="mr-1.5 h-3.5 w-3.5" />
          {text(language, '手动取消订阅', 'Cancel subscription manually')}
        </Button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/65 backdrop-blur-[2px]" />
        <Dialog.Content className="fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100dvh-32px)] w-[min(1180px,calc(100vw-32px))] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--bg-card)] shadow-2xl outline-none">
          <div className="flex items-start gap-3 border-b border-[var(--border)] px-4 py-3.5">
            <span className="flex h-9 w-9 items-center justify-center rounded-lg bg-red-500/10 text-red-500"><CircleStop className="h-4 w-4" /></span>
            <span className="min-w-0 flex-1">
              <Dialog.Title className="text-sm font-semibold text-[var(--text-primary)]">{text(language, '选择账号取消订阅', 'Select an account to cancel')}</Dialog.Title>
              <Dialog.Description className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, '搜索指定账号并手动关闭自动续订；当前未接支付 API，因此不会自动执行。', 'Search for an account and disable auto-renewal manually. Automatic cancellation remains disabled until the payment API is connected.')}</Dialog.Description>
            </span>
            <Dialog.Close asChild><button type="button" className="rounded-md p-1.5 text-[var(--text-muted)] hover:bg-[var(--bg-hover)]"><X className="h-4 w-4" /></button></Dialog.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-auto p-4">
            <AccountSelector
              selected={new Set<string>()}
              onSelectedChange={() => {}}
              disabled={disabled}
              language={language}
              enhanced
              selectable={false}
              allowSubscriptionCancel
              showSort
              defaultSortBy="recent_activity"
              activityModule="kakao"
            />
          </div>
          <div className="flex justify-end border-t border-[var(--border)] bg-[var(--bg-pane)]/55 px-4 py-3">
            <Dialog.Close asChild><Button type="button" variant="outline" size="sm">{text(language, '关闭', 'Close')}</Button></Dialog.Close>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}

function ManualCredentialPanel({ value, onChange, parsed, selected, onParsed, onSelectedChange, disabled, language }: {
  value: string
  onChange: (value: string) => void
  parsed: ParsedCredential[]
  selected: Set<string>
  onParsed: (items: ParsedCredential[]) => void
  onSelectedChange: (next: Set<string>) => void
  disabled: boolean
  language: string
}) {
  const [parsing, setParsing] = useState(false)
  const [parseError, setParseError] = useState('')

  const parse = async () => {
    setParsing(true)
    setParseError('')
    const localItems = parseCredentialsLocally(value)
    onParsed(localItems)
    onSelectedChange(new Set(localItems.filter((item) => item.valid && !item.expired).map((item) => item.key)))
    try {
      const response = await apiFetch('/workbenches/credentials/parse', {
        method: 'POST',
        body: JSON.stringify({ value }),
      })
      const normalized = normalizeParsedCredentials(response, value)
      onParsed(normalized)
      onSelectedChange(new Set(normalized.filter((item) => item.valid && !item.expired).map((item) => item.key)))
    } catch (caught) {
      if (localItems.length === 0 || localItems.every((item) => !item.valid)) {
        setParseError(caught instanceof Error ? caught.message : String(caught))
      }
    } finally {
      setParsing(false)
    }
  }

  const validCount = parsed.filter((item) => item.valid && !item.expired).length
  const expiredCount = parsed.filter((item) => item.expired).length
  const invalidCount = parsed.filter((item) => !item.valid).length

  const toggle = (key: string) => {
    const next = new Set(selected)
    if (next.has(key)) next.delete(key)
    else next.add(key)
    onSelectedChange(next)
  }

  const paste = async () => {
    try {
      const clipboard = await navigator.clipboard.readText()
      if (clipboard) onChange(clipboard)
    } catch {
      // Browser clipboard permission is optional; the textarea remains available.
    }
  }

  return (
    <div className="space-y-3">
      <div>
        <FieldLabel hint={text(language, '每行一条，也接受 JSON 数组', 'One per line; JSON arrays are supported')}>
          Access Token / Session JSON
        </FieldLabel>
        <textarea
          value={value}
          disabled={disabled}
          onChange={(event) => onChange(event.target.value)}
          placeholder={text(language, '粘贴多条 Access Token、Session JSON 或 JSON 数组…', 'Paste access tokens, session JSON, or a JSON array…')}
          className="control-surface control-surface-mono min-h-40 resize-y"
        />
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" onClick={paste} disabled={disabled}>
          <Clipboard className="mr-1.5 h-3.5 w-3.5" />{text(language, '粘贴', 'Paste')}
        </Button>
        <Button size="sm" onClick={parse} disabled={disabled || parsing || !value.trim()}>
          {parsing ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="mr-1.5 h-3.5 w-3.5" />}
          {text(language, '解析凭证', 'Parse credentials')}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={disabled || (!value && parsed.length === 0)}
          onClick={() => { onChange(''); onParsed([]); onSelectedChange(new Set()) }}
        >
          <X className="mr-1 h-3.5 w-3.5" />{text(language, '清空', 'Clear')}
        </Button>
        {parsed.length > 0 ? (
          <div className="ml-auto flex flex-wrap gap-1.5">
            <Badge variant="success">{text(language, `有效 ${validCount}`, `${validCount} valid`)}</Badge>
            <Badge variant="warning">{text(language, `过期 ${expiredCount}`, `${expiredCount} expired`)}</Badge>
            <Badge variant={invalidCount ? 'danger' : 'secondary'}>{text(language, `错误 ${invalidCount}`, `${invalidCount} invalid`)}</Badge>
          </div>
        ) : null}
      </div>
      {parseError ? <div className="rounded-lg border border-red-500/25 bg-red-500/10 p-3 text-xs text-red-500">{parseError}</div> : null}
      {parsed.length > 0 ? (
        <div className="max-h-[300px] overflow-y-auto rounded-lg border border-[var(--border)]">
          <table className="w-full text-xs">
            <thead className="sticky top-0 z-10 bg-[var(--bg-pane)]">
              <tr className="border-b border-[var(--border)]">
                <th className="w-9 px-3 py-2"></th>
                <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '凭证', 'Credential')}</th>
                <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '账号', 'Account')}</th>
                <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '有效期', 'Expiry')}</th>
                <th className="px-3 py-2 text-left font-medium text-[var(--text-muted)]">{text(language, '状态', 'Status')}</th>
              </tr>
            </thead>
            <tbody>
              {parsed.map((item) => {
                const selectable = item.valid && !item.expired
                return (
                  <tr key={item.key} className="border-b border-[var(--border)]/50 hover:bg-[var(--bg-hover)]">
                    <td className="px-3 py-2.5">
                      <input
                        type="checkbox"
                        checked={selected.has(item.key)}
                        disabled={disabled || !selectable}
                        onChange={() => toggle(item.key)}
                        className="checkbox-accent"
                      />
                    </td>
                    <td className="px-3 py-2.5 font-mono text-[10px] text-[var(--text-secondary)]">{item.tokenPreview}</td>
                    <td className="px-3 py-2.5">
                      <div className="max-w-48 truncate text-[var(--text-primary)]">{item.email || item.name || '-'}</div>
                      <div className="mt-0.5 max-w-48 truncate font-mono text-[10px] text-[var(--text-muted)]">{item.subject || item.fingerprint}</div>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2.5 text-[var(--text-muted)]">{item.expiresAt ? formatTime(item.expiresAt) : '-'}</td>
                    <td className="px-3 py-2.5">
                      <Badge variant={!item.valid ? 'danger' : item.expired ? 'warning' : 'success'}>
                        {!item.valid ? item.error || text(language, '错误', 'Invalid') : item.expired ? text(language, '已过期', 'Expired') : text(language, '可用', 'Ready')}
                      </Badge>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      ) : null}
    </div>
  )
}

function StageProgress({ stages, currentStage, status, language, stageResults = {} }: {
  stages: string[]
  currentStage: string
  status: string
  language: string
  stageResults?: Record<string, any>
}) {
  const rawStage = String(currentStage || '').trim().toLowerCase()
  const normalized = stages.includes(rawStage) ? rawStage : normalizeStage(rawStage)
  const currentIndex = Math.max(0, stages.indexOf(normalized))
  const terminalSuccess = ['succeeded', 'partially_succeeded'].includes(status)
  const failed = status === 'failed'
  return (
    <div className={cn('grid gap-2 sm:grid-cols-2 lg:grid-cols-3', stages.length > 5 ? 'xl:grid-cols-6' : 'xl:grid-cols-5')}>
      {stages.map((stage, index) => {
        const rawResult = stageResults[stage]
        const explicitState = typeof rawResult === 'object' ? String(rawResult?.state || '') : ''
        const hasExplicitState = Boolean(explicitState)
        const skipped = explicitState === 'skipped'
        const complete = !skipped && (['completed', 'success'].includes(explicitState) || (!hasExplicitState && (terminalSuccess || index < currentIndex)))
        const active = !skipped && (explicitState === 'active' || (!hasExplicitState && Boolean(status) && !TERMINAL_RUN_STATUSES.has(status) && index === currentIndex))
        const errored = !skipped && (explicitState === 'error' || (!hasExplicitState && failed && index === currentIndex))
        const warning = !skipped && explicitState === 'warning'
        const resultText = typeof rawResult === 'string'
          ? rawResult
          : rawResult?.message || rawResult?.result || rawResult?.status || rawResult?.label || ''
        const fallbackResult = skipped
          ? text(language, '已跳过', 'Skipped')
          : errored
            ? text(language, '失败', 'Failed')
          : complete
          ? text(language, '已完成', 'Completed')
          : active
            ? text(language, '处理中', 'In progress')
            : text(language, '等待', 'Waiting')
        return (
          <div
            key={stage}
            className={cn(
              'relative min-h-[68px] overflow-hidden rounded-lg border px-2.5 py-2.5',
              complete && 'border-emerald-500/30 bg-emerald-500/8',
              active && 'border-[var(--accent)] bg-[var(--accent-soft)]',
              errored && 'border-red-500/30 bg-red-500/10',
              warning && 'border-amber-500/30 bg-amber-500/10',
              skipped && 'border-dashed border-[var(--border)] bg-[var(--bg-input)]',
              !complete && !active && !errored && !warning && !skipped && 'border-[var(--border)] bg-[var(--bg-input)]',
            )}
          >
            <div className="flex items-center gap-2">
              <div className={cn(
                'flex h-5 w-5 items-center justify-center rounded-full border text-[11px] font-semibold',
                complete && 'border-emerald-500 bg-emerald-500 text-white',
                active && 'border-[var(--accent)] text-[var(--accent)]',
                errored && 'border-red-500 bg-red-500 text-white',
                warning && 'border-amber-500 bg-amber-500 text-white',
                skipped && 'border-[var(--border)] text-[var(--text-muted)]',
                !complete && !active && !errored && !warning && !skipped && 'border-[var(--border)] text-[var(--text-muted)]',
              )}>
                {skipped ? <Minus className="h-3 w-3" /> : complete ? <Check className="h-3 w-3" /> : errored ? <X className="h-3 w-3" /> : warning ? <AlertCircle className="h-3 w-3" /> : index + 1}
              </div>
              <span className={cn('min-w-0 text-xs font-medium leading-4', active ? 'text-[var(--text-primary)]' : 'text-[var(--text-secondary)]')}>
                {text(language, STAGE_LABELS[stage]?.[0] || stage, STAGE_LABELS[stage]?.[1] || stage)}
              </span>
            </div>
            <div className={cn(
              'mt-1 truncate pl-7 text-[11px]',
              errored ? 'text-red-500' : warning ? 'text-amber-500' : complete ? 'text-emerald-500' : active ? 'text-[var(--accent)]' : 'text-[var(--text-muted)]',
            )} title={String(resultText || fallbackResult)}>
              {resultText || fallbackResult}
            </div>
            {active ? <div className="absolute inset-x-0 bottom-0 h-0.5 animate-pulse bg-[var(--accent)]" /> : null}
          </div>
        )
      })}
    </div>
  )
}

function structuredLogFromPayload(payload: any): StructuredLog | null {
  const detail = payload?.detail && typeof payload.detail === 'object' ? payload.detail : {}
  const rawLine = String(payload?.line || payload?.message || detail?.message || '')
  if (!rawLine) return null
  const levelMatch = rawLine.match(/^\s*\[?(debug|info|warn|warning|error|success)\]?/i)
  return {
    id: payload?.id ?? `${Date.now()}-${Math.random()}`,
    time: String(payload?.created_at || payload?.time || detail?.time || new Date().toISOString()),
    level: String(detail?.level || payload?.level || levelMatch?.[1] || 'info').toLowerCase(),
    stage: normalizeStage(detail?.stage || payload?.stage || detail?.phase || ''),
    item: String(detail?.subtask_label || detail?.email || detail?.account || detail?.subtask_id || ''),
    subtaskId: String(detail?.subtask_id || ''),
    runItemId: String(detail?.run_item_id || ''),
    accountId: String(detail?.account_id || ''),
    message: rawLine,
    elapsed: String(detail?.elapsed || payload?.elapsed || ''),
  }
}

function structuredLogIdentity(log: StructuredLog) {
  const rawId = String(log.id || '')
  const taskEvent = rawId.match(/^(?:task-event-)?(\d+)$/)
  return taskEvent ? `task-event:${taskEvent[1]}` : rawId
}

const MAX_LOG_BUFFER = 1500
const MAX_RENDERED_LOGS = 300
const LOG_BATCH_INTERVAL_MS = 150
const LOG_EVENT_PAGE_SIZE = 500

function StructuredLogPanel({ taskId, runId, terminal = false, language, selectedItem, accountScope = 'all', onAccountScopeChange }: { taskId?: string; runId?: string; terminal?: boolean; language: string; selectedItem?: any; accountScope?: LogAccountScope; onAccountScopeChange?: (scope: LogAccountScope) => void }) {
  const [logs, setLogs] = useState<StructuredLog[]>([])
  const [accountHistoryLogs, setAccountHistoryLogs] = useState<StructuredLog[]>([])
  const [accountHistoryLoaded, setAccountHistoryLoaded] = useState(false)
  const [accountHistoryKey, setAccountHistoryKey] = useState('')
  const [connection, setConnection] = useState<LogConnection>(taskId ? 'connecting' : 'idle')
  const [levelFilter, setLevelFilter] = useState('')
  const [stageFilter, setStageFilter] = useState('')
  const [paused, setPaused] = useState(false)
  const [copyDone, setCopyDone] = useState(false)
  const cursorRef = useRef(0)
  const seenRef = useRef(new Set<string>())
  const bottomRef = useRef<HTMLDivElement>(null)
  const scrollContainerRef = useRef<HTMLDivElement>(null)
  const pendingLogsRef = useRef<StructuredLog[]>([])
  const flushTimerRef = useRef<number | null>(null)
  const selectedRunItemId = String(selectedItem?.id || selectedItem?.run_item_id || '')
  const selectedAccountId = String(selectedItem?.account_id || runItemResult(selectedItem).account_id || '')
  const selectedAccountLabel = String(selectedItem?.email || selectedItem?.account_email || selectedItem?.subject || '')

  const flushPendingLogs = useCallback(() => {
    flushTimerRef.current = null
    const pending = pendingLogsRef.current
    if (pending.length === 0) return
    pendingLogsRef.current = []
    setLogs((current) => [...current, ...pending].slice(-MAX_LOG_BUFFER))
  }, [])

  const append = useCallback((payload: any) => {
    const rawId = payload?.id ?? `${Date.now()}-${Math.random()}`
    const id = String(rawId)
    if (seenRef.current.has(id)) return
    seenRef.current.add(id)
    const numeric = Number(payload?.id || 0)
    if (numeric) cursorRef.current = Math.max(cursorRef.current, numeric)
    const normalized = structuredLogFromPayload(payload)
    if (!normalized) return
    pendingLogsRef.current.push(normalized)
    if (flushTimerRef.current === null) {
      flushTimerRef.current = window.setTimeout(flushPendingLogs, LOG_BATCH_INTERVAL_MS)
    }
  }, [flushPendingLogs])

  useEffect(() => {
    cursorRef.current = 0
    seenRef.current = new Set()
    pendingLogsRef.current = []
    if (flushTimerRef.current !== null) {
      window.clearTimeout(flushTimerRef.current)
      flushTimerRef.current = null
    }
    setLogs([])
    if (!taskId) return
    let closed = false
    let source: EventSource | null = null
    let sseConnected = false
    let polling = false

    const poll = async ({ drain = false, allowConnected = false }: { drain?: boolean; allowConnected?: boolean } = {}) => {
      if (closed || document.hidden || polling || (sseConnected && !allowConnected)) return
      polling = true
      try {
        while (!closed) {
          const previousCursor = cursorRef.current
          const response = await apiFetch(`/tasks/${encodeURIComponent(taskId)}/events?since=${previousCursor}&limit=${LOG_EVENT_PAGE_SIZE}`)
          const batch = normalizeList(response)
          batch.forEach(append)
          if (!drain || batch.length < LOG_EVENT_PAGE_SIZE || cursorRef.current <= previousCursor) break
        }
        if (terminal) setConnection('closed')
        else if (!source || source.readyState !== EventSource.OPEN) setConnection('polling')
      } catch {
        if (!closed) setConnection(terminal ? 'closed' : 'polling')
      } finally {
        polling = false
      }
    }

    const connect = async () => {
      await poll({ drain: true, allowConnected: true })
      if (closed || terminal) return
      source = new EventSource(`${API_BASE}/tasks/${encodeURIComponent(taskId)}/logs/stream`)
      source.onopen = () => {
        if (closed) return
        sseConnected = true
        setConnection('connected')
        void poll({ drain: true, allowConnected: true })
      }
      source.onmessage = (event) => {
        try {
          append(JSON.parse(event.data))
        } catch {
          append({ line: event.data })
        }
      }
      source.onerror = () => {
        if (closed) return
        sseConnected = false
        setConnection('polling')
      }
    }
    void connect()
    const timer = terminal ? null : window.setInterval(poll, 1800)
    const onVisibilityChange = () => {
      if (!document.hidden && !sseConnected) void poll()
    }
    if (!terminal) document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
      closed = true
      source?.close()
      if (timer !== null) window.clearInterval(timer)
      if (flushTimerRef.current !== null) window.clearTimeout(flushTimerRef.current)
      flushTimerRef.current = null
      pendingLogsRef.current = []
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [append, taskId, runId, terminal])

  const loadAccountHistory = useCallback(async () => {
    // Once an account has been linked, use the account-level activity feed.
    // It includes the workbench run, persisted subscription verification
    // actions, and the independent Codex follow-up task.  The run-item feed
    // only knows about the parent workbench task, so using it here makes the
    // latter two stages disappear after a row is selected.
    const historyKey = selectedAccountId
      ? `account:${selectedAccountId}`
      : selectedRunItemId
        ? `run-item:${selectedRunItemId}`
        : ''
    if (!historyKey) return
    try {
      const result = runItemResult(selectedItem)
      const followup = result?.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
      const followupTaskIds = Array.from(new Set([
        followup.task_id,
        followup.taskId,
        result?.codex_task_id,
      ].map((value) => String(value || '').trim()).filter(Boolean)))
      const requests: Promise<any>[] = [
        apiFetch(selectedAccountId
          ? `/workbenches/accounts/${encodeURIComponent(selectedAccountId)}/activity?limit=5000`
          : `/workbenches/run-items/${encodeURIComponent(selectedRunItemId)}/activity?limit=5000`),
      ]
      if (selectedRunItemId && selectedAccountId) {
        requests.push(apiFetch(`/workbenches/run-items/${encodeURIComponent(selectedRunItemId)}/activity?limit=5000`))
      }
      followupTaskIds.forEach((taskId) => {
        requests.push(apiFetch(`/tasks/${encodeURIComponent(taskId)}/events?since=0&limit=5000`))
      })
      const responses = await Promise.allSettled(requests)
      const merged = new Map<string, StructuredLog>()
      responses.forEach((response) => {
        if (response.status !== 'fulfilled') return
        normalizeList(response.value).map(structuredLogFromPayload).filter(Boolean).forEach((entry: StructuredLog) => {
          const log = entry as StructuredLog
          merged.set(structuredLogIdentity(log), log)
        })
      })
      const next = Array.from(merged.values()).sort((left, right) => String(left.time).localeCompare(String(right.time)))
      setAccountHistoryLogs(next)
      setAccountHistoryKey(`${historyKey}:${followupTaskIds.join(',')}`)
      setAccountHistoryLoaded(true)
    } catch {
      setAccountHistoryLoaded(false)
    }
  }, [selectedAccountId, selectedItem, selectedRunItemId])

  useEffect(() => {
    if (accountScope !== 'selected' || (!selectedRunItemId && !selectedAccountId)) return undefined
    const initial = window.setTimeout(() => {
      void loadAccountHistory()
    }, 0)
    // Codex follow-up and manual subscription verification run as independent
    // tasks after the parent workbench is terminal, so keep refreshing the
    // selected account feed even when the parent run has finished.
    const timer = terminal && !selectedAccountId ? null : window.setInterval(() => {
      void loadAccountHistory()
    }, 2500)
    return () => {
      window.clearTimeout(initial)
      if (timer !== null) window.clearInterval(timer)
    }
  }, [accountScope, loadAccountHistory, selectedAccountId, selectedRunItemId, terminal])

  const accountScopedLogs = useMemo(() => {
    if (accountScope === 'all' || !selectedItem) return logs
    const normalizedLabel = selectedAccountLabel.trim().toLowerCase()
    const live = logs.filter((log) => (
      (selectedRunItemId && (log.runItemId === selectedRunItemId || log.subtaskId === `workbench_item_${selectedRunItemId}`))
      || (selectedAccountId && log.accountId === selectedAccountId)
      || (normalizedLabel && log.item.trim().toLowerCase() === normalizedLabel)
    ))
    const result = runItemResult(selectedItem)
    const followup = result?.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
    const followupTaskIds = Array.from(new Set([followup.task_id, followup.taskId, result?.codex_task_id].map((value) => String(value || '').trim()).filter(Boolean)))
    const expectedHistoryKey = selectedAccountId
      ? `account:${selectedAccountId}`
      : selectedRunItemId
        ? `run-item:${selectedRunItemId}`
        : ''
    const expectedLoadedKey = `${expectedHistoryKey}:${followupTaskIds.join(',')}`
    if (!accountHistoryLoaded || accountHistoryKey !== expectedLoadedKey) return live
    const merged = new Map<string, StructuredLog>()
    accountHistoryLogs.forEach((log) => merged.set(structuredLogIdentity(log), log))
    live.forEach((log) => merged.set(structuredLogIdentity(log), log))
    return Array.from(merged.values()).sort((left, right) => String(left.time).localeCompare(String(right.time)))
  }, [accountHistoryKey, accountHistoryLoaded, accountHistoryLogs, accountScope, logs, selectedAccountId, selectedAccountLabel, selectedItem, selectedRunItemId])
  const stages = Array.from(new Set(accountScopedLogs.map((log) => log.stage).filter(Boolean)))
  const effectiveStageFilter = stages.includes(stageFilter) ? stageFilter : ''
  const filtered = useMemo(() => accountScopedLogs.filter((log) => {
    if (levelFilter && log.level !== levelFilter) return false
    if (effectiveStageFilter && log.stage !== effectiveStageFilter) return false
    return true
  }), [accountScopedLogs, effectiveStageFilter, levelFilter])
  const renderedLogs = useMemo(() => filtered.slice(-MAX_RENDERED_LOGS), [filtered])

  useEffect(() => {
    if (!paused && renderedLogs.length > 0 && scrollContainerRef.current) {
      scrollContainerRef.current.scrollTop = scrollContainerRef.current.scrollHeight
    }
  }, [paused, renderedLogs.length])

  const connectionMeta: Record<LogConnection, { label: string; tone: string }> = {
    idle: { label: text(language, '等待任务', 'Waiting'), tone: 'bg-zinc-500' },
    connecting: { label: text(language, '连接实时日志', 'Connecting'), tone: 'bg-amber-500' },
    connected: { label: text(language, '实时连接', 'Live'), tone: 'bg-emerald-500' },
    polling: { label: text(language, '轮询同步', 'Polling'), tone: 'bg-amber-500' },
    closed: { label: text(language, '连接关闭', 'Closed'), tone: 'bg-zinc-500' },
  }

  const copyLogs = async () => {
    await navigator.clipboard.writeText(filtered.map((log) => `[${formatTime(log.time)}] [${log.level}] [${log.stage}] ${log.message}`).join('\n'))
    setCopyDone(true)
    window.setTimeout(() => setCopyDone(false), 1500)
  }

  return (
    <div className="flex h-[380px] flex-col overflow-hidden rounded-xl border border-[var(--border)] bg-[#0b1220] text-slate-200">
      <div className="flex flex-wrap items-center gap-2 border-b border-white/10 bg-white/[0.04] px-3 py-2.5">
        <TerminalSquare className="h-4 w-4 text-sky-400" />
        <span className="text-sm font-semibold">{text(language, '实时运行日志', 'Live runtime log')}</span>
        <span className="inline-flex items-center gap-1.5 text-[11px] text-slate-400">
          <span className={cn('h-2 w-2 rounded-full', connectionMeta[connection].tone, connection === 'connecting' && 'animate-pulse')} />
          {connectionMeta[connection].label}
        </span>
        <span className="text-[11px] text-slate-500" title={text(language, '已渲染 / 当前筛选日志', 'Rendered / filtered logs')}>{renderedLogs.length}/{filtered.length}</span>
        {selectedItem && onAccountScopeChange ? <div className="flex items-center overflow-hidden rounded-md border border-white/10 bg-white/[0.03] p-0.5">
          <button type="button" onClick={() => onAccountScopeChange('all')} className={cn('rounded px-2 py-1 text-[11px] transition-colors', accountScope === 'all' ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200')}>{text(language, '全部账号', 'All accounts')}</button>
          <button type="button" onClick={() => onAccountScopeChange('selected')} className={cn('max-w-48 truncate rounded px-2 py-1 text-[11px] transition-colors', accountScope === 'selected' ? 'bg-violet-500/20 text-violet-300' : 'text-slate-400 hover:text-slate-200')} title={selectedAccountLabel || selectedAccountId || selectedRunItemId}>{text(language, '当前账号', 'Selected account')}{selectedAccountLabel ? ` · ${selectedAccountLabel}` : ''}</button>
        </div> : null}
        <div className="ml-auto flex flex-wrap items-center gap-1.5">
          <div className="relative">
            <Filter className="pointer-events-none absolute left-2 top-1/2 h-3 w-3 -translate-y-1/2 text-slate-500" />
            <select value={levelFilter} onChange={(event) => setLevelFilter(event.target.value)} className="h-7 appearance-none rounded-md border border-white/10 bg-white/5 pl-7 pr-6 text-xs text-slate-300">
              <option value="">{text(language, '全部级别', 'All levels')}</option>
              <option value="info">Info</option><option value="warning">Warning</option><option value="error">Error</option><option value="success">Success</option>
            </select>
            <ChevronDown className="pointer-events-none absolute right-1.5 top-1/2 h-3 w-3 -translate-y-1/2 text-slate-500" />
          </div>
          <select value={effectiveStageFilter} onChange={(event) => setStageFilter(event.target.value)} className="h-7 rounded-md border border-white/10 bg-white/5 px-2 text-xs text-slate-300">
            <option value="">{text(language, '全部阶段', 'All stages')}</option>
            {stages.map((stage) => <option key={stage} value={stage}>{STAGE_LABELS[stage]?.[0] || stage}</option>)}
          </select>
          <button type="button" onClick={() => setPaused((value) => !value)} className="rounded-md border border-white/10 p-1.5 text-slate-400 hover:bg-white/10 hover:text-white" title={paused ? text(language, '恢复滚动', 'Resume scroll') : text(language, '暂停滚动', 'Pause scroll')}>
            {paused ? <Play className="h-3 w-3" /> : <Pause className="h-3 w-3" />}
          </button>
          <button type="button" onClick={copyLogs} className="rounded-md border border-white/10 p-1.5 text-slate-400 hover:bg-white/10 hover:text-white" title={text(language, '复制日志', 'Copy logs')}>
            {copyDone ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
          </button>
          <button type="button" onClick={() => setLogs([])} className="rounded-md border border-white/10 p-1.5 text-slate-400 hover:bg-white/10 hover:text-white" title={text(language, '清空当前显示', 'Clear view')}><X className="h-3 w-3" /></button>
        </div>
      </div>
      <div className="grid grid-cols-[76px_58px_92px_minmax(100px,0.4fr)_minmax(260px,1.6fr)_54px] gap-2 border-b border-white/10 bg-white/[0.025] px-3 py-2 text-xs uppercase text-slate-500">
        <span>{text(language, '时间', 'Time')}</span><span>{text(language, '级别', 'Level')}</span><span>{text(language, '阶段', 'Stage')}</span><span>{text(language, '对象', 'Item')}</span><span>{text(language, '消息', 'Message')}</span><span>{text(language, '耗时', 'Time')}</span>
      </div>
      <div ref={scrollContainerRef} className="min-h-0 flex-1 overflow-auto font-mono text-xs">
        {filtered.length === 0 ? (
          <div className="flex min-h-[220px] items-center justify-center text-slate-600">{accountScope === 'selected' ? text(language, '当前账号暂时没有运行日志', 'No runtime events for the selected account yet') : text(language, '暂无流程记录', 'No runtime events')}</div>
        ) : renderedLogs.map((log) => (
          <div key={log.id} className="grid grid-cols-[76px_58px_92px_minmax(100px,0.4fr)_minmax(260px,1.6fr)_54px] gap-2 border-b border-white/[0.055] px-3 py-2 leading-5 hover:bg-white/[0.035]">
            <span className="text-slate-500">{parseApiDate(log.time)?.toLocaleTimeString(undefined, { hour12: false }) || '-'}</span>
            <span className={cn(log.level === 'error' && 'text-red-400', ['warn', 'warning'].includes(log.level) && 'text-amber-400', log.level === 'success' && 'text-emerald-400', !['error', 'warn', 'warning', 'success'].includes(log.level) && 'text-sky-400')}>{log.level}</span>
            <span className="truncate text-violet-300" title={log.stage}>{STAGE_LABELS[log.stage]?.[0] || log.stage || '-'}</span>
            <span className="truncate text-slate-400" title={log.item}>{log.item || '-'}</span>
            <span className="break-words text-slate-300">{log.message}</span>
            <span className="text-slate-500">{log.elapsed || '-'}</span>
          </div>
        ))}
        <div ref={bottomRef} />
      </div>
    </div>
  )
}

function ResultActionMenuItem({ icon, title, description, tone, disabled = false, onSelect }: {
  icon: React.ReactNode
  title: string
  description: string
  tone: 'sky' | 'violet' | 'amber' | 'red' | 'emerald' | 'neutral'
  disabled?: boolean
  onSelect: () => void
}) {
  const toneClass = {
    sky: 'bg-sky-500/12 text-sky-500',
    violet: 'bg-violet-500/12 text-violet-500',
    amber: 'bg-amber-500/12 text-amber-500',
    red: 'bg-red-500/12 text-red-500',
    emerald: 'bg-emerald-500/12 text-emerald-500',
    neutral: 'bg-[var(--bg-input)] text-[var(--text-secondary)]',
  }[tone]
  return (
    <DropdownMenu.Item
      disabled={disabled}
      onSelect={onSelect}
      className="flex cursor-pointer items-center gap-3 rounded-md px-2.5 py-2 outline-none hover:bg-[var(--bg-hover)] focus:bg-[var(--bg-hover)] data-[disabled]:cursor-not-allowed data-[disabled]:opacity-45"
    >
      <span className={cn('flex h-8 w-8 shrink-0 items-center justify-center rounded-md', toneClass)}>{icon}</span>
      <span className="min-w-0"><span className="block text-xs font-semibold text-[var(--text-primary)]">{title}</span><span className="mt-0.5 block text-[10px] leading-4 text-[var(--text-muted)]">{description}</span></span>
    </DropdownMenu.Item>
  )
}

type ResultsTableProps = { items: any[]; loading: boolean; language: string; moduleKey: WorkbenchKey; entryMode: WorkbenchEntryMode; currentRunId?: string; selectedItemId?: string; paymentEnabled?: boolean; codexEnabled?: boolean; onSelectItem?: (item: any | null, itemId?: string) => void; onCodexStatusesChange?: (statuses: Record<string, any>) => void; onHistoryChanged?: () => void | Promise<void>; onRunCreated?: (response: any) => void; selectedAccountIds?: ReadonlySet<string>; onSelectedAccountIdsChange?: (selected: Set<string>) => void; selectionDisabled?: boolean; compact?: boolean }

function ResultsTable(props: ResultsTableProps) {
  if (props.moduleKey === 'kakao' || props.moduleKey === 'gcash') {
    return <KakaoAccountResults moduleKey={props.moduleKey} items={props.items} loading={props.loading} language={props.language} currentRunId={props.currentRunId} selectedItemId={props.selectedItemId} paymentEnabled={props.paymentEnabled} codexEnabled={props.codexEnabled} onSelectItem={props.onSelectItem} onCodexStatusesChange={props.onCodexStatusesChange} onHistoryChanged={props.onHistoryChanged} onRunCreated={props.onRunCreated} selectedAccountIds={props.selectedAccountIds} onSelectedAccountIdsChange={props.onSelectedAccountIdsChange} selectionDisabled={props.selectionDisabled} />
  }
  if (props.moduleKey === 'upi') {
    return <UpiAccountResults items={props.items} loading={props.loading} language={props.language} currentRunId={props.currentRunId} selectedItemId={props.selectedItemId} paymentEnabled={props.paymentEnabled} codexEnabled={props.codexEnabled} onSelectItem={props.onSelectItem} onCodexStatusesChange={props.onCodexStatusesChange} onHistoryChanged={props.onHistoryChanged} onRunCreated={props.onRunCreated} />
  }
  return <GenericResultsTable {...props} />
}

function GenericResultsTable({ items, loading, language, moduleKey, entryMode, currentRunId = '', selectedItemId = '', onSelectItem, onHistoryChanged, compact = false }: ResultsTableProps) {
  const [filter, setFilter] = useState(['kakao', 'gopay'].includes(moduleKey) ? 'linked' : 'all')
  const [copied, setCopied] = useState('')
  const [cancellingAccountId, setCancellingAccountId] = useState('')
  const [verifyingAccountId, setVerifyingAccountId] = useState('')
  const [codexAccountId, setCodexAccountId] = useState('')
  const [clearingFailed, setClearingFailed] = useState(false)
  const [cancelledAccounts, setCancelledAccounts] = useState<Set<string>>(new Set())
  const [verifiedPlans, setVerifiedPlans] = useState<Record<string, string>>({})
  const [codexByAccount, setCodexByAccount] = useState<Record<string, any>>({})
  const [subscriptionMessage, setSubscriptionMessage] = useState('')
  const codexAccountIds = useMemo(() => Array.from(new Set(items.map((item) => Number(item?.account_id || runItemResult(item).account_id || 0)).filter((id) => Number.isFinite(id) && id > 0))), [items])
  const codexAccountIdsKey = codexAccountIds.join(',')
  const loadCodexStatuses = useCallback(async () => {
    const requestedIds = codexAccountIdsKey.split(',').map(Number).filter((id) => Number.isFinite(id) && id > 0)
    if (!['kakao', 'paypal'].includes(moduleKey) || requestedIds.length === 0) return
    try {
      const response = await apiFetch('/workbenches/accounts/codex-status', {
        method: 'POST',
        body: JSON.stringify({ ids: requestedIds }),
      })
      const nextItems = Array.isArray(response?.items) ? response.items : []
      setCodexByAccount((current) => {
        const next = { ...current }
        nextItems.forEach((entry: any) => {
          const accountId = String(entry?.account_id || '')
          if (!accountId) return
          const remote = entry?.latest_codex && typeof entry.latest_codex === 'object' ? entry.latest_codex : {}
          if (current[accountId]?.optimistic && getCodexFollowupStatus(remote?.status).value === 'not_run') return
          next[accountId] = remote
        })
        return next
      })
    } catch {
      // Keep the last visible state; the next poll or manual refresh will retry.
    }
  }, [codexAccountIdsKey, moduleKey])

  useEffect(() => {
    void loadCodexStatuses()
  }, [loadCodexStatuses])

  const hasActiveCodex = Object.values(codexByAccount).some((codex: any) => ['queued', 'running'].includes(getCodexFollowupStatus(codex?.status).value))
  const hasPendingFollowup = items.some((item) => {
    const accountId = String(item?.account_id || runItemResult(item).account_id || '')
    const followup = runItemResult(item).codex_followup
    if (!followup?.queued || !followup?.task_id) return false
    const currentStatus = getCodexFollowupStatus(codexByAccount[accountId]?.status).value
    return ['not_run', 'skipped', 'queued', 'running'].includes(currentStatus)
  })

  useEffect(() => {
    if (!['kakao', 'paypal'].includes(moduleKey) || (!hasActiveCodex && !hasPendingFollowup)) return undefined
    const timer = window.setInterval(() => {
      void loadCodexStatuses()
    }, 2500)
    return () => window.clearInterval(timer)
  }, [hasActiveCodex, hasPendingFollowup, loadCodexStatuses, moduleKey])
  const resultUrl = (item: any) => {
    const result = runItemResult(item)
    return String(
      item.url
      || item.link
      || item.long_link
      || item.checkout_url
      || item.result_url
      || item.provider_url
      || result.url
      || result.link
      || result.long_link
      || result.checkout_url
      || result.result_url
      || result.provider_url
      || '',
    )
  }
  const filtered = items.filter((item) => {
    if (filter === 'all') return true
    const status = String(item.status || item.result_status || '')
    if (filter === 'linked') return Boolean(resultUrl(item))
    if (filter === 'running') return ['running', 'queued', 'pending', 'registering', 'extracting'].includes(status)
    if (filter === 'failed') return ['failed', 'cancelled', 'interrupted'].includes(status)
    return status === filter
  })
  const successfulPaypalItems = moduleKey === 'paypal'
    ? items.filter((item) => String(item.status || item.result_status || '') === 'succeeded')
    : []
  const failedOrCancelledCount = items.filter((item) => ['failed', 'cancelled', 'interrupted'].includes(String(item.status || item.result_status || ''))).length
  const copy = async (value: string, key: string) => {
    if (!value) return
    await navigator.clipboard.writeText(value)
    setCopied(key)
    window.setTimeout(() => setCopied(''), 1200)
  }
  const copyAccountMaterial = async (item: any, kind: 'email' | 'token' | 'line') => {
    try {
      let value = String(item?.email || '')
      if (kind !== 'email') {
        const accountId = Number(item?.account_id || runItemResult(item).account_id || 0)
        if (!accountId) return
        if (kind === 'line') {
          const response = await apiFetch(`/workbenches/accounts/${accountId}/export-line`)
          value = String(response?.line || '')
        } else {
          const account = await apiFetch(`/accounts/${accountId}`)
          value = getAccountPrimaryToken(account)
        }
      }
      if (!value) return
      await writeClipboard(value)
      setCopied(`${String(item.id)}-${kind}`)
      window.setTimeout(() => setCopied(''), 1200)
    } catch {
      setCopied('')
    }
  }
  const cancelRunItemSubscription = async (item: any) => {
    const accountId = String(item?.account_id || runItemResult(item).account_id || '')
    if (!accountId) return
    const accountLabel = String(item?.email || item?.account_email || accountId)
    if (!window.confirm(text(language, `确认使用注册代理取消 ${accountLabel} 的自动续订？`, `Cancel auto-renewal for ${accountLabel} through the registration proxy?`))) return
    setCancellingAccountId(accountId)
    setSubscriptionMessage(text(language, `${accountLabel} 正在使用注册代理取消自动续订…`, `${accountLabel} is cancelling auto-renewal through the registration proxy…`))
    try {
      const response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(accountId)}/subscription/cancel`, { method: 'POST' })
      setCancelledAccounts((current) => new Set(current).add(accountId))
      setSubscriptionMessage(response?.already_cancelled
        ? text(language, `${accountLabel} 已经取消续订。`, `${accountLabel} was already set not to renew.`)
        : text(language, `${accountLabel} 已取消续订。`, `${accountLabel} auto-renewal was cancelled.`))
      await onHistoryChanged?.()
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : String(caught)
      setSubscriptionMessage(text(language, `取消订阅失败：${message}`, `Subscription cancellation failed: ${message}`))
    } finally {
      setCancellingAccountId('')
    }
  }
  const verifyRunItemSubscription = async (item: any) => {
    const accountId = String(item?.account_id || runItemResult(item).account_id || '')
    if (!accountId) return
    onSelectItem?.(item)
    setVerifyingAccountId(accountId)
    setSubscriptionMessage('')
    try {
      const response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(accountId)}/subscription/verify`, { method: 'POST' })
      const plan = String(response?.plan || 'unknown').toLowerCase()
      setVerifiedPlans((current) => ({ ...current, [accountId]: plan }))
      setSubscriptionMessage(text(language, `${item?.email || accountId} 已验证为 ${plan === 'plus' ? 'Plus' : plan === 'free' ? 'Free' : plan}.`, `${item?.email || accountId} verified as ${plan}.`))
    } catch (caught) {
      setSubscriptionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setVerifyingAccountId('')
    }
  }
  const rerunCodex = async (item: any) => {
    const accountId = String(item?.account_id || runItemResult(item).account_id || '')
    if (!accountId) return
    onSelectItem?.(item)
    const previous = codexByAccount[accountId]
    setCodexAccountId(accountId)
    setSubscriptionMessage('')
    setCodexByAccount((current) => ({
      ...current,
      [accountId]: {
        ...(current[accountId] || {}),
        status: 'queued',
        label: text(language, '等待补跑', 'Queued'),
        message: text(language, '正在提交补跑任务…', 'Submitting follow-up task…'),
        error: '',
        queued_at: new Date().toISOString(),
        optimistic: true,
      },
    }))
    try {
      const response = await apiFetch('/tasks/codex-oauth', {
        method: 'POST',
        body: JSON.stringify({ platform: 'chatgpt', ids: [Number(accountId)], browser_mode: 'legacy_cloak', concurrency: 1 }),
      })
      const taskId = String(response?.task_id || response?.id || '')
      setCodexByAccount((current) => ({
        ...current,
        [accountId]: {
          ...(current[accountId] || {}),
          status: 'queued',
          label: text(language, '等待补跑', 'Queued'),
          message: text(language, '等待任务运行槽', 'Waiting for a task slot'),
          error: '',
          task_id: taskId,
          optimistic: false,
        },
      }))
      setSubscriptionMessage(text(language, `${item?.email || accountId} 已进入 Codex 补跑队列${taskId ? `（${shortId(taskId)}）` : ''}。`, `${item?.email || accountId} queued for Codex follow-up${taskId ? ` (${shortId(taskId)})` : ''}.`))
      void loadCodexStatuses()
    } catch (caught) {
      setCodexByAccount((current) => {
        const next = { ...current }
        if (previous) next[accountId] = previous
        else delete next[accountId]
        return next
      })
      const message = caught instanceof Error ? caught.message : String(caught)
      setSubscriptionMessage(text(language, `Codex 补跑提交失败：${message}`, `Failed to submit Codex follow-up: ${message}`))
    } finally {
      setCodexAccountId('')
    }
  }
  const clearFailedHistory = async () => {
    const clearPrompt = moduleKey === 'upi'
      ? text(language, `确认清理 ${failedOrCancelledCount} 条失败、取消或中断记录？存在有效链接或未决支付的记录会保留。`, `Review ${failedOrCancelledCount} failed, cancelled, or interrupted records? Entries with an active link or unresolved payment will be kept.`)
      : text(language, `确认清空 ${failedOrCancelledCount} 条失败、取消或中断记录？成功提链不会删除。`, `Clear ${failedOrCancelledCount} failed, cancelled, or interrupted records? Successful links will be kept.`)
    if (!window.confirm(clearPrompt)) return
    setClearingFailed(true)
    setSubscriptionMessage('')
    try {
      const response = await apiFetch(`/workbenches/${moduleKey}/results/clear-failed`, { method: 'POST' })
      const retained = Number(response?.retained_items || 0)
      setSubscriptionMessage(text(
        language,
        `已清空 ${Number(response?.deleted_items || 0)} 条失败记录${retained ? `，保留 ${retained} 条待核对记录` : ''}。`,
        `${Number(response?.deleted_items || 0)} failed records cleared${retained ? `; ${retained} reconciliation record(s) kept` : ''}.`,
      ))
      await onHistoryChanged?.()
    } catch (caught) {
      setSubscriptionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setClearingFailed(false)
    }
  }

  return (
    <Card className={cn('overflow-hidden p-0', compact && 'rounded-none border-0 bg-transparent')}>
      {!compact && moduleKey === 'paypal' ? <div className="border-b border-[var(--border)] bg-emerald-500/[0.035] px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold text-[var(--text-primary)]">{text(language, '成功账号', 'Successful accounts')}</h3>
            <p className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, `已完成 ${successfulPaypalItems.length} 个账号，点击可在上方查看对应进度。`, `${successfulPaypalItems.length} completed account(s). Click one to view its progress above.`)}</p>
          </div>
          <Badge variant="success">{text(language, `成功 ${successfulPaypalItems.length}`, `${successfulPaypalItems.length} succeeded`)}</Badge>
        </div>
        {successfulPaypalItems.length > 0 ? <div className="mt-3 max-h-[26rem] overflow-y-auto border-y border-[var(--border)]">
          <GenericResultsTable
            compact
            items={successfulPaypalItems}
            loading={loading}
            language={language}
            moduleKey={moduleKey}
            entryMode={entryMode}
            currentRunId={currentRunId}
            selectedItemId={selectedItemId}
            onSelectItem={onSelectItem}
            onHistoryChanged={onHistoryChanged}
          />
        </div> : <div className="mt-3 py-2 text-xs text-[var(--text-muted)]">{text(language, '暂无成功账号', 'No successful accounts yet')}</div>}
      </div> : null}
      {!compact ? <div className="flex flex-wrap items-center gap-2 border-b border-[var(--border)] px-4 py-3">
        <div>
          <h3 className="text-sm font-semibold text-[var(--text-primary)]">{text(language, '已持久化的提链账号', 'Persistent link history')}</h3>
          <p className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, `累计 ${items.length} 条 · 当前显示 ${filtered.length} 条`, `${items.length} total · ${filtered.length} visible`)}</p>
        </div>
        {['kakao', 'gopay'].includes(moduleKey) ? <Button type="button" variant="outline" size="sm" onClick={clearFailedHistory} disabled={clearingFailed || failedOrCancelledCount === 0} className="ml-auto border-red-500/25 text-red-500 hover:bg-red-500/10">{clearingFailed ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Trash2 className="mr-1.5 h-3.5 w-3.5" />}{text(language, `清空失败/取消 ${failedOrCancelledCount}`, `Clear failed/cancelled ${failedOrCancelledCount}`)}</Button> : null}
        <div className={cn('flex flex-wrap gap-1 rounded-lg bg-[var(--bg-input)] p-1', moduleKey !== 'kakao' && 'ml-auto')}>
          {(['kakao', 'gopay'].includes(moduleKey) ? [
            ['linked', text(language, '已提链', 'Linked')],
            ['running', text(language, '运行中', 'Running')],
            ['failed', text(language, '失败/取消', 'Failed/cancelled')],
            ['all', text(language, '全部', 'All')],
          ] : [
            ['all', text(language, '全部', 'All')],
            ['running', text(language, '运行中', 'Running')],
            ['succeeded', text(language, '成功', 'Succeeded')],
            ['failed', text(language, '失败', 'Failed')],
          ]).map(([key, label]) => (
            <button key={key} type="button" onClick={() => setFilter(key)} className={cn('rounded-md px-2.5 py-1 text-[11px]', filter === key ? 'bg-[var(--accent)] text-white' : 'text-[var(--text-muted)] hover:text-[var(--text-primary)]')}>{label}</button>
          ))}
        </div>
      </div> : null}
      {!compact && subscriptionMessage ? <div className="border-b border-[var(--border)] px-4 py-2 text-xs text-[var(--text-secondary)]">{subscriptionMessage}</div> : null}
      <div className={cn(
        'overflow-x-auto',
        !compact && moduleKey === 'paypal' && 'max-h-[min(60vh,42rem)] overflow-y-auto overscroll-contain',
      )}>
        <table className={cn('w-full text-xs', moduleKey === 'kakao' ? 'min-w-[960px]' : 'min-w-[1050px]')}>
          <thead className={cn(!compact && moduleKey === 'paypal' && 'sticky top-0 z-20')}>
            <tr className="border-b border-[var(--border)] bg-[var(--bg-pane)]">
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">#</th>
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{text(language, '账号', 'Account')}</th>
              {moduleKey === 'kakao' ? <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{text(language, '套餐', 'Plan')}</th> : null}
              {moduleKey !== 'kakao' ? <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{text(language, '入口', 'Mode')}</th> : null}
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{text(language, '阶段', 'Stage')}</th>
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{text(language, '状态', 'Status')}</th>
              {moduleKey !== 'kakao' ? <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{text(language, '代理组', 'Proxy')}</th> : null}
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{text(language, '结果', 'Result')}</th>
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{text(language, '耗时', 'Elapsed')}</th>
              <th className="sticky right-0 bg-[var(--bg-pane)] px-4 py-2.5 text-right font-medium text-[var(--text-muted)]">{text(language, '操作', 'Actions')}</th>
            </tr>
          </thead>
          <tbody>
            {filtered.length === 0 ? (
              <tr><td colSpan={moduleKey === 'kakao' ? 8 : 9} className="px-4 py-14 text-center text-sm text-[var(--text-muted)]">{loading ? text(language, '载入结果…', 'Loading results…') : text(language, '暂无运行结果', 'No results')}</td></tr>
            ) : filtered.map((item, index) => {
              const id = String(item.id || item.run_item_id || index + 1)
              const status = isBannedRunItem(item) ? 'banned' : String(item.status || item.result_status || 'pending')
              const url = resultUrl(item)
              const accountId = String(item?.account_id || runItemResult(item).account_id || '')
              const itemEntryMode = String(item.entry_mode || entryMode) as WorkbenchEntryMode
              const itemStages = getStages(moduleKey, itemEntryMode)
              const rawPlan = String(verifiedPlans[accountId] || item.plan_name || item.plan_state || runItemResult(item).preflight_plan || 'unknown').toLowerCase()
              const planLabel = rawPlan === 'plus' || rawPlan === 'subscribed' ? 'Plus' : rawPlan === 'free' ? 'Free' : rawPlan === 'team' ? 'Team' : text(language, '待验证', 'Unverified')
              const followup = runItemResult(item).codex_followup
              const rawPaypalItemMode = String(
                runItemResult(item).paypal_extraction_mode
                  || runItemResult(item).extraction?.extraction_mode
                  || '',
              ).trim().toLowerCase()
              const paypalItemMode = rawPaypalItemMode === 'global_rotation' || rawPaypalItemMode === 'stripe'
                ? 'cs'
                : rawPaypalItemMode
              const cachedCodex = codexByAccount[accountId]
              const cachedStatus = getCodexFollowupStatus(cachedCodex?.status).value
              const latestCodex = followup?.queued && followup?.task_id && ['not_run', 'skipped'].includes(cachedStatus)
                ? {
                    ...(cachedCodex || {}),
                    status: 'queued',
                    task_id: String(followup.task_id),
                    message: text(language, 'Codex OAuth 补跑已进入独立队列', 'Codex OAuth follow-up is queued'),
                  }
                : cachedCodex
              const codexStatus = getCodexFollowupStatus(latestCodex?.status)
              const codexActive = ['queued', 'running'].includes(codexStatus.value)
              const cancellation = item?.subscription_cancellation && typeof item.subscription_cancellation === 'object' ? item.subscription_cancellation : {}
              const subscriptionCancelled = cancelledAccounts.has(accountId) || cancellation.status === 'cancelled' || cancellation.will_renew === false
              const belongsToCurrentRun = !currentRunId || String(item.run_id || '') === currentRunId
              const progressSelectable = Boolean(onSelectItem && belongsToCurrentRun)
              const progressSelected = selectedItemId === id
              return (
                <tr
                  key={id}
                  onClick={() => { if (progressSelectable) onSelectItem?.(item) }}
                  aria-selected={progressSelected}
                  title={progressSelectable ? text(language, '点击在上方查看该账号的实时进度', 'Click to show this account progress above') : undefined}
                  className={cn(
                    'border-b border-[var(--border)]/50 hover:bg-[var(--bg-hover)]',
                    progressSelectable && 'cursor-pointer',
                    progressSelected && 'bg-[var(--accent-soft)] ring-1 ring-inset ring-[var(--accent)]/45',
                  )}
                >
                  <td className="px-4 py-3 font-mono text-[var(--text-muted)]"><span className="inline-flex items-center gap-2">{progressSelectable ? <span className={cn('h-2 w-2 rounded-full border', progressSelected ? 'border-[var(--accent)] bg-[var(--accent)]' : 'border-[var(--text-muted)]')} /> : null}{moduleKey === 'kakao' ? index + 1 : item.sequence || index + 1}</span></td>
                  <td className="px-4 py-3"><div className="max-w-56 truncate font-medium text-[var(--text-primary)]">{item.email || item.account_email || item.subject || '-'}</div>{moduleKey === 'paypal' && ['oaics', 'cs'].includes(paypalItemMode) ? <div className="mt-1"><Badge variant={paypalItemMode === 'oaics' ? 'success' : 'secondary'}>{paypalItemMode === 'oaics' ? text(language, 'OAI 提链', 'OAI extraction') : text(language, 'CS 提链', 'CS extraction')}</Badge></div> : null}<div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">{shortId(item.account_id || item.credential_input_id || id)}</div></td>
                  {moduleKey === 'kakao' ? <td className="px-4 py-3"><Badge variant={planLabel === 'Plus' ? 'success' : planLabel === 'Free' ? 'secondary' : 'warning'}>{planLabel}</Badge>{item.plan_checked_at ? <div className="mt-1 whitespace-nowrap text-[10px] text-[var(--text-muted)]">{formatTime(item.plan_checked_at)}</div> : null}</td> : null}
                  {moduleKey !== 'kakao' ? <td className="px-4 py-3"><Badge variant="secondary">{item.entry_mode || item.mode || '-'}</Badge></td> : null}
                  <td className="px-4 py-3 text-[var(--text-secondary)]">
                    <div className="flex min-w-32 items-center justify-between gap-2">
                      <span className="truncate">{STAGE_LABELS[resolveItemStage(item, moduleKey, itemStages)]?.[language === 'zh-CN' ? 0 : 1] || item.stage || '-'}</span>
                      <span className="font-mono text-[10px] text-[var(--text-muted)]">{itemProgressPercent(item, moduleKey, itemStages)}%</span>
                    </div>
                    <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-[var(--bg-input)]">
                      <div className={cn('h-full rounded-full', status === 'failed' || status === 'banned' ? 'bg-red-500' : status === 'succeeded' ? 'bg-emerald-500' : 'bg-[var(--accent)]')} style={{ width: `${itemProgressPercent(item, moduleKey, itemStages)}%` }} />
                    </div>
                  </td>
                  <td className="px-4 py-3"><div className="flex flex-wrap items-center gap-1.5"><Badge variant={statusVariant(status)}>{statusLabel(status, language)}</Badge>{cancellingAccountId === accountId ? <Badge variant="warning"><Loader2 className="mr-1 h-3 w-3 animate-spin" />{text(language, '取消续订处理中', 'Cancelling renewal')}</Badge> : subscriptionCancelled ? <Badge variant="success"><Check className="mr-1 h-3 w-3" />{text(language, '已取消续订', 'Renewal cancelled')}</Badge> : null}</div>{item.error_message || item.error ? <div className="mt-1 max-w-60 truncate text-[10px] text-red-500" title={String(item.error_message || item.error)}>{String(item.error_message || item.error)}</div> : null}{moduleKey === 'kakao' && latestCodex ? <div className="mt-2 max-w-64 border-t border-[var(--border)]/60 pt-2"><div className="flex flex-wrap items-center gap-1.5"><Badge variant={codexStatus.variant}>Codex · {text(language, codexStatus.zh, codexStatus.en)}</Badge>{codexActive ? <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" /> : null}</div><div className={cn('mt-1 text-[10px] leading-4', codexStatus.value === 'failed' ? 'text-red-500' : 'text-[var(--text-muted)]')} title={String(latestCodex.error || latestCodex.message || '')}>{latestCodex.error || latestCodex.message || '-'}</div>{latestCodex.task_id ? <div className="mt-1 font-mono text-[10px] text-[var(--text-muted)]" title={String(latestCodex.task_id)}>Task {shortId(latestCodex.task_id)}</div> : null}</div> : null}</td>
                  {moduleKey !== 'kakao' ? <td className="px-4 py-3 text-[var(--text-muted)]">{moduleKey === 'gopay'
                     ? [runItemResult(item).payment_proxy, runItemResult(item).promo_proxy].filter(Boolean).join(' / ') || '-'
                     : item.proxy_label || item.proxy_group || '-'}</td> : null}
                  <td className="px-4 py-3"><div className="max-w-72 truncate font-mono text-[10px] text-[var(--text-accent)]" title={url}>{url || item.result_summary || '-'}</div></td>
                  <td className="px-4 py-3 whitespace-nowrap text-[var(--text-muted)]">{item.elapsed || formatDuration(item.started_at, effectiveFinishedAt(status, item.finished_at, item.updated_at))}</td>
                  <td onClick={(event) => event.stopPropagation()} className={cn('sticky right-0 px-4 py-3 text-right', progressSelected ? 'bg-[var(--accent-soft)]' : 'bg-[var(--bg-card)]')}>
                    <DropdownMenu.Root>
                      <DropdownMenu.Trigger asChild>
                        <button type="button" className="table-action-btn h-8 w-8" aria-label={text(language, '打开账号操作', 'Open account actions')} title={text(language, '账号操作', 'Account actions')}>
                          {[verifyingAccountId, codexAccountId, cancellingAccountId].includes(accountId) ? <Loader2 className="h-4 w-4 animate-spin" /> : <Ellipsis className="h-4 w-4" />}
                        </button>
                      </DropdownMenu.Trigger>
                      <DropdownMenu.Portal>
                        <DropdownMenu.Content align="end" sideOffset={6} className="z-50 w-72 rounded-lg border border-[var(--border)] bg-[var(--bg-card)] p-1.5 shadow-2xl">
                          <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{text(language, '账号与订阅', 'Account and subscription')}</DropdownMenu.Label>
                          {['kakao', 'paypal'].includes(moduleKey) ? <>
                            <ResultActionMenuItem icon={<ShieldCheck className="h-4 w-4" />} title={text(language, '验证订阅', 'Verify subscription')} description={text(language, '使用账号 AT 实时检测 Free / Plus', 'Check Free / Plus using the account token')} tone="sky" disabled={!accountId || Boolean(verifyingAccountId)} onSelect={() => { void verifyRunItemSubscription(item) }} />
                            <ResultActionMenuItem icon={codexActive ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileKey2 className="h-4 w-4" />} title={codexActive ? text(language, 'Codex 补跑中', 'Codex follow-up running') : text(language, '补跑 Codex', 'Run Codex follow-up')} description={codexActive ? text(language, '页面会自动刷新成功或失败结果', 'The page will refresh the success or failure result automatically') : text(language, '把该账号加入 Codex OAuth 补跑队列', 'Queue this account for Codex OAuth')} tone="violet" disabled={!accountId || Boolean(codexAccountId) || codexActive} onSelect={() => { void rerunCodex(item) }} />
                            {moduleKey === 'kakao' ? <ResultActionMenuItem icon={cancellingAccountId === accountId ? <Loader2 className="h-4 w-4 animate-spin" /> : subscriptionCancelled ? <Check className="h-4 w-4" /> : <CircleStop className="h-4 w-4" />} title={subscriptionCancelled ? text(language, '已取消续订', 'Renewal cancelled') : text(language, '取消订阅', 'Cancel subscription')} description={subscriptionCancelled ? text(language, '取消结果已持久化，无需重复操作', 'The cancellation is persisted; no further action is needed') : text(language, '韩国提链专属：使用注册代理关闭自动续订', 'Kakao only: disable auto-renewal through the registration proxy')} tone={subscriptionCancelled ? 'emerald' : 'red'} disabled={!accountId || Boolean(cancellingAccountId) || subscriptionCancelled} onSelect={() => { void cancelRunItemSubscription(item) }} /> : null}
                          </> : null}
                          <DropdownMenu.Separator className="my-1 h-px bg-[var(--border)]" />
                          <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{text(language, '复制与打开', 'Copy and open')}</DropdownMenu.Label>
                          <ResultActionMenuItem icon={<Mail className="h-4 w-4" />} title={text(language, '复制邮箱', 'Copy email')} description={text(language, '只复制账号邮箱地址', 'Copy only the account email')} tone="neutral" onSelect={() => { void copyAccountMaterial(item, 'email') }} />
                          <ResultActionMenuItem icon={<FileKey2 className="h-4 w-4" />} title={text(language, '复制 Token', 'Copy token')} description={text(language, '复制 ChatGPT Access Token', 'Copy the ChatGPT access token')} tone="amber" disabled={!accountId} onSelect={() => { void copyAccountMaterial(item, 'token') }} />
                          <ResultActionMenuItem icon={<Clipboard className="h-4 w-4" />} title={text(language, '复制整行', 'Copy full row')} description={text(language, '邮箱管理器五段格式：邮箱、密码、Client ID、Refresh Token、AT', 'Five-field mailbox-manager format')} tone="emerald" disabled={!accountId} onSelect={() => { void copyAccountMaterial(item, 'line') }} />
                          <ResultActionMenuItem icon={copied === id ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />} title={text(language, moduleKey === 'gopay' ? '复制 GoPay 0 IDR 链接' : '复制提链链接', moduleKey === 'gopay' ? 'Copy GoPay 0 IDR link' : 'Copy payment link')} description={text(language, moduleKey === 'gopay' ? '复制当前 GoPay 0 IDR 提链结果' : '复制当前 Nicepay 提链结果', moduleKey === 'gopay' ? 'Copy the current GoPay 0 IDR link' : 'Copy the current Nicepay link')} tone="sky" disabled={!url} onSelect={() => { void copy(url, id) }} />
                          <ResultActionMenuItem icon={<ExternalLink className="h-4 w-4" />} title={text(language, moduleKey === 'gopay' ? '打开 GoPay 0 IDR 链接' : '打开提链链接', moduleKey === 'gopay' ? 'Open GoPay 0 IDR link' : 'Open payment link')} description={text(language, moduleKey === 'gopay' ? '在系统浏览器中打开 GoPay Provider 页面' : '在系统浏览器中打开 Nicepay 页面', moduleKey === 'gopay' ? 'Open the GoPay provider page in your browser' : 'Open the Nicepay page in your browser')} tone="sky" disabled={!url} onSelect={() => { if (url) window.open(url, '_blank', 'noopener,noreferrer') }} />
                        </DropdownMenu.Content>
                      </DropdownMenu.Portal>
                    </DropdownMenu.Root>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </Card>
  )
}

function getAccountPrimaryToken(account: any) {
  if (account?.primary_token) return String(account.primary_token)
  const credentials = Array.isArray(account?.credentials) ? account.credentials : []
  const primary = credentials.find((item: any) => item?.scope === 'platform' && item?.is_primary && item?.value)
    || credentials.find((item: any) => item?.scope === 'platform' && item?.credential_type === 'token' && item?.value)
  return String(primary?.value || '')
}

async function writeClipboard(value: string) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(value)
    return
  }
  const element = document.createElement('textarea')
  element.value = value
  document.body.appendChild(element)
  element.select()
  document.execCommand('copy')
  document.body.removeChild(element)
}

function UpiRunReviewPanel({ items, historicalBanned = [], language }: { items: any[]; historicalBanned?: any[]; language: string }) {
  const plusItems = useMemo(() => items.filter(isPlusConfirmedRunItem), [items])
  const bannedItems = useMemo(() => items.filter(isBannedRunItem), [items])
  const allBannedItems = useMemo(() => {
    const merged = [...bannedItems, ...historicalBanned]
    const seen = new Set<string>()
    return merged.filter((item) => {
      const key = String(item.account_id || runItemResult(item).account_id || item.email || item.id || '')
      if (!key || seen.has(key)) return false
      seen.add(key)
      return true
    })
  }, [bannedItems, historicalBanned])
  const [tasks, setTasks] = useState<Record<string, any>>({})
  const [selectedTaskId, setSelectedTaskId] = useState('')
  const [copyMessage, setCopyMessage] = useState('')
  const taskIds = useMemo(() => Array.from(new Set(plusItems.map((item) => String(runItemResult(item).codex_followup?.task_id || '')).filter(Boolean))), [plusItems])
  const taskKey = taskIds.join('|')

  useEffect(() => {
    const activeTaskIds = taskKey ? taskKey.split('|').filter(Boolean) : []
    if (!activeTaskIds.length) {
      setTasks({})
      setSelectedTaskId('')
      return
    }
    let closed = false
    const load = async () => {
      const loaded = await Promise.all(activeTaskIds.map(async (taskId) => {
        try {
          return [taskId, await apiFetch(`/tasks/${encodeURIComponent(taskId)}`)] as const
        } catch {
          return [taskId, null] as const
        }
      }))
      if (closed) return
      const next = Object.fromEntries(loaded)
      setTasks(next)
      setSelectedTaskId((current) => current && activeTaskIds.includes(current) ? current : activeTaskIds.find((taskId) => !next[taskId]?.terminal) || activeTaskIds[0])
    }
    void load()
    const timer = window.setInterval(load, 1800)
    return () => {
      closed = true
      window.clearInterval(timer)
    }
  }, [taskKey])

  const copyMaterial = async (item: any, kind: 'email' | 'token' | 'line') => {
    try {
      let value = String(item?.email || '')
      if (kind !== 'email') {
        const accountId = Number(item?.account_id || runItemResult(item).account_id || 0)
        if (!accountId) throw new Error(text(language, '该记录还没有关联账号', 'This row is not linked to an account yet'))
        if (kind === 'line') {
          const response = await apiFetch(`/workbenches/accounts/${accountId}/export-line`)
          value = String(response?.line || '')
        } else {
          const account = await apiFetch(`/accounts/${accountId}`)
          value = getAccountPrimaryToken(account)
        }
      }
      if (!value) throw new Error(text(language, '没有可复制的内容', 'Nothing to copy'))
      await writeClipboard(value)
      setCopyMessage(kind === 'email' ? text(language, '邮箱已复制', 'Email copied') : kind === 'token' ? text(language, 'Token 已复制', 'Token copied') : text(language, '整行已复制', 'Full row copied'))
    } catch (caught) {
      setCopyMessage(caught instanceof Error ? caught.message : String(caught))
    }
    window.setTimeout(() => setCopyMessage(''), 1800)
  }

  return (
    <Card className="overflow-hidden p-0">
      <div className="flex flex-wrap items-center gap-3 border-b border-[var(--border)] px-4 py-3">
        <span className="flex h-9 w-9 items-center justify-center rounded-lg bg-emerald-500/10 text-emerald-500"><CheckCircle2 className="h-4 w-4" /></span>
        <div className="min-w-0 flex-1">
          <h2 className="text-base font-semibold text-[var(--text-primary)]">{text(language, '本次 Plus 与补跑状态', 'This run: Plus and follow-up status')}</h2>
          <p className="mt-0.5 text-xs text-[var(--text-muted)]">{text(language, '查看本次已确认 Plus 的账号、Codex 补跑状态与独立补跑日志。', 'Review Plus-confirmed accounts, Codex follow-up state, and per-task logs.')}</p>
        </div>
        <Badge variant="success">Plus {plusItems.length}</Badge>
        <Badge variant={allBannedItems.length ? 'danger' : 'secondary'}>{text(language, `历史封禁 ${allBannedItems.length}`, `Historically banned ${allBannedItems.length}`)}</Badge>
      </div>
      {copyMessage ? <div className="border-b border-[var(--border)] bg-[var(--accent-soft)] px-4 py-2 text-xs text-[var(--accent)]">{copyMessage}</div> : null}
      <div className="overflow-x-auto">
        <table className="w-full min-w-[920px] text-xs">
          <thead><tr className="border-b border-[var(--border)] bg-[var(--bg-pane)] text-left"><th className="px-4 py-2.5">{text(language, '账号', 'Account')}</th><th className="px-4 py-2.5">Plus</th><th className="px-4 py-2.5">{text(language, 'Codex 补跑', 'Codex follow-up')}</th><th className="px-4 py-2.5">Task</th><th className="px-4 py-2.5 text-right">{text(language, '复制 / 日志', 'Copy / logs')}</th></tr></thead>
          <tbody>
            {plusItems.length === 0 ? <tr><td colSpan={5} className="px-4 py-10 text-center text-[var(--text-muted)]">{text(language, '本次还没有确认 Plus 的账号', 'No Plus-confirmed account in this run yet')}</td></tr> : plusItems.map((item) => {
              const result = runItemResult(item)
              const followup = result.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
              const followupTaskId = String(followup.task_id || '')
              const task = tasks[followupTaskId]
              const followupStatus = String(task?.status || (followup.queued ? 'queued' : followup.reason === 'source_completed' ? 'succeeded' : 'not_run'))
              return <tr key={String(item.id)} className="border-b border-[var(--border)]/60 hover:bg-[var(--bg-hover)]"><td className="px-4 py-3"><div className="font-medium text-[var(--text-primary)]">{item.email || '-'}</div><div className="font-mono text-[10px] text-[var(--text-muted)]">{item.account_id || result.account_id || '-'}</div></td><td className="px-4 py-3"><Badge variant="success">{text(language, '已确认 Plus', 'Plus confirmed')}</Badge></td><td className="px-4 py-3"><Badge variant={statusVariant(followupStatus)}>{statusLabel(followupStatus, language)}</Badge>{task?.error ? <div className="mt-1 max-w-72 truncate text-[10px] text-red-500" title={String(task.error)}>{String(task.error)}</div> : null}</td><td className="px-4 py-3 font-mono text-[10px] text-[var(--text-muted)]">{followupTaskId ? shortId(followupTaskId) : '-'}</td><td className="px-4 py-3"><div className="flex justify-end gap-1.5"><button type="button" className="table-action-btn" onClick={() => copyMaterial(item, 'email')} title={text(language, '复制邮箱', 'Copy email')}><Mail className="h-3 w-3" /></button><button type="button" className="table-action-btn" onClick={() => copyMaterial(item, 'token')} title={text(language, '复制 Token', 'Copy token')}><FileKey2 className="h-3 w-3" /></button><button type="button" className="table-action-btn" onClick={() => copyMaterial(item, 'line')} title={text(language, '复制整行', 'Copy full row')}><Clipboard className="h-3 w-3" /></button><button type="button" className="table-action-btn" disabled={!followupTaskId} onClick={() => followupTaskId && setSelectedTaskId(followupTaskId)} title={text(language, '查看补跑日志', 'View follow-up logs')}><TerminalSquare className="h-3 w-3" /></button></div></td></tr>
            })}
          </tbody>
        </table>
      </div>
      {allBannedItems.length ? <div className="border-t border-red-500/20 bg-red-500/[0.04] px-4 py-3"><div className="mb-2 text-xs font-semibold text-red-500">{text(language, '历史及本次检测到的 401 封禁账号（不会再次进入提链候选）', 'Historical and current 401-banned accounts (excluded from future extraction)')}</div><div className="flex max-h-36 flex-wrap gap-2 overflow-y-auto">{allBannedItems.map((item) => <span key={String(item.account_id || item.id || item.email)} className="rounded-md border border-red-500/20 bg-red-500/10 px-2.5 py-1.5 text-xs text-red-400">{item.email || item.account_id || '-'}</span>)}</div></div> : null}
      {selectedTaskId ? <div className="border-t border-[var(--border)] p-4"><StructuredLogPanel key={selectedTaskId} taskId={selectedTaskId} terminal={Boolean(tasks[selectedTaskId]?.terminal)} language={language} /></div> : null}
    </Card>
  )
}

// Kept temporarily for history-data compatibility; the visible Codex review now lives in each UPI account row.
void UpiRunReviewPanel

function RegistrationBatchAccounts({ items, loading, language, runId, stages, selectedItemId, onSelectItem }: {
  items: any[]
  loading: boolean
  language: string
  runId: string
  stages: string[]
  selectedItemId: string
  onSelectItem: (item: any, itemId: string) => void
}) {
  const running = items.filter((item) => {
    const status = String(item?.status || '')
    return !TERMINAL_RUN_STATUSES.has(status) && Boolean(item?.started_at || ['running', 'claimed'].includes(status))
  }).length
  const succeeded = items.filter((item) => String(item?.status || '') === 'succeeded').length
  const failed = items.filter((item) => String(item?.status || '') === 'failed').length
  const stopped = items.filter((item) => ['cancelled', 'interrupted'].includes(String(item?.status || ''))).length
  return (
    <Card className="overflow-hidden p-0">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border)] px-4 py-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-[var(--text-primary)]">{text(language, '本批注册账号', 'Registration batch accounts')}</h3>
            {runId ? <span className="font-mono text-[10px] text-[var(--text-muted)]">{shortId(runId)}</span> : null}
          </div>
          <p className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, '等待、运行中、完成和失败账号都会持续保留；点击账号可在上方公共日志板查看该账号的实时与历史日志。', 'Pending, running, completed, and failed accounts remain visible. Select an account to view its live and persisted logs in the shared panel above.')}</p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--text-muted)]" /> : null}
          <Badge variant="secondary">{text(language, `总数 ${items.length}`, `${items.length} total`)}</Badge>
          <Badge variant={running > 0 ? 'default' : 'secondary'}>{text(language, `运行中 ${running}`, `${running} running`)}</Badge>
          <Badge variant={succeeded > 0 ? 'success' : 'secondary'}>{text(language, `完成 ${succeeded}`, `${succeeded} completed`)}</Badge>
          <Badge variant={failed > 0 ? 'danger' : 'secondary'}>{text(language, `失败 ${failed}`, `${failed} failed`)}</Badge>
          {stopped > 0 ? <Badge variant="warning">{text(language, `终止 ${stopped}`, `${stopped} stopped`)}</Badge> : null}
        </div>
      </div>
      <div className="max-h-[360px] overflow-auto">
        {items.length === 0 ? <div className="flex min-h-28 items-center justify-center text-sm text-[var(--text-muted)]">{loading ? text(language, '正在读取…', 'Loading…') : text(language, '暂无注册批次记录', 'No registration batch yet')}</div> : (
          <table className="w-full min-w-[900px] text-xs">
            <thead className="sticky top-0 z-10 bg-[var(--bg-pane)]"><tr className="border-b border-[var(--border)] text-left"><th className="px-4 py-2.5">#</th><th className="px-4 py-2.5">{text(language, '邮箱 / 账号', 'Email / account')}</th><th className="px-4 py-2.5">{text(language, '状态', 'Status')}</th><th className="px-4 py-2.5">{text(language, '当前阶段', 'Current stage')}</th><th className="px-4 py-2.5">{text(language, '账号进度', 'Account progress')}</th><th className="px-4 py-2.5">{text(language, '耗时', 'Elapsed')}</th><th className="px-4 py-2.5">{text(language, '结果 / 错误', 'Result / error')}</th></tr></thead>
            <tbody>{items.map((item, index) => {
              const itemId = String(item?.id || item?.run_item_id || '')
              const itemStatus = String(item?.status || 'pending')
              const selected = itemId === selectedItemId
              const itemStage = resolveItemStage(item, 'register', stages)
              const progress = itemProgressPercent(item, 'register', stages)
              const resultMessage = String(item?.error_message || (itemStatus === 'succeeded' ? text(language, '账号已注册并入库', 'Account registered and saved') : ''))
              const choose = () => itemId && onSelectItem(item, itemId)
              return <tr key={itemId || `${runId}-${index}`} tabIndex={0} role="button" aria-selected={selected} onClick={choose} onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); choose() } }} className={cn('cursor-pointer border-b border-[var(--border)]/60 outline-none transition-colors hover:bg-[var(--bg-hover)] focus:bg-[var(--bg-hover)]', selected && 'bg-[var(--accent-soft)] ring-1 ring-inset ring-[var(--accent)]/30')}><td className="px-4 py-3 font-mono text-[11px] text-[var(--text-muted)]">{item?.sequence || index + 1}</td><td className="px-4 py-3"><div className="flex items-center gap-2"><UserRound className="h-3.5 w-3.5 shrink-0 text-sky-500" /><div className="min-w-0"><div className="max-w-64 truncate font-medium text-[var(--text-primary)]" title={String(item?.email || '')}>{item?.email || text(language, `账号 #${item?.sequence || index + 1}`, `Account #${item?.sequence || index + 1}`)}</div><div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">{itemId ? `Item ${shortId(itemId)}` : '-'}</div></div></div></td><td className="px-4 py-3"><Badge variant={statusVariant(itemStatus)}>{!TERMINAL_RUN_STATUSES.has(itemStatus) && item?.started_at ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}{statusLabel(itemStatus, language)}</Badge></td><td className="px-4 py-3 text-[var(--text-secondary)]">{STAGE_LABELS[itemStage]?.[language === 'zh-CN' ? 0 : 1] || itemStage || '-'}</td><td className="px-4 py-3"><div className="flex min-w-28 items-center gap-2"><div className="h-1.5 flex-1 overflow-hidden rounded-full bg-[var(--bg-base)]"><div className={cn('h-full rounded-full', itemStatus === 'failed' ? 'bg-red-500' : itemStatus === 'succeeded' ? 'bg-emerald-500' : 'bg-[var(--accent)]')} style={{ width: `${progress}%` }} /></div><span className="w-9 text-right font-mono text-[10px] text-[var(--text-muted)]">{progress}%</span></div></td><td className="px-4 py-3 text-[var(--text-muted)]"><LiveDuration startedAt={item?.started_at} finishedAt={effectiveFinishedAt(itemStatus, item?.finished_at, item?.updated_at)} active={!TERMINAL_RUN_STATUSES.has(itemStatus) && Boolean(item?.started_at)} /></td><td className={cn('max-w-80 truncate px-4 py-3', itemStatus === 'failed' ? 'text-red-500' : 'text-[var(--text-muted)]')} title={resultMessage}>{resultMessage || text(language, '等待运行', 'Waiting')}</td></tr>
            })}</tbody>
          </table>
        )}
      </div>
    </Card>
  )
}

export default function Workbench({ moduleKey }: WorkbenchProps) {
  const { language } = useI18n()
  const meta = MODULE_META[moduleKey]
  const manifest = FALLBACK_WORKBENCHES.find((item) => item.key === moduleKey)!
  const availableModes: WorkbenchEntryMode[] = moduleKey === 'register'
    ? ['auto_register', 'manual_token']
    : ['upi', 'kakao', 'gopay', 'ideal', 'gcash', 'paypal'].includes(moduleKey)
      ? ['existing_accounts', 'manual_token']
      : ['auto_register', 'existing_accounts', 'manual_token']
  const [mode, setMode] = useState<WorkbenchEntryMode>(() => {
    const stored = sessionStorage.getItem(`workbench:${moduleKey}:mode`)
    return availableModes.includes(stored as WorkbenchEntryMode)
      ? stored as WorkbenchEntryMode
      : ['upi', 'kakao', 'gopay', 'ideal', 'gcash', 'paypal'].includes(moduleKey) ? 'existing_accounts' : 'auto_register'
  })
  const [profile, setProfile] = useState<any>(null)
  const [config, setConfig] = useState<Record<string, any>>({
    ...DEFAULT_POST_REGISTRATION_CONFIG,
    ...DEFAULT_CONFIG[moduleKey],
  })
  const [saveState, setSaveState] = useState<SaveState>('loading')
  const lastSavedRef = useRef('')
  const [manualValue, setManualValue] = useState('')
  const [parsedCredentials, setParsedCredentials] = useState<ParsedCredential[]>([])
  const [selectedCredentials, setSelectedCredentials] = useState<Set<string>>(new Set())
  const [selectedAccounts, setSelectedAccounts] = useState<Set<string>>(new Set())
  const [selectedMailboxes, setSelectedMailboxes] = useState<Map<string, MailboxPoolItem>>(new Map())
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [fingerprintConfigOpen, setFingerprintConfigOpen] = useState(false)
  const [run, setRun] = useState<any>(null)
  const [task, setTask] = useState<any>(null)
  const [runItems, setRunItems] = useState<any[]>([])
  const [selectedProgressItemId, setSelectedProgressItemId] = useState('')
  const [selectedExternalProgressItem, setSelectedExternalProgressItem] = useState<any>(null)
  const [upiCodexByAccount, setUpiCodexByAccount] = useState<Record<string, any>>({})
  const [logAccountScope, setLogAccountScope] = useState<LogAccountScope>('all')
  const [resultsLoading, setResultsLoading] = useState(false)
  const [starting, setStarting] = useState(false)
  const [runActionLoading, setRunActionLoading] = useState(false)
  const [pageError, setPageError] = useState('')
  const [proxySavedAt, setProxySavedAt] = useState<Record<string, string>>({})
  const now = Date.now()
  const [emailInventory, setEmailInventory] = useState<Record<string, any>>({ available: 0, total: 0 })
  const [workbenchInventory, setWorkbenchInventory] = useState<Record<string, any>>({ accounts: {}, mailboxes: {} })
  const [foargePool, setFoargePool] = useState<Record<string, any>>({ total: 0, available: 0, cooldown: 0, invalid: 0, usable: 0, items: [] })
  const refreshedProfileRunRef = useRef('')
  const logPanelRef = useRef<HTMLDivElement>(null)

  const runStatus = String(run?.status || task?.status || '')
  const runActive = Boolean(run && !TERMINAL_RUN_STATUSES.has(runStatus))
  const runStopping = runStatus === 'cancel_requested'
  const runTerminal = Boolean(task?.terminal || (runStatus && TERMINAL_RUN_STATUSES.has(runStatus)))
  const runId = String(run?.id || run?.run_id || '')
  const taskId = String(task?.id || task?.task_id || run?.task_id || '')
  const isInventoryWorkbench = ['upi', 'kakao'].includes(moduleKey)
  const registrationDriver = String(config.registration_driver || 'headless').trim().toLowerCase()
  const cloakFreeMode = registrationDriver === 'cloak' && !String(config.cloak_license_key || '').trim()
  const smartAccountRefill = Boolean(config.smart_account_refill ?? true)
  const accountScanLimit = Math.max(1, Number(config.account_scan_limit || 200))
  const paypalMode = paypalExtractionMode(config.paypal_extraction_mode)
  const paypalOaicsOnly = paypalMode === 'oaics'
  const effectiveAccountBatchTarget = Math.max(Number(config.account_batch_target || 10), selectedAccounts.size)
  const scannedAccountTotal = Number(workbenchInventory?.accounts?.scanned_total || 0)
  const eligibleAccountTotal = Number(workbenchInventory?.accounts?.eligible_in_window || 0)
  const upiReadiness = useMemo(() => {
    const errors: string[] = []
    const warnings: string[] = []
    if (moduleKey !== 'upi') return { ready: true, errors, warnings }

    if (!String(config.upi_inout_proxy_pool || '').trim()) {
      errors.push(text(language, '印度入口/出口代理池未配置', 'India ingress/egress proxy pool is not configured'))
    }
    if (!String(config.upi_promotion_proxy_pool || '').trim()) {
      errors.push(text(language, 'Promotion 中间段代理池未配置', 'Promotion proxy pool is not configured'))
    }

    if (mode === 'manual_token') {
      if (selectedCredentials.size === 0) {
        errors.push(text(language, '尚未选择有效的手动凭证', 'No valid manual credential is selected'))
      }
    } else {
      const target = Math.max(1, Number(config.account_batch_target || 10))
      const deficit = Math.max(0, target - eligibleAccountTotal)
      if (deficit > 0 && !smartAccountRefill) {
        errors.push(text(language, `候选 Free 账号不足 ${deficit} 个，且智能补号已关闭`, `${deficit} more Free accounts are required and smart refill is disabled`))
      }
      if (deficit > 0 && smartAccountRefill) {
        if (!String(config.registration_proxy_pool || '').trim()) {
          errors.push(text(language, '补号代理池未配置', 'Registration refill proxy pool is not configured'))
        }
        const availableMailboxes = Number(workbenchInventory?.mailboxes?.available || 0)
        if (availableMailboxes < deficit) {
          errors.push(text(language, `补号邮箱不足：需要 ${deficit}，当前 ${availableMailboxes}`, `Insufficient refill mailboxes: ${deficit} required, ${availableMailboxes} available`))
        }
      }
    }

    const payment = config.api_payment && typeof config.api_payment === 'object' ? config.api_payment : {}
    if (payment.enabled && Number(foargePool.usable || 0) <= 0 && !String(payment.credential || '').trim()) {
      errors.push(text(language, 'Foarge 已启用但 CDK 池没有可用凭证', 'Foarge is enabled but the CDK pool has no usable credential'))
    } else if (payment.enabled && Number(foargePool.available || 0) <= 0 && Number(foargePool.cooldown || 0) > 0) {
      warnings.push(text(language, 'Foarge CDK 当前都在等待次数释放，启动后可能需要排队', 'All Foarge CDKs are cooling down; the run may wait for capacity'))
    } else if (!payment.enabled) {
      warnings.push(text(language, 'Foarge 未启用，本次只生成 UPI 链接，不会自动支付和确认 Plus', 'Foarge is disabled; this run will only generate UPI links'))
    }
    const codex = config.codex_followup && typeof config.codex_followup === 'object' ? config.codex_followup : {}
    if (!codex.enabled) {
      warnings.push(text(language, 'Codex 自动补跑未启用，确认 Plus 后需要手动提交', 'Automatic Codex follow-up is disabled'))
    }
    return { ready: errors.length === 0, errors, warnings }
  }, [config, eligibleAccountTotal, foargePool.available, foargePool.cooldown, foargePool.usable, language, mode, moduleKey, selectedCredentials.size, smartAccountRefill, workbenchInventory?.mailboxes?.available])
  const idealReadiness = useMemo(() => {
    const errors: string[] = []
    if (moduleKey !== 'ideal') return { ready: true, errors }

    if (!String(config.ideal_nl_proxy_pool || '').trim()) {
      errors.push(text(language, '荷兰 NL 代理池未配置', 'Netherlands NL proxy pool is not configured'))
    }
    if (!String(config.ideal_vn_proxy_pool || '').trim()) {
      errors.push(text(language, '越南 VN 优惠代理池未配置', 'Vietnam VN promotion proxy pool is not configured'))
    }
    if (mode === 'manual_token' && selectedCredentials.size === 0) {
      errors.push(text(language, '尚未选择有效的手动凭证', 'No valid manual credential is selected'))
    }
    if (mode === 'existing_accounts' && selectedAccounts.size === 0) {
      errors.push(text(language, '请至少选择一个已有账号', 'Select at least one account'))
    }
    return { ready: errors.length === 0, errors }
  }, [config.ideal_nl_proxy_pool, config.ideal_vn_proxy_pool, language, mode, moduleKey, selectedAccounts.size, selectedCredentials.size])
  const gcashReadiness = useMemo(() => {
    const errors: string[] = []
    if (moduleKey !== 'gcash') return { ready: true, errors }
    if (!String(config.gcash_checkout_proxy_pool || '').trim()) {
      errors.push(text(language, '菲律宾 Checkout 代理池未配置', 'Philippines checkout proxy pool is not configured'))
    }
    if (!String(config.gcash_promotion_proxy_pool || '').trim()) {
      errors.push(text(language, 'Promotion 优惠代理池未配置', 'Promotion proxy pool is not configured'))
    }
    if (mode === 'manual_token' && selectedCredentials.size === 0) {
      errors.push(text(language, '尚未选择有效的手动凭证', 'No valid manual credential is selected'))
    }
    if (mode === 'existing_accounts' && selectedAccounts.size === 0) {
      errors.push(text(language, '请至少选择一个已有账号', 'Select at least one account'))
    }
    return { ready: errors.length === 0, errors }
  }, [config.gcash_checkout_proxy_pool, config.gcash_promotion_proxy_pool, language, mode, moduleKey, selectedAccounts.size, selectedCredentials.size])

  const gopayReadiness = useMemo(() => {
    const errors: string[] = []
    if (moduleKey !== 'gopay') return { ready: true, errors }
    if (!String(config.gopay_id_proxy_pool || '').trim()) {
      errors.push(text(language, 'Indonesia ID Checkout/Provider 代理池未配置', 'Indonesia ID checkout/provider proxy pool is not configured'))
    }
    if (!String(config.gopay_th_proxy_pool || '').trim()) {
      errors.push(text(language, 'Thailand TH Promotion 代理池未配置', 'Thailand TH promotion proxy pool is not configured'))
    }
    if (mode === 'manual_token' && selectedCredentials.size === 0) {
      errors.push(text(language, '尚未选择有效的手动凭证', 'No valid manual credential is selected'))
    }
    if (mode === 'existing_accounts' && selectedAccounts.size === 0) {
      errors.push(text(language, '请至少选择一个已有账号', 'Select at least one existing account'))
    }
    return { ready: errors.length === 0, errors }
  }, [config.gopay_id_proxy_pool, config.gopay_th_proxy_pool, language, mode, moduleKey, selectedAccounts.size, selectedCredentials.size])

  const paypalReadiness = useMemo(() => {
    const errors: string[] = []
    if (moduleKey !== 'paypal') return { ready: true, errors }

    if (!String(config.paypal_main_proxy_pool || '').trim()) {
      errors.push(text(language, 'Checkout 代理池未配置', 'Checkout proxy pool is not configured'))
    }
    if (mode === 'manual_token' && selectedCredentials.size === 0) {
      errors.push(text(language, '尚未选择有效的手动凭证', 'No valid manual credential is selected'))
    }
    if (mode === 'existing_accounts' && selectedAccounts.size === 0) {
      errors.push(text(language, '请至少选择一个已有账号', 'Select at least one account'))
    }
    return { ready: errors.length === 0, errors }
  }, [config.paypal_main_proxy_pool, language, mode, moduleKey, selectedAccounts.size, selectedCredentials.size])
  const startDisabled = starting
    || saveState === 'loading'
    || (moduleKey === 'upi' && !upiReadiness.ready)
    || (moduleKey === 'ideal' && !idealReadiness.ready)
    || (moduleKey === 'gcash' && !gcashReadiness.ready)
    || (moduleKey === 'gopay' && !gopayReadiness.ready)
    || (moduleKey === 'paypal' && !paypalReadiness.ready)

  const loadEmailInventory = useCallback(async () => {
    if (isInventoryWorkbench) {
      try {
        const response = await apiFetch(`/workbenches/${moduleKey}/inventory?scan_limit=${encodeURIComponent(accountScanLimit)}`)
        setWorkbenchInventory(response && typeof response === 'object' ? response : { accounts: {}, mailboxes: {} })
      } catch {
        // Inventory is informational; run creation performs the authoritative check.
      }
      return
    }
    if (moduleKey !== 'register') return
    try {
      const response = await apiFetch('/account-tools/email-pool?source=all&status_filter=available&limit=1')
      setEmailInventory(response?.summary && typeof response.summary === 'object' ? response.summary : { available: response?.total || 0 })
    } catch {
      // Inventory is informational; registration still reports a precise error if no mailbox is available.
    }
  }, [accountScanLimit, isInventoryWorkbench, moduleKey])

  const workbenchConcurrencyLimit = moduleKey === 'paypal' ? MAX_WORKBENCH_CONCURRENCY : 10

  const updateConfig = (key: string, value: any) => {
    const nextValue = key === 'concurrency'
      ? Math.max(1, Math.min(workbenchConcurrencyLimit, Number(value || 1)))
      : value
    setConfig((current) => ({ ...current, [key]: nextValue }))
    setSaveState('dirty')
  }

  const updatePaypalMode = (nextMode: PaypalExtractionMode) => {
    setConfig((current) => ({ ...current, paypal_extraction_mode: nextMode }))
    setSaveState('dirty')
  }

  const updateInventoryConcurrency = (value: number) => {
    const nextValue = Math.max(1, Math.min(workbenchConcurrencyLimit, Number(value || 1)))
    setConfig((current) => ({ ...current, concurrency: nextValue, account_inventory_target: nextValue }))
    setSaveState('dirty')
  }

  const saveProfile = useCallback(async (force = false, configOverride?: Record<string, any>) => {
    const profileConfig = configOverride || config
    const serialized = JSON.stringify(profileConfig)
    if (!force && serialized === lastSavedRef.current) {
      setSaveState('saved')
      return profile
    }
    setSaveState('saving')
    try {
      const response = await apiFetch(`/workbenches/${moduleKey}/profile`, {
        method: 'PUT',
        body: JSON.stringify({
          config: profileConfig,
          expected_revision: Number(profile?.revision || 0),
        }),
      })
      const next = normalizeProfile(response)
      setProfile(next)
      lastSavedRef.current = JSON.stringify(next?.config || profileConfig)
      setSaveState('saved')
      return next
    } catch (caught) {
      setSaveState('failed')
      if (force) throw caught
      return null
    }
  }, [config, moduleKey, profile])

  const saveProfilePatchAfterConflict = useCallback(async (patch: Record<string, any>) => {
    let lastError: unknown = new Error('profile_revision_conflict')
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const latest = normalizeProfile(await apiFetch(`/workbenches/${moduleKey}/profile`))
      const rebasedConfig = { ...(latest?.config || {}), ...patch }
      try {
        const response = await apiFetch(`/workbenches/${moduleKey}/profile`, {
          method: 'PUT',
          body: JSON.stringify({
            config: rebasedConfig,
            expected_revision: Number(latest?.revision || 0),
          }),
        })
        const next = normalizeProfile(response)
        setProfile(next)
        setConfig(next?.config || rebasedConfig)
        lastSavedRef.current = JSON.stringify(next?.config || rebasedConfig)
        setSaveState('saved')
        return next
      } catch (caught) {
        lastError = caught
        if (!isProfileRevisionConflict(caught)) throw caught
      }
    }
    throw lastError
  }, [moduleKey])

  const saveProxyPool = useCallback(async (key: string, value: string) => {
    const nextConfig = { ...config, [key]: value }
    setConfig(nextConfig)
    setSaveState('dirty')
    try {
      const savedProfile = await saveProfile(true, nextConfig)
      if (!savedProfile) return false
      setProxySavedAt((current) => ({
        ...current,
        [key]: String(savedProfile.updated_at || new Date().toISOString()),
      }))
      return true
    } catch (caught) {
      let finalError = caught
      if (isProfileRevisionConflict(caught)) {
        try {
          const savedProfile = await saveProfilePatchAfterConflict({ [key]: value })
          setProxySavedAt((current) => ({
            ...current,
            [key]: String(savedProfile.updated_at || new Date().toISOString()),
          }))
          return true
        } catch (retryError) {
          finalError = retryError
        }
      }
      setPageError(finalError instanceof Error ? finalError.message : String(finalError))
      return false
    }
  }, [config, saveProfile, saveProfilePatchAfterConflict])

  const saveSettingsSection = useCallback(async (key: string, value: Record<string, any>) => {
    const nextConfig = { ...config, [key]: value }
    setConfig(nextConfig)
    setSaveState('dirty')
    try {
      const savedProfile = await saveProfile(true, nextConfig)
      if (!savedProfile) return false
      setProxySavedAt((current) => ({ ...current, [key]: String(savedProfile.updated_at || new Date().toISOString()) }))
      return true
    } catch (caught) {
      let finalError = caught
      if (isProfileRevisionConflict(caught)) {
        try {
          const savedProfile = await saveProfilePatchAfterConflict({ [key]: value })
          setProxySavedAt((current) => ({
            ...current,
            [key]: String(savedProfile.updated_at || new Date().toISOString()),
          }))
          return true
        } catch (retryError) {
          finalError = retryError
        }
      }
      setPageError(finalError instanceof Error ? finalError.message : String(finalError))
      return false
    }
  }, [config, saveProfile, saveProfilePatchAfterConflict])

  const loadRun = useCallback(async (
    id: string,
    { includeItems = moduleKey !== 'kakao' }: { includeItems?: boolean } = {},
  ) => {
    if (!id) return
    const query = includeItems ? '' : '?include_items=false'
    const response = await apiFetch(`/workbenches/runs/${encodeURIComponent(id)}${query}`)
    const nextRun = normalizeRun(response)
    if (nextRun) setRun(nextRun)
    if (response?.task) setTask(response.task)
    if (moduleKey !== 'kakao' && Array.isArray(response?.items)) setRunItems(response.items)
  }, [moduleKey])

  const loadResults = useCallback(async (id: string) => {
    if (!id) return
    setResultsLoading(true)
    try {
      const response = await apiFetch(`/workbenches/runs/${encodeURIComponent(id)}/results?page=1&page_size=200`)
      const items = normalizeList(response)
      if (items.length > 0 || Number(response?.total || 0) === 0) setRunItems(items)
    } finally {
      setResultsLoading(false)
    }
  }, [])

  useEffect(() => {
    let alive = true
    setSaveState('loading')
    setPageError('')
    Promise.all([
      apiFetch(`/workbenches/${moduleKey}/profile`).catch(() => ({ profile: null })),
      apiFetch(`/workbenches/${moduleKey}/runs/active`).catch(() => ({ run: null })),
      moduleKey === 'upi' ? apiFetch('/workbenches/upi/foarge-credentials').catch(() => ({ total: 0, available: 0, cooldown: 0, invalid: 0, usable: 0, items: [] })) : Promise.resolve(null),
    ]).then(([profileResponse, activeResponse, poolResponse]) => {
      if (!alive) return
      const nextProfile = normalizeProfile(profileResponse)
      const merged = { ...DEFAULT_POST_REGISTRATION_CONFIG, ...DEFAULT_CONFIG[moduleKey], ...(nextProfile?.config || {}) }
      setProfile(nextProfile)
      setConfig(merged)
      if (poolResponse) setFoargePool(poolResponse)
      if (nextProfile?.updated_at) {
        setProxySavedAt({
          registration_proxy_pool: String(nextProfile.updated_at),
          trial_proxy_pool: String(nextProfile.updated_at),
          upi_inout_proxy_pool: String(nextProfile.updated_at),
          upi_promotion_proxy_pool: String(nextProfile.updated_at),
          kakao_kr_proxy_pool: String(nextProfile.updated_at),
          kakao_vn_proxy_pool: String(nextProfile.updated_at),
          gopay_id_proxy_pool: String(nextProfile.updated_at),
          gopay_th_proxy_pool: String(nextProfile.updated_at),
          ideal_nl_proxy_pool: String(nextProfile.updated_at),
          ideal_vn_proxy_pool: String(nextProfile.updated_at),
          gcash_checkout_proxy_pool: String(nextProfile.updated_at),
          gcash_promotion_proxy_pool: String(nextProfile.updated_at),
          paypal_main_proxy_pool: String(nextProfile.updated_at),
          paypal_promotion_proxy_pool: String(nextProfile.updated_at),
        })
      }
      lastSavedRef.current = JSON.stringify(merged)
      setSaveState('saved')
      const active = normalizeRun(activeResponse)
      if (active) {
        setRun(active)
        if (activeResponse?.task) setTask(activeResponse.task)
        loadRun(String(active.id || active.run_id || '')).catch(() => {})
      } else {
        apiFetch(`/workbenches/${moduleKey}/runs?page=1&page_size=1`)
          .then((response) => {
            const latest = normalizeList(response)[0]
            if (latest && alive) {
              setRun(latest)
              loadRun(String(latest.id || latest.run_id || '')).catch(() => {})
            }
          })
          .catch(() => {})
      }
    })
    return () => { alive = false }
  }, [loadRun, moduleKey])

  useEffect(() => {
    if (!['register', 'upi', 'kakao', 'gcash'].includes(moduleKey)) return
    const refreshVisibleInventory = () => {
      if (!document.hidden) void loadEmailInventory()
    }
    refreshVisibleInventory()
    const timer = window.setInterval(refreshVisibleInventory, isInventoryWorkbench ? 30000 : 10000)
    document.addEventListener('visibilitychange', refreshVisibleInventory)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refreshVisibleInventory)
    }
  }, [isInventoryWorkbench, loadEmailInventory, moduleKey])

  useEffect(() => {
    sessionStorage.setItem(`workbench:${moduleKey}:mode`, mode)
  }, [mode, moduleKey])

  useEffect(() => {
    if (saveState !== 'dirty' || runActive) return
    const timer = window.setTimeout(() => saveProfile(), 1000)
    return () => window.clearTimeout(timer)
  }, [config, runActive, saveProfile, saveState])

  useEffect(() => {
    if (!runId) return
    let closed = false
    let inFlight = false
    const poll = async () => {
      if (closed || document.hidden || inFlight) return
      inFlight = true
      try {
        await Promise.all([
          loadRun(runId, { includeItems: false }),
          loadResults(runId),
        ])
      } catch {
        // Keep the last known run state while the backend is busy.
      } finally {
        inFlight = false
      }
    }
    void poll()
    if (TERMINAL_RUN_STATUSES.has(runStatus)) return
    const timer = window.setInterval(poll, 1800)
    const onVisibilityChange = () => {
      if (!document.hidden) void poll()
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
      closed = true
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [loadResults, loadRun, runId, runStatus])

  useEffect(() => {
    if (
      moduleKey !== 'kakao'
      || !runId
      || !TERMINAL_RUN_STATUSES.has(runStatus)
      || refreshedProfileRunRef.current === runId
      || saveState === 'dirty'
    ) return
    refreshedProfileRunRef.current = runId
    apiFetch(`/workbenches/${moduleKey}/profile`)
      .then((response) => {
        const nextProfile = normalizeProfile(response)
        if (!nextProfile) return
        const merged = { ...DEFAULT_POST_REGISTRATION_CONFIG, ...DEFAULT_CONFIG[moduleKey], ...(nextProfile.config || {}) }
        setProfile(nextProfile)
        setConfig(merged)
        lastSavedRef.current = JSON.stringify(merged)
      })
      .catch(() => {})
  }, [moduleKey, runId, runStatus, saveState])

  const startRun = async () => {
    setPageError('')
    if (moduleKey === 'upi' && !upiReadiness.ready) {
      setPageError(upiReadiness.errors.join('；'))
      return
    }
    if (moduleKey === 'ideal' && !idealReadiness.ready) {
      setPageError(idealReadiness.errors.join('；'))
      return
    }
    if (moduleKey === 'gcash' && !gcashReadiness.ready) {
      setPageError(gcashReadiness.errors.join('；'))
      return
    }
    if (moduleKey === 'gopay' && !gopayReadiness.ready) {
      setPageError(gopayReadiness.errors.join('；'))
      return
    }
    if (moduleKey === 'paypal' && !paypalReadiness.ready) {
      setPageError(paypalReadiness.errors.join('；'))
      return
    }
    const requestedRegistrationCount = selectedMailboxes.size || Number(config.count || 1)
    if (moduleKey === 'register' && mode === 'auto_register' && registrationDriver === 'roxy') {
      if (!String(config.roxy_api_base || '').trim()) {
        setPageError(text(language, 'Roxy API 地址不能为空。', 'Roxy API address is required.'))
        return
      }
      const oneProfilePerAccount = Boolean(config.roxy_one_profile_per_account ?? true)
      const hasWorkspace = Boolean(String(config.roxy_workspace_id || '').trim())
      const hasFixedProfile = Boolean(String(config.roxy_profile_id || '').trim())
      if ((oneProfilePerAccount && !hasWorkspace) || (!oneProfilePerAccount && !hasWorkspace && !hasFixedProfile)) {
        setPageError(text(language, 'Roxy 注册需要填写工作区 ID；仅在关闭“一号一环境”并填写固定环境 ID 时可省略。', 'Roxy registration needs a workspace ID unless one-profile-per-account is disabled and a fixed profile ID is configured.'))
        return
      }
    }
    if (moduleKey === 'register' && mode === 'auto_register' && registrationDriver === 'cloak' && !(config.cloak_random_fingerprint ?? true) && !String(config.cloak_fingerprint_seed || '').trim()) {
      setPageError(text(language, '关闭 Cloak 随机指纹后必须填写固定指纹 Seed。', 'A fixed fingerprint seed is required when Cloak random fingerprinting is disabled.'))
      return
    }
    if (moduleKey === 'register' && mode === 'auto_register' && requestedRegistrationCount > Number(emailInventory.available || 0)) {
      setPageError(text(language, `未使用邮箱只剩 ${Number(emailInventory.available || 0)} 个，少于本次注册数量。`, `Only ${Number(emailInventory.available || 0)} unused mailboxes remain, fewer than this run requires.`))
      return
    }
    if (mode === 'existing_accounts' && !isInventoryWorkbench && selectedAccounts.size === 0) {
      setPageError(text(language, '请至少选择一个已有账号。', 'Select at least one account.'))
      return
    }
    if (mode === 'manual_token' && selectedCredentials.size === 0) {
      setPageError(text(language, '请先解析凭证并选择至少一条有效凭证。', 'Parse and select at least one valid credential.'))
      return
    }
    setStarting(true)
    try {
      const runConfig = cloakFreeMode && Number(config.concurrency || 1) !== 1
        ? { ...config, concurrency: 1 }
        : config
      if (runConfig !== config) setConfig(runConfig)
      const savedProfile = await saveProfile(true, runConfig)
      const selectedParsed = parsedCredentials.filter((item) => selectedCredentials.has(item.key))
      const inventoryTarget = Math.max(
        Number(config.account_batch_target || 10),
        isInventoryWorkbench && mode === 'existing_accounts' ? selectedAccounts.size : 0,
      )
      const response = await apiFetch(`/workbenches/${moduleKey}/runs`, {
        method: 'POST',
        body: JSON.stringify({
          entry_mode: mode,
          profile_id: savedProfile?.id || profile?.id,
          client_request_id: crypto.randomUUID(),
          concurrency: Number(runConfig.concurrency || 1),
          count: Number(isInventoryWorkbench && mode === 'existing_accounts' ? inventoryTarget : moduleKey === 'register' && mode === 'auto_register' && selectedMailboxes.size ? selectedMailboxes.size : config.count || 1),
          account_ids: mode === 'existing_accounts' ? Array.from(selectedAccounts) : undefined,
          account_batch_target: isInventoryWorkbench && mode === 'existing_accounts' ? inventoryTarget : undefined,
          account_scan_limit: isInventoryWorkbench ? accountScanLimit : undefined,
          smart_account_refill: isInventoryWorkbench ? smartAccountRefill : undefined,
          credential_text: mode === 'manual_token' ? selectedParsed.map((item) => item.raw).join('\n') : undefined,
          inputs: moduleKey === 'register' && mode === 'auto_register' && selectedMailboxes.size
            ? Array.from(selectedMailboxes.values()).map((item) => ({ email: item.email, mailbox_source: item.source, mailbox_id: item.id }))
            : mode === 'manual_token'
            ? selectedParsed.map((item) => ({ credential_input_id: item.credentialInputId, fingerprint: item.fingerprint, value: item.raw }))
            : undefined,
          options: runConfig,
        }),
      })
      const nextRun = normalizeRun(response)
      setRun(nextRun)
      setTask(response?.task || null)
      setRunItems([])
      if (nextRun?.id || nextRun?.run_id) loadRun(String(nextRun.id || nextRun.run_id)).catch(() => {})
      if (moduleKey === 'register' || moduleKey === 'upi' || moduleKey === 'kakao' || moduleKey === 'gcash') void loadEmailInventory()
    } catch (caught) {
      setPageError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setStarting(false)
    }
  }

  const cancelRun = async () => {
    if (!runId) return
    setRunActionLoading(true)
    try {
      const response = await apiFetch(`/workbenches/runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST' })
      setRun(normalizeRun(response))
      if (response?.task) setTask(response.task)
    } finally {
      setRunActionLoading(false)
    }
  }

  const retryFailed = async () => {
    if (!runId) return
    setRunActionLoading(true)
    try {
      if (moduleKey === 'paypal') await saveProfile(true, config)
      const response = await apiFetch(`/workbenches/runs/${encodeURIComponent(runId)}/retry-failed`, { method: 'POST' })
      const nextRun = normalizeRun(response)
      setRun(nextRun)
      if (response?.task) setTask(response.task)
      setRunItems([])
      setSelectedProgressItemId('')
      setSelectedExternalProgressItem(null)
      setLogAccountScope('all')
      const nextId = String(nextRun?.id || nextRun?.run_id || '')
      if (nextId) loadRun(nextId).catch(() => {})
    } finally {
      setRunActionLoading(false)
    }
  }

  const adoptCreatedRun = (response: any) => {
    const nextRun = normalizeRun(response)
    setRun(nextRun)
    setTask(response?.task || null)
    setRunItems([])
    setSelectedProgressItemId('')
    setSelectedExternalProgressItem(null)
    setUpiCodexByAccount({})
    setLogAccountScope('all')
    const nextId = String(nextRun?.id || nextRun?.run_id || '')
    if (nextId) loadRun(nextId).catch(() => {})
  }

  const runEntryMode = String(run?.entry_mode || mode) as WorkbenchEntryMode
  const stages = getStages(moduleKey, runEntryMode)
  const runPaymentConfig = run?.config_snapshot?.api_payment
  const paymentEnabledForRun = Boolean(
    runPaymentConfig && typeof runPaymentConfig === 'object'
      ? runPaymentConfig.enabled
      : config.api_payment?.enabled,
  )
  const runCodexConfig = run?.config_snapshot?.codex_followup
  const codexEnabledForRun = Boolean(
    runCodexConfig && typeof runCodexConfig === 'object'
      ? runCodexConfig.enabled
      : config.codex_followup?.enabled,
  )
  const paypalLegacyRun = moduleKey === 'paypal'
    && Boolean(run)
    && !String(run?.config_snapshot?.paypal_flow_build || '').trim()
  const currentRunItems = runId
    ? runItems.filter((item) => String(item?.run_id || '') === runId)
    : runItems
  const progressItems = currentRunItems.length > 0 ? currentRunItems : runItems
  const runningItems = progressItems.filter((item) => {
    const status = String(item?.status || '')
    return !TERMINAL_RUN_STATUSES.has(status) && Boolean(item?.started_at || ['running', 'claimed'].includes(status))
  })
  const activeProgressItems = (
    runningItems.length > 0
      ? runningItems
      : runActive
        ? progressItems.filter((item) => !TERMINAL_RUN_STATUSES.has(String(item?.status || '')))
        : []
  ).slice(0, Math.max(1, Number(run?.concurrency || config.concurrency || 1)))
  const kakaoRunningProgressItems = runningItems.slice(
    0,
    Math.max(1, Number(run?.concurrency || config.concurrency || 1)),
  )
  const selectedProgressItem = progressItems.find(
    (item) => String(item?.id || item?.run_item_id || '') === selectedProgressItemId,
  ) || (
    ['upi', 'kakao', 'gcash'].includes(moduleKey) && selectedProgressItemId
      ? selectedExternalProgressItem
      : null
  )
  const fallbackActiveItem = selectedProgressItem
    || progressItems.find((item) => !TERMINAL_RUN_STATUSES.has(String(item.status || '')))
    || (run?.current_item && typeof run.current_item === 'object' ? run.current_item : null)
    || progressItems[0]
    || null
  const activeItem = moduleKey === 'kakao'
    ? kakaoRunningProgressItems[0] || null
    : fallbackActiveItem
  const activeUpiProgress = moduleKey === 'upi' && activeItem
    ? buildUpiProgress(activeItem, {
        now,
        paymentEnabled: paymentEnabledForRun,
        codexEnabled: codexEnabledForRun,
        codex: upiCodexByAccount[String(activeItem?.account_id || runItemResult(activeItem).account_id || '')],
      })
    : null
  const activeKakaoProgress = moduleKey === 'kakao' && activeItem
    ? buildKakaoProgress(activeItem, {
        paymentEnabled: paymentEnabledForRun,
        codexEnabled: codexEnabledForRun,
        codex: upiCodexByAccount[String(activeItem?.account_id || runItemResult(activeItem).account_id || '')],
      })
    : null
  const activeGcashProgress = moduleKey === 'gcash' && activeItem
    ? buildGcashProgress(activeItem, {
        codexEnabled: codexEnabledForRun,
        codex: upiCodexByAccount[String(activeItem?.account_id || runItemResult(activeItem).account_id || '')],
      })
    : null
  const itemResult = activeItem?.result && typeof activeItem.result === 'object'
    ? activeItem.result
    : activeItem?.result_summary_json && typeof activeItem.result_summary_json === 'object'
      ? activeItem.result_summary_json
      : {}
  const activeItemStatus = String(activeItem?.status || runStatus || '')
  const persistedFailureStage = ['failed', 'cancelled', 'interrupted'].includes(activeItemStatus) ? itemResult.failed_stage || itemResult.last_stage : ''
  let currentStage = activeUpiProgress?.currentStage || activeKakaoProgress?.currentStage || activeGcashProgress?.currentStage || normalizeWorkbenchStage(persistedFailureStage || activeItem?.stage || run?.current_stage || task?.stage || run?.stage || stages[0], moduleKey)
  if (moduleKey === 'upi' && !stages.includes(currentStage)) {
    if (activeItemStatus === 'succeeded') currentStage = 'upi_complete'
    else if (itemResult.postflight_plan) currentStage = 'upi_plus_recheck'
    else if (itemResult.payment_task_id || itemResult.remote_status) currentStage = 'upi_api_payment'
    else if (itemResult.link_expires_at) currentStage = 'upi_api_payment'
    else if (itemResult.url || itemResult.link || itemResult.long_link) currentStage = 'upi_generate_link'
    else currentStage = 'upi_generate_link'
  }
  if (moduleKey !== 'upi' && !stages.includes(currentStage)) {
    if (activeItemStatus === 'succeeded' || activeItemStatus === 'partially_succeeded') currentStage = stages[stages.length - 1]
    else if (activeItemStatus === 'failed') currentStage = ['pix', 'ideal', 'paypal'].includes(moduleKey) ? 'extracting' : mode === 'manual_token' ? 'parse_credentials' : 'registering'
    else currentStage = stages[0]
  }
  const total = Number(run?.total || task?.total || progressItems.length || 0)
  const success = progressItems.length > 0
    ? progressItems.filter((item) => String(item?.status || '') === 'succeeded').length
    : Number(run?.success_count ?? run?.success ?? task?.success ?? 0)
  const failed = progressItems.length > 0
    ? progressItems.filter((item) => String(item?.status || '') === 'failed').length
    : Number(run?.error_count ?? run?.failed_count ?? task?.error_count ?? 0)
  const completed = progressItems.length > 0
    ? Math.min(total || progressItems.length, progressItems.filter((item) => TERMINAL_RUN_STATUSES.has(String(item?.status || ''))).length)
    : Math.min(total || success + failed, success + failed)
  const progressPercent = total > 0 ? Math.round((completed / total) * 100) : runStatus === 'succeeded' ? 100 : 0
  const selectedProgressPercent = activeItem
    ? activeUpiProgress?.progress ?? activeKakaoProgress?.progress ?? activeGcashProgress?.progress ?? itemProgressPercent(activeItem, moduleKey, stages)
    : progressPercent
  const codexProgressVisible = currentStage === 'upi_codex_followup' || currentStage === 'kakao_codex_followup' || currentStage === 'gcash_codex_followup'
  const activeCodexStatus = activeUpiProgress?.codexStatus || activeKakaoProgress?.codexStatus || activeGcashProgress?.codexStatus || 'not_run'
  const codexProgressRunning = codexProgressVisible && ['queued', 'running'].includes(activeCodexStatus)
  const codexProgressFailed = codexProgressVisible && ['failed', 'deactivated'].includes(activeCodexStatus)
  const progressHeadline = activeGcashProgress
    ? text(language, activeGcashProgress.labelZh, activeGcashProgress.labelEn)
    : codexProgressVisible
    ? codexProgressLabel(activeCodexStatus, language)
    : statusLabel(activeItemStatus || runStatus, language)
  const progressAccountItem = moduleKey === 'register' ? selectedProgressItem : activeItem
  const selectedProgressAccount = String(
    progressAccountItem?.email
    || progressAccountItem?.account_email
    || progressAccountItem?.subject
    || '',
  )
  const displayedAccountProgressItems = moduleKey === 'kakao'
    ? kakaoRunningProgressItems
    : moduleKey === 'gopay'
      ? activeProgressItems.length > 0
        ? activeProgressItems
        : selectedProgressItem
          ? [selectedProgressItem]
          : activeItem
            ? [activeItem]
            : []
    : selectedProgressItem
      ? [selectedProgressItem]
      : activeProgressItems.length > 0
        ? activeProgressItems
        : activeItem
          ? [activeItem]
          : []
  const runningCount = runningItems.length
  const waitingCount = runActive ? Math.max(0, total - completed - runningCount) : 0
  const displayedProgressPercent = moduleKey === 'register' ? progressPercent : selectedProgressPercent
  const displayedProgressValue = moduleKey === 'register'
    ? `${completed}/${total || progressItems.length || 0} · ${progressPercent}%`
    : `${selectedProgressPercent}%`
  const displayedProgressHeadline = moduleKey === 'register'
    ? statusLabel(runStatus, language)
    : progressHeadline
  const displayedProgressStatus = moduleKey === 'register' ? runStatus : activeItemStatus
  const displayedStartedAt = moduleKey === 'register' ? run?.started_at : activeItem?.started_at || run?.started_at
  const displayedFinishedAt = moduleKey === 'register'
    ? effectiveFinishedAt(runStatus, run?.finished_at, run?.updated_at)
    : effectiveFinishedAt(activeItemStatus || runStatus, activeItem?.finished_at || run?.finished_at, activeItem?.updated_at || run?.updated_at)
  const displayedDurationActive = moduleKey === 'register'
    ? runActive
    : runActive || Boolean(activeItem && !TERMINAL_RUN_STATUSES.has(activeItemStatus))
  useEffect(() => {
    if (progressItems.length === 0) {
      if (selectedProgressItem) return
      if (selectedProgressItemId) setSelectedProgressItemId('')
      return
    }
    if (selectedProgressItem) return
    if (moduleKey === 'register' || moduleKey === 'kakao' || moduleKey === 'upi' || moduleKey === 'gcash') {
      if (selectedProgressItemId) setSelectedProgressItemId('')
      return
    }
    const next = progressItems.find(
      (item) => !TERMINAL_RUN_STATUSES.has(String(item?.status || '')),
    ) || progressItems[0]
    setSelectedProgressItemId(String(next?.id || next?.run_item_id || ''))
  }, [moduleKey, progressItems, selectedProgressItem, selectedProgressItemId])

  const selectProgressItem = (item: any | null, itemId?: string) => {
    const nextId = String(itemId || item?.id || item?.run_item_id || '')
    if (nextId) {
      setSelectedProgressItemId(nextId)
      if (['upi', 'kakao', 'gcash'].includes(moduleKey)) setSelectedExternalProgressItem(item)
      setLogAccountScope('selected')
      window.requestAnimationFrame(() => logPanelRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }))
    } else if (moduleKey !== 'upi') {
      setSelectedProgressItemId('')
      setLogAccountScope('all')
    }
  }

  const paypalCountry = String(config.paypal_billing_country || 'JP').toUpperCase()
  const paypalCurrency = PAYPAL_COUNTRY_CURRENCIES[paypalCountry] || 'USD'
  const paypalDisplayedCountry = paypalOaicsOnly ? 'DE' : paypalCountry
  const paypalDisplayedCurrency = paypalOaicsOnly ? 'EUR' : paypalCurrency

  return (
    <div className="workbench-page space-y-5 text-[15px]">
      <div className="sticky top-0 z-30 -mx-3 border-b border-[var(--border)] bg-[var(--bg-base)]/95 px-3 pb-3 pt-1 backdrop-blur-xl">
        <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-start">
          <div className="min-w-0 w-full sm:flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="whitespace-nowrap text-2xl font-semibold text-[var(--text-primary)]">{text(language, meta.titleZh, meta.titleEn)}</h1>
              <Badge variant="secondary">{manifest.key.toUpperCase()}</Badge>
              {moduleKey === 'register' ? <Badge variant={Number(emailInventory.available || 0) > 0 ? 'success' : 'danger'}><Mail className="mr-1 h-3 w-3" />{text(language, `未使用邮箱 ${Number(emailInventory.available || 0)}`, `${Number(emailInventory.available || 0)} unused mailboxes`)}</Badge> : null}
              {isInventoryWorkbench ? <Badge variant={Number(workbenchInventory?.accounts?.unused_free || 0) > 0 ? 'success' : 'warning'}>{text(language, `范围内 Free ${Number(workbenchInventory?.accounts?.unused_free || 0)}`, `${Number(workbenchInventory?.accounts?.unused_free || 0)} Free in window`)}</Badge> : null}
              {moduleKey === 'upi' ? <Badge variant={Number(workbenchInventory?.accounts?.banned_total || 0) > 0 ? 'danger' : 'secondary'}>{text(language, `已封禁 ${Number(workbenchInventory?.accounts?.banned_total || 0)}`, `${Number(workbenchInventory?.accounts?.banned_total || 0)} banned`)}</Badge> : null}
              {isInventoryWorkbench ? <Badge variant={Number(workbenchInventory?.mailboxes?.available || 0) > 0 ? 'success' : 'danger'}><Mail className="mr-1 h-3 w-3" />{text(language, `补号邮箱 ${Number(workbenchInventory?.mailboxes?.available || 0)}`, `${Number(workbenchInventory?.mailboxes?.available || 0)} refill mailboxes`)}</Badge> : null}
              {run ? <Badge variant={statusVariant(runStatus)}>{statusLabel(runStatus, language)}</Badge> : null}
              {paypalLegacyRun ? (
                <Badge
                  variant="warning"
                  title={text(language, '该记录由旧版流程生成；重试时会使用当前 PayPal 配置。', 'Created by the legacy flow; retry uses the current PayPal profile.')}
                >
                  {text(language, '旧版历史', 'Legacy history')}
                </Badge>
              ) : null}
            </div>
            <p className="mt-1.5 text-sm leading-6 text-[var(--text-muted)]">{text(language, meta.descriptionZh, meta.descriptionEn)}</p>
          </div>
          <div className="flex w-full flex-wrap items-center justify-between gap-2 sm:w-auto sm:justify-end">
            <SaveIndicator state={saveState} updatedAt={profile?.updated_at} language={language} onRetry={() => saveProfile(true).catch(() => {})} />
            {!isInventoryWorkbench ? runActive ? (
              <Button variant="destructive" size="sm" onClick={cancelRun} disabled={runActionLoading}>
                {runActionLoading ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <CircleStop className="mr-1.5 h-3.5 w-3.5" />}
                {text(language, '停止任务', 'Stop run')}
              </Button>
            ) : (
              <Button size="sm" onClick={startRun} disabled={startDisabled}>
                {starting ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Play className="mr-1.5 h-3.5 w-3.5" />}
                {text(language, meta.actionZh, meta.actionEn)}
              </Button>
            ) : null}
            {run && failed > 0 && !runActive ? (
              <Button variant="outline" size="sm" onClick={retryFailed} disabled={runActionLoading}>
                <RotateCcw className="mr-1.5 h-3.5 w-3.5" />{text(language, '重试失败项', 'Retry failed')}
              </Button>
            ) : null}
          </div>
        </div>
      </div>

      <ModeSwitch
        mode={mode}
        modes={availableModes}
        onChange={setMode}
        disabled={runActive}
        language={language}
        moduleKey={moduleKey}
        upiLibraryMode="existing_accounts"
      />

      {pageError ? (
        <div className="flex items-start gap-2 rounded-lg border border-red-500/25 bg-red-500/10 px-3 py-2.5 text-xs text-red-500">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
          <span className="break-words">{pageError}</span>
          <button type="button" onClick={() => setPageError('')} className="ml-auto"><X className="h-4 w-4" /></button>
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-4">
        {isInventoryWorkbench ? (
          <Card>
            <div className="flex flex-wrap items-center gap-3 border-b border-[var(--border)] pb-3">
              <div className="min-w-0 flex-1">
                <h2 className="text-base font-semibold text-[var(--text-primary)]">{mode === 'manual_token' ? text(language, '手动多 AT 输入', 'Manual token input') : text(language, '账号调度与运行配置', 'Account scheduling and run configuration')}</h2>
                <p className="mt-0.5 text-xs text-[var(--text-muted)]">{mode === 'manual_token' ? text(language, `解析并选择凭证后直接进入${activityWorkbenchName(moduleKey, language)}流程。`, `Parse and select credentials before starting the ${activityWorkbenchName(moduleKey, language)} flow.`) : text(language, '只检查最新账号范围，从新到旧挑选 Free；Plus/失效账号跳过，范围内不足时动态补号。', 'Inspect only the newest account window, select Free accounts newest-first, skip Plus/invalid accounts, and refill shortages dynamically.')}</p>
              </div>
              {runActive ? <Badge variant="warning">{text(language, '当前使用配置快照', 'Using run snapshot')}</Badge> : null}
            </div>

            {mode === 'manual_token' ? (
              <div className="mt-4">
                <ManualCredentialPanel value={manualValue} onChange={setManualValue} parsed={parsedCredentials} selected={selectedCredentials} onParsed={setParsedCredentials} onSelectedChange={setSelectedCredentials} disabled={runActive} language={language} />
                <div className="mt-3 flex justify-end">{runActive ? <Button variant="destructive" size="sm" onClick={cancelRun} disabled={runActionLoading || runStopping} className="w-full sm:w-auto">{runActionLoading || runStopping ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <CircleStop className="mr-1.5 h-3.5 w-3.5" />}{runStopping ? text(language, moduleKey === 'kakao' ? '等待运行中流程完成' : '正在停止', moduleKey === 'kakao' ? 'Waiting for running flows' : 'Stopping') : text(language, '停止当前任务', 'Stop current run')}</Button> : <Button size="sm" onClick={startRun} disabled={startDisabled} className="w-full sm:w-auto">{starting ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Play className="mr-1.5 h-3.5 w-3.5" />}{text(language, meta.actionZh, meta.actionEn)}</Button>}</div>
              </div>
            ) : (
              <>
                <div className="mt-4 grid items-end gap-3 lg:grid-cols-[minmax(260px,1.4fr)_110px_130px_150px_minmax(190px,1fr)_auto]">
                  <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2.5">
                    <div className="flex flex-wrap items-center gap-1.5"><Badge variant="success">{text(language, '最新优先', 'Newest first')}</Badge>{['kakao', 'gcash'].includes(moduleKey) && selectedAccounts.size > 0 ? <Badge variant="default">{text(language, `历史优先 ${selectedAccounts.size}`, `${selectedAccounts.size} history first`)}</Badge> : null}<Badge variant="secondary">{text(language, `最多检查 ${accountScanLimit}`, `Scan at most ${accountScanLimit}`)}</Badge><Badge variant={eligibleAccountTotal > 0 ? 'default' : 'warning'}>{text(language, `范围内候选 ${eligibleAccountTotal}`, `${eligibleAccountTotal} in window`)}</Badge><Badge variant={smartAccountRefill ? 'default' : 'secondary'}>{smartAccountRefill ? text(language, '不足时动态补号', 'Refill shortages') : text(language, '不补号', 'No refill')}</Badge></div>
                    <div className="mt-1 text-[11px] text-[var(--text-muted)]">{text(language, `已查看最新 ${scannedAccountTotal} 个：可用 ${eligibleAccountTotal}；失效标记 ${Number(workbenchInventory?.accounts?.invalid_in_window || 0)}（其中 Free ${Number(workbenchInventory?.accounts?.invalid_free_in_window || 0)}）；Plus/订阅标记 ${Number(workbenchInventory?.accounts?.subscribed_in_window || 0)}`, `Newest ${scannedAccountTotal}: ${eligibleAccountTotal} eligible; ${Number(workbenchInventory?.accounts?.invalid_in_window || 0)} marked invalid (${Number(workbenchInventory?.accounts?.invalid_free_in_window || 0)} Free); ${Number(workbenchInventory?.accounts?.subscribed_in_window || 0)} marked Plus/subscribed`)}</div>
                  </div>
                  <div><FieldLabel>{text(language, '并发', 'Concurrency')}</FieldLabel><input type="number" min="1" max={workbenchConcurrencyLimit} value={Math.max(1, Math.min(workbenchConcurrencyLimit, Number(config.concurrency || 1)))} disabled={runActive} onChange={(event) => updateInventoryConcurrency(Number(event.target.value))} className="control-surface" /></div>
                  <div><FieldLabel>{text(language, '本次 Free 目标', 'Free target')}</FieldLabel><input type="number" min="1" max="1000" value={config.account_batch_target || 10} disabled={runActive} onChange={(event) => updateConfig('account_batch_target', Number(event.target.value))} className="control-surface" /></div>
                  <div><FieldLabel>{text(language, '最新账号检查上限', 'Newest scan limit')}</FieldLabel><input type="number" min="1" max="1000000" value={accountScanLimit} disabled={runActive} onChange={(event) => updateConfig('account_scan_limit', Math.max(1, Number(event.target.value)))} className="control-surface" /></div>
                  <button type="button" role="switch" aria-checked={smartAccountRefill} disabled={runActive} onClick={() => updateConfig('smart_account_refill', !smartAccountRefill)} className="flex h-10 items-center gap-3 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 text-left disabled:opacity-60"><span className="min-w-0 flex-1"><span className="block text-xs font-semibold text-[var(--text-primary)]">{text(language, '智能补号', 'Smart refill')}</span><span className="block truncate text-[11px] text-[var(--text-muted)]">{smartAccountRefill ? text(language, '库存不足时注册', 'Register when short') : text(language, '仅现有库存', 'Existing only')}</span></span><span className={cn('relative h-6 w-11 shrink-0 rounded-full', smartAccountRefill ? 'bg-[var(--accent)]' : 'bg-[var(--border)]')}><span className={cn('absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform', smartAccountRefill ? 'translate-x-5' : 'translate-x-0.5')} /></span></button>
                  {runActive ? <Button variant="destructive" size="sm" onClick={cancelRun} disabled={runActionLoading || runStopping} className="h-10 w-full md:w-auto">{runActionLoading || runStopping ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <CircleStop className="mr-1.5 h-3.5 w-3.5" />}{runStopping ? text(language, moduleKey === 'kakao' ? '等待运行中流程完成' : '正在停止', moduleKey === 'kakao' ? 'Waiting for running flows' : 'Stopping') : text(language, '停止', 'Stop')}</Button> : <Button size="sm" onClick={startRun} disabled={startDisabled} className="h-10 w-full md:w-auto">{starting ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Play className="mr-1.5 h-3.5 w-3.5" />}{text(language, meta.actionZh, meta.actionEn)}</Button>}
                </div>
                <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2 text-xs text-[var(--text-secondary)]">
                  <Route className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                  <span className="font-semibold text-[var(--text-primary)]">{text(language, '调度规则', 'Scheduling rule')}</span>
                  <span>{text(language, `${selectedAccounts.size > 0 ? `历史勾选 ${selectedAccounts.size} 个优先 → ` : ''}账号库按新到旧补足 → Plus/失效跳过 → 收集 ${effectiveAccountBatchTarget} 个 Free → ${smartAccountRefill ? '缺口动态注册补齐' : '不足即停止'}；并发 ${Number(config.concurrency || 1)}`, `${selectedAccounts.size > 0 ? `${selectedAccounts.size} history selections first → ` : ''}fill from the account library newest-first → skip Plus/invalid → collect ${effectiveAccountBatchTarget} Free → ${smartAccountRefill ? 'register to fill shortages' : 'stop when short'}; concurrency ${Number(config.concurrency || 1)}`)}</span>
                </div>
              </>
            )}

            <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5">
              <CompactProxyPoolRow compact label={text(language, '补号代理', 'Refill proxy')} description={text(language, '动态注册使用', 'Dynamic registration')} routeLabel={text(language, `动态注册 → ${moduleKey === 'gcash' ? 'GCash' : moduleKey === 'kakao' ? '韩国' : 'UPI'} 提链`, `Dynamic registration → ${moduleKey === 'gcash' ? 'GCash' : moduleKey === 'kakao' ? 'Kakao' : 'UPI'} link`)} value={String(config.registration_proxy_pool || '')} savedAt={proxySavedAt.registration_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="http://user:pass@host:port" language={language} testKind="registration" onSave={(value) => saveProxyPool('registration_proxy_pool', value)} />
              {moduleKey === 'upi' ? <>
                <CompactProxyPoolRow compact label={text(language, '印度代理池', 'India proxy pool')} description={text(language, '入口与出口共用', 'Shared ingress and egress')} routeLabel={text(language, '印度入口 + 印度出口', 'India ingress + India egress')} value={String(config.upi_inout_proxy_pool || '')} savedAt={proxySavedAt.upi_inout_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="socks5h://user:pass@india-host:port" language={language} testKind="inout" onSave={(value) => saveProxyPool('upi_inout_proxy_pool', value)} />
                <CompactProxyPoolRow compact label={text(language, '中间段代理池', 'Middle proxy pool')} description="Promotion / Middle" routeLabel="Promotion / Middle" value={String(config.upi_promotion_proxy_pool || '')} savedAt={proxySavedAt.upi_promotion_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="socks5h://user:pass@other-host:port" language={language} testKind="promotion" onSave={(value) => saveProxyPool('upi_promotion_proxy_pool', value)} />
                <UpiServiceDialogRow compact kind="foarge" value={config.api_payment || {}} savedAt={proxySavedAt.api_payment || profile?.updated_at} disabled={runActive} language={language} foargePool={foargePool} onFoargePoolChange={setFoargePool} onSave={(value) => saveSettingsSection('api_payment', value)} />
                <UpiServiceDialogRow compact kind="codex" value={config.codex_followup || {}} savedAt={proxySavedAt.codex_followup || profile?.updated_at} disabled={runActive} language={language} onSave={(value) => saveSettingsSection('codex_followup', value)} />
              </> : moduleKey === 'kakao' ? <>
                <CompactProxyPoolRow compact label={text(language, '韩国 KR 代理池', 'Korea KR proxy pool')} description={text(language, 'Checkout、Provider、Approve 共用', 'Shared by checkout, provider, and approve')} routeLabel="KR 出口 + ChatGPT /me" value={String(config.kakao_kr_proxy_pool || '')} savedAt={proxySavedAt.kakao_kr_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="http://user:pass@kr-host:port" language={language} testKind="kakao_kr" onSave={(value) => saveProxyPool('kakao_kr_proxy_pool', value)} />
                <CompactProxyPoolRow compact label={text(language, '越南 VN 代理池', 'Vietnam VN proxy pool')} description={text(language, 'Promotion 中间段使用', 'Used for the promotion stage')} routeLabel="VN Promotion 出口" value={String(config.kakao_vn_proxy_pool || '')} savedAt={proxySavedAt.kakao_vn_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="http://user:pass@vn-host:port" language={language} testKind="kakao_vn" onSave={(value) => saveProxyPool('kakao_vn_proxy_pool', value)} />
                <UpiServiceDialogRow compact kind="kakao" value={config.api_payment || {}} savedAt={proxySavedAt.api_payment || profile?.updated_at} disabled={runActive} language={language} onSave={(value) => saveSettingsSection('api_payment', value)} />
                <UpiServiceDialogRow compact kind="codex" value={config.codex_followup || {}} savedAt={proxySavedAt.codex_followup || profile?.updated_at} disabled={runActive} language={language} onSave={(value) => saveSettingsSection('codex_followup', value)} />
              </> : moduleKey === 'gcash' ? <>
                <CompactProxyPoolRow compact label={text(language, '菲律宾 Checkout 代理池', 'Philippines checkout proxy pool')} description={text(language, 'Checkout、账单同步、GCash 提交与扫码解析全程复用', 'Reused for checkout, billing sync, GCash submission, and QR resolution')} routeLabel="PH Checkout + Billing + GCash QR" value={String(config.gcash_checkout_proxy_pool || '')} savedAt={proxySavedAt.gcash_checkout_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="http://user:pass@ph-host:port" language={language} testKind="direct_card_ph" onSave={(value) => saveProxyPool('gcash_checkout_proxy_pool', value)} />
                <CompactProxyPoolRow compact label={text(language, 'Promotion 代理池', 'Promotion proxy pool')} description={text(language, '优惠更新阶段使用', 'Used for the promotion update stage')} routeLabel="Promotion" value={String(config.gcash_promotion_proxy_pool || '')} savedAt={proxySavedAt.gcash_promotion_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="http://user:pass@host:port" language={language} testKind="promotion" onSave={(value) => saveProxyPool('gcash_promotion_proxy_pool', value)} />
                <UpiServiceDialogRow compact kind="codex" value={config.codex_followup || {}} savedAt={proxySavedAt.codex_followup || profile?.updated_at} disabled={runActive} language={language} onSave={(value) => saveSettingsSection('codex_followup', value)} />
              </> : <>
                <CompactProxyPoolRow compact label={text(language, '荷兰 NL 代理池', 'Netherlands NL proxy pool')} description={text(language, 'Checkout、Provider、Approve 共用', 'Shared by checkout, provider, and approve')} routeLabel="NL Checkout / Provider / Approve" value={String(config.ideal_nl_proxy_pool || '')} savedAt={proxySavedAt.ideal_nl_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="http://user-region-NL-session-id:pass@host:port" language={language} testKind="ideal_nl" onSave={(value) => saveProxyPool('ideal_nl_proxy_pool', value)} />
                <CompactProxyPoolRow compact label={text(language, '越南 VN 优惠代理池', 'Vietnam VN promotion pool')} description={text(language, '只用于 Promotion 优惠阶段', 'Used only for the promotion discount stage')} routeLabel="VN Promotion" value={String(config.ideal_vn_proxy_pool || '')} savedAt={proxySavedAt.ideal_vn_proxy_pool || profile?.updated_at} disabled={runActive} placeholder="http://user-region-VN-session-id:pass@host:port" language={language} testKind="ideal_vn" onSave={(value) => saveProxyPool('ideal_vn_proxy_pool', value)} />
                <IdealPaymentApiRow compact value={config.api_payment || {}} savedAt={proxySavedAt.api_payment || profile?.updated_at} language={language} />
              </>}
            </div>

            {moduleKey === 'upi' ? (
              <div className={cn('mt-3 rounded-lg border px-3 py-2.5', upiReadiness.ready ? 'border-emerald-500/25 bg-emerald-500/[0.05]' : 'border-red-500/25 bg-red-500/[0.05]')}>
                <div className="flex items-center gap-2">
                  {upiReadiness.ready ? <CheckCircle2 className="h-4 w-4 text-emerald-500" /> : <AlertCircle className="h-4 w-4 text-red-500" />}
                  <span className="text-xs font-semibold text-[var(--text-primary)]">{upiReadiness.ready ? text(language, '运行配置已就绪', 'Run configuration is ready') : text(language, '运行配置尚未就绪', 'Run configuration is not ready')}</span>
                  <Badge variant={upiReadiness.ready ? 'success' : 'danger'} className="ml-auto">{upiReadiness.ready ? text(language, '可以启动', 'Ready') : text(language, `${upiReadiness.errors.length} 项缺失`, `${upiReadiness.errors.length} missing`)}</Badge>
                </div>
                {upiReadiness.errors.length > 0 ? <div className="mt-2 grid gap-1 text-[11px] text-red-400">{upiReadiness.errors.map((message) => <div key={message}>• {message}</div>)}</div> : null}
                {upiReadiness.warnings.length > 0 ? <div className="mt-2 grid gap-1 text-[11px] text-amber-400">{upiReadiness.warnings.map((message) => <div key={message}>• {message}</div>)}</div> : null}
              </div>
            ) : null}

            {moduleKey === 'gopay' ? (
              <div className={cn('mt-3 rounded-lg border px-3 py-2.5', gopayReadiness.ready ? 'border-emerald-500/25 bg-emerald-500/[0.05]' : 'border-red-500/25 bg-red-500/[0.05]')}>
                <div className="flex items-center gap-2">
                  {gopayReadiness.ready ? <CheckCircle2 className="h-4 w-4 text-emerald-500" /> : <AlertCircle className="h-4 w-4 text-red-500" />}
                  <span className="text-xs font-semibold text-[var(--text-primary)]">{gopayReadiness.ready ? text(language, 'GoPay 配置已就绪', 'GoPay configuration is ready') : text(language, 'GoPay 配置尚未就绪', 'GoPay configuration is not ready')}</span>
                  <Badge variant={gopayReadiness.ready ? 'success' : 'danger'} className="ml-auto">{gopayReadiness.ready ? text(language, '可以启动', 'Ready') : text(language, `${gopayReadiness.errors.length} 项缺失`, `${gopayReadiness.errors.length} missing`)}</Badge>
                </div>
                {gopayReadiness.errors.length > 0 ? <div className="mt-2 grid gap-1 text-[11px] text-red-400">{gopayReadiness.errors.map((message) => <div key={message}>• {message}</div>)}</div> : null}
              </div>
            ) : moduleKey === 'kakao' ? (
              <div className="mt-3 flex flex-wrap items-center gap-3 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <div className="text-xs font-semibold text-[var(--text-primary)]">{text(language, '订阅管理', 'Subscription management')}</div>
                  <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, '支付 API 不执行自动取消；这里保留手动验证和取消入口用于需要时处理。', 'Payment APIs do not cancel automatically; manual verification and cancellation remain available when needed.')}</div>
                </div>
                <SubscriptionCancelDialog disabled={runActive} language={language} />
              </div>
            ) : null}

            <button type="button" onClick={() => setAdvancedOpen((value) => !value)} className="mt-3 flex w-full items-center gap-2 rounded-lg border border-[var(--border)] px-3 py-2 text-left text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"><Settings2 className="h-4 w-4" /><span>{text(language, '高级运行选项', 'Advanced run options')}</span><ChevronDown className={cn('ml-auto h-4 w-4 transition-transform', advancedOpen && 'rotate-180')} /></button>
            {advancedOpen ? <div className="mt-3 grid gap-3 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] p-3 sm:grid-cols-2 xl:grid-cols-4">
              {moduleKey === 'upi' ? <div><FieldLabel>{text(language, '账单模式', 'Billing mode')}</FieldLabel><select value={config.upi_billing_mode || 'trial'} disabled={runActive} onChange={(event) => updateConfig('upi_billing_mode', event.target.value)} className="control-surface"><option value="trial">0 INR · Mode5</option></select></div> : moduleKey === 'kakao' ? <>
                <div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="100" value={config.kakao_max_attempts || 5} disabled={runActive} onChange={(event) => updateConfig('kakao_max_attempts', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '候选预检并发', 'Preflight workers')}</FieldLabel><input type="number" min="1" max="8" value={config.kakao_preflight_workers || 3} disabled={runActive} onChange={(event) => updateConfig('kakao_preflight_workers', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, 'Approve 并发出口', 'Approve workers')}</FieldLabel><input type="number" min="1" max="12" value={config.kakao_approve_workers || 6} disabled={runActive} onChange={(event) => updateConfig('kakao_approve_workers', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, 'Nicepay 轮询秒数', 'Nicepay poll seconds')}</FieldLabel><input type="number" min="15" max="300" value={config.kakao_poll_timeout || 45} disabled={runActive} onChange={(event) => updateConfig('kakao_poll_timeout', Number(event.target.value))} className="control-surface" /></div>
              </> : moduleKey === 'gcash' ? <>
                <div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="10" value={config.gcash_max_attempts || 3} disabled={runActive} onChange={(event) => updateConfig('gcash_max_attempts', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '等待扫码到账（秒）', 'Payment wait timeout (s)')}</FieldLabel><input type="number" min="60" max="7200" value={config.gcash_payment_timeout || 3600} disabled={runActive} onChange={(event) => updateConfig('gcash_payment_timeout', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '旧 AT 轮询间隔（秒）', 'Old AT poll interval (s)')}</FieldLabel><input type="number" value={10} readOnly className="control-surface opacity-75" /></div>
                <Checkbox checked={Boolean(config.gcash_browser_headless)} disabled={runActive} onChange={(value) => updateConfig('gcash_browser_headless', value)} label={text(language, 'GCash 浏览器无头', 'Headless GCash browser')} description={text(language, '常规运行保持开启；需要观察真实测试时关闭。', 'Keep enabled normally; turn off when observing a real test.')} />
              </> : <>
                <div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="10" value={config.ideal_max_attempts || 3} disabled={runActive} onChange={(event) => updateConfig('ideal_max_attempts', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '单次提链超时（秒）', 'Extract timeout (s)')}</FieldLabel><input type="number" min="60" max="900" value={config.ideal_timeout || 240} disabled={runActive} onChange={(event) => updateConfig('ideal_timeout', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, 'Approve 出口数量', 'Approve exits')}</FieldLabel><input type="number" min="1" max="16" value={config.ideal_approve_workers || 6} disabled={runActive} onChange={(event) => updateConfig('ideal_approve_workers', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, 'Approve 尝试数量', 'Approve attempts')}</FieldLabel><input type="number" min="1" max="32" value={config.ideal_approve_attempts || 8} disabled={runActive} onChange={(event) => updateConfig('ideal_approve_attempts', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, 'Stripe 物化轮询秒数', 'Stripe materialization poll seconds')}</FieldLabel><input type="number" min="1" max="300" value={config.ideal_poll_seconds || 40} disabled={runActive} onChange={(event) => updateConfig('ideal_poll_seconds', Number(event.target.value))} className="control-surface" /></div>
                <div><FieldLabel>{text(language, '外层出口代理', 'Outer proxy')}</FieldLabel><input type="text" value={config.ideal_outer_proxy || 'auto'} disabled={runActive} onChange={(event) => updateConfig('ideal_outer_proxy', event.target.value)} placeholder="auto / direct / http://127.0.0.1:7890" className="control-surface" /></div>
                <div><FieldLabel>{text(language, 'VN 无优惠尝试', 'VN no-discount attempts')}</FieldLabel><input type="number" value={2} readOnly className="control-surface opacity-75" /></div>
              </>}
              <Checkbox checked={Boolean(config.low_traffic)} disabled={runActive} onChange={(value) => updateConfig('low_traffic', value)} label={text(language, '省流模式', 'Low traffic')} description={text(language, '拦截图片、字体和遥测请求，降低单号流量。', 'Block images, fonts, and telemetry to reduce traffic per account.')} />
              <Checkbox checked={Boolean(config.static_cache)} disabled={runActive} onChange={(value) => updateConfig('static_cache', value)} label={text(language, '共享 JS/CSS 缓存', 'Shared JS/CSS cache')} description={text(language, '仅跨任务复用公开静态资源，不共享 Cookie、登录态或账号环境。', 'Reuse public static assets only; cookies, sessions, and account contexts stay isolated.')} />
              <Checkbox checked={Boolean(config.headless)} disabled={runActive} onChange={(value) => updateConfig('headless', value)} label={text(language, '无头浏览器', 'Headless')} description={text(language, '浏览器在后台运行；每个注册任务仍创建新的独立上下文。', 'Run the browser in the background; every registration still gets a fresh isolated context.')} />
            </div> : null}
          </Card>
        ) : (
        <div className="min-w-0 space-y-4">
          <Card>
            <div className="mb-4 flex items-center justify-between gap-3">
              <div>
                <h2 className="text-base font-semibold text-[var(--text-primary)]">
                  {mode === 'auto_register'
                    ? text(language, '自动注册与输入配置', 'Registration input')
                    : mode === 'existing_accounts'
                      ? text(language, '选择已有账号', 'Select stored accounts')
                      : text(language, '手动凭证输入', 'Manual credential input')}
                </h2>
                <p className="mt-0.5 text-xs text-[var(--text-muted)]">
                  {text(language, MODE_META.find((item) => item.key === mode)!.descriptionZh, MODE_META.find((item) => item.key === mode)!.descriptionEn)}
                </p>
              </div>
              {runActive ? <Badge variant="warning">{text(language, '当前运行使用配置快照', 'Run uses a config snapshot')}</Badge> : null}
            </div>

            {mode !== 'auto_register' ? (
              <div className="mb-4 max-w-48"><FieldLabel>{text(language, '并发数', 'Concurrency')}</FieldLabel><input type="number" min="1" max={workbenchConcurrencyLimit} value={Math.max(1, Math.min(workbenchConcurrencyLimit, Number(config.concurrency || 1)))} disabled={runActive} onChange={(event) => updateConfig('concurrency', Number(event.target.value))} className="control-surface" /></div>
            ) : null}

            {mode === 'auto_register' ? (
              <div className="space-y-4">
                {moduleKey === 'register' || moduleKey === 'kakao' ? <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2.5"><div><div className="text-xs font-semibold text-[var(--text-primary)]">{text(language, '邮箱库存', 'Mailbox inventory')}</div><div className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, '注册成功后自动标记已使用；失败按旧项目规则回收或停用。', 'Successful registrations are marked used; failures follow the source recycle/disable rules.')}</div></div><Badge variant={Number(emailInventory.available || 0) >= Number(config.count || 1) ? 'success' : 'warning'}>{text(language, `剩余 ${Number(emailInventory.available || 0)}`, `${Number(emailInventory.available || 0)} remaining`)}</Badge></div> : null}
                {moduleKey === 'register' ? <MailboxSelector selected={selectedMailboxes} onSelectedChange={setSelectedMailboxes} disabled={runActive} language={language} /> : null}
                {moduleKey === 'register' ? (
                  <div>
                    <FieldLabel>{text(language, '注册方式', 'Registration method')}</FieldLabel>
                    <div className="grid gap-2 sm:grid-cols-3">
                      {[
                        { key: 'headless', icon: Cpu, titleZh: '省流无头注册', titleEn: 'Low-traffic headless', descriptionZh: '使用当前 Camoufox/Playwright 省流流程，支持静态缓存和请求拦截。', descriptionEn: 'Use the current Camoufox/Playwright flow with request blocking and shared static cache.' },
                        { key: 'roxy', icon: Fingerprint, titleZh: 'Roxy 指纹注册', titleEn: 'Roxy fingerprint', descriptionZh: '调用本机 RoxyBrowser API，一号一独立指纹环境，通过 Selenium 完成注册。', descriptionEn: 'Use the local RoxyBrowser API and an isolated fingerprint profile per account through Selenium.' },
                        { key: 'cloak', icon: ShieldCheck, titleZh: 'Cloak 随机指纹注册', titleEn: 'Cloak random fingerprint', descriptionZh: '调用项目内置 CloakBrowser 注册接口；默认每次启动生成新指纹，并按出口 IP 匹配环境。', descriptionEn: 'Use the bundled CloakBrowser registration flow with a fresh fingerprint per launch and exit-IP environment matching.' },
                      ].map((item) => {
                        const Icon = item.icon
                        const selected = registrationDriver === item.key
                        return <button key={item.key} type="button" disabled={runActive} onClick={() => updateConfig('registration_driver', item.key)} className={cn('rounded-lg border p-3 text-left transition-colors disabled:opacity-60', selected ? 'border-[var(--accent)] bg-[var(--accent-soft)]' : 'border-[var(--border)] bg-[var(--bg-input)] hover:bg-[var(--bg-hover)]')}><div className="flex items-center gap-2"><span className={cn('flex h-8 w-8 items-center justify-center rounded-lg', selected ? 'bg-[var(--accent)] text-white' : 'bg-[var(--chip-bg)] text-[var(--text-muted)]')}><Icon className="h-4 w-4" /></span><span className="text-sm font-semibold text-[var(--text-primary)]">{text(language, item.titleZh, item.titleEn)}</span>{selected ? <Badge variant="default" className="ml-auto">{text(language, '当前', 'Selected')}</Badge> : null}</div><p className="mt-2 text-[11px] leading-5 text-[var(--text-muted)]">{text(language, item.descriptionZh, item.descriptionEn)}</p></button>
                      })}
                    </div>
                  </div>
                ) : null}
                {moduleKey === 'register' && String(config.registration_driver || 'headless') === 'roxy' ? (
                  <>
                    {!fingerprintConfigOpen ? (
                      <button
                        type="button"
                        onClick={() => setFingerprintConfigOpen(true)}
                        aria-expanded={false}
                        className="flex w-full items-center gap-2 rounded-lg border border-[var(--accent)]/30 bg-[var(--accent-soft)]/40 px-3 py-2 text-left text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                      >
                        <Fingerprint className="h-4 w-4 text-[var(--accent)]" />
                        <span className="font-semibold text-[var(--text-primary)]">{text(language, 'RoxyBrowser 连接配置', 'RoxyBrowser connection')}</span>
                        <ChevronDown className="ml-auto h-4 w-4" />
                      </button>
                    ) : null}
                    <div className={cn('space-y-3 rounded-lg border border-[var(--accent)]/30 bg-[var(--accent-soft)]/40 p-3', !fingerprintConfigOpen && 'hidden')}>
                      <div className="flex justify-end">
                        <button
                          type="button"
                          onClick={() => setFingerprintConfigOpen(false)}
                          aria-expanded={true}
                          aria-label={text(language, '收起 RoxyBrowser 配置', 'Collapse RoxyBrowser configuration')}
                          title={text(language, '收起配置', 'Collapse configuration')}
                          className="rounded-md p-1 text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
                        >
                          <ChevronDown className="h-4 w-4 rotate-180" />
                        </button>
                      </div>
                    <div className="flex items-start gap-2"><Fingerprint className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent)]" /><div><div className="text-xs font-semibold text-[var(--text-primary)]">{text(language, 'RoxyBrowser 连接配置', 'RoxyBrowser connection')}</div><div className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, 'Token 留空时沿用旧项目运行目录中的 .env；建议保持“一号一环境”和完成后删除。', 'Leave the token empty to reuse the legacy runtime .env; keeping one profile per account and deleting it afterwards is recommended.')}</div></div></div>
                    <div className="grid gap-3 sm:grid-cols-2">
                      <div><FieldLabel>{text(language, 'Roxy API 地址', 'Roxy API address')}</FieldLabel><input value={String(config.roxy_api_base || '')} disabled={runActive} onChange={(event) => updateConfig('roxy_api_base', event.target.value)} placeholder="http://127.0.0.1:50000" className="control-surface" /></div>
                      <div><FieldLabel>{text(language, 'API Token（可留空）', 'API token (optional)')}</FieldLabel><input type="password" value={String(config.roxy_api_token || '')} disabled={runActive} onChange={(event) => updateConfig('roxy_api_token', event.target.value)} placeholder={text(language, '留空则读取旧项目 .env', 'Use legacy .env when empty')} className="control-surface" /></div>
                      <div><FieldLabel>{text(language, '工作区 ID', 'Workspace ID')}</FieldLabel><input value={String(config.roxy_workspace_id || '')} disabled={runActive} onChange={(event) => updateConfig('roxy_workspace_id', event.target.value)} placeholder="workspaceId" className="control-surface" /></div>
                      <div><FieldLabel>{text(language, '项目 ID（可选）', 'Project ID (optional)')}</FieldLabel><input value={String(config.roxy_project_id || '')} disabled={runActive} onChange={(event) => updateConfig('roxy_project_id', event.target.value)} placeholder="projectId" className="control-surface" /></div>
                      {!(config.roxy_one_profile_per_account ?? true) ? <div><FieldLabel>{text(language, '固定环境 ID（可选）', 'Fixed profile ID (optional)')}</FieldLabel><input value={String(config.roxy_profile_id || '')} disabled={runActive} onChange={(event) => updateConfig('roxy_profile_id', event.target.value)} placeholder="dirId / profileId" className="control-surface" /></div> : null}
                      <div><FieldLabel>{text(language, 'Selenium 超时（秒）', 'Selenium timeout (seconds)')}</FieldLabel><input type="number" min="30" max="600" value={Number(config.roxy_selenium_timeout || 90)} disabled={runActive} onChange={(event) => updateConfig('roxy_selenium_timeout', Number(event.target.value))} className="control-surface" /></div>
                      <div><FieldLabel>{text(language, '环境额度等待（秒）', 'Profile quota wait (seconds)')}</FieldLabel><input type="number" min="30" max="3600" value={Number(config.roxy_create_wait_timeout || 900)} disabled={runActive} onChange={(event) => updateConfig('roxy_create_wait_timeout', Number(event.target.value))} className="control-surface" /></div>
                      <div><FieldLabel>{text(language, '创建重试间隔（秒）', 'Create retry interval (seconds)')}</FieldLabel><input type="number" min="1" max="60" value={Number(config.roxy_create_retry_delay || 5)} disabled={runActive} onChange={(event) => updateConfig('roxy_create_retry_delay', Number(event.target.value))} className="control-surface" /></div>
                    </div>
                    <div className="grid gap-2 sm:grid-cols-3">
                      <Checkbox checked={Boolean(config.roxy_one_profile_per_account ?? true)} disabled={runActive} onChange={(value) => updateConfig('roxy_one_profile_per_account', value)} label={text(language, '一号一环境', 'One profile per account')} description={text(language, '每个账号创建独立指纹环境。', 'Create an isolated fingerprint profile for every account.')} />
                      <Checkbox checked={Boolean(config.roxy_delete_profile_after_run ?? true)} disabled={runActive || !(config.roxy_one_profile_per_account ?? true)} onChange={(value) => updateConfig('roxy_delete_profile_after_run', value)} label={text(language, '完成后删除环境', 'Delete profile afterwards')} description={text(language, '注册结束后清理临时环境。', 'Clean up the temporary profile after registration.')} />
                      <Checkbox checked={Boolean(config.roxy_keep_browser_open)} disabled={runActive} onChange={(value) => updateConfig('roxy_keep_browser_open', value)} label={text(language, '保留浏览器窗口', 'Keep browser open')} description={text(language, '仅用于人工调试，批量注册建议关闭。', 'For manual debugging only; disable for batch registration.')} />
                    </div>
                    </div>
                  </>
                ) : null}
                {moduleKey === 'register' && registrationDriver === 'cloak' ? (
                  <>
                    {!fingerprintConfigOpen ? (
                      <button
                        type="button"
                        onClick={() => setFingerprintConfigOpen(true)}
                        aria-expanded={false}
                        className="flex w-full items-center gap-2 rounded-lg border border-[var(--accent)]/30 bg-[var(--accent-soft)]/40 px-3 py-2 text-left text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                      >
                        <ShieldCheck className="h-4 w-4 text-[var(--accent)]" />
                        <span className="font-semibold text-[var(--text-primary)]">{text(language, 'CloakBrowser 随机指纹配置', 'CloakBrowser random fingerprint')}</span>
                        <ChevronDown className="ml-auto h-4 w-4" />
                      </button>
                    ) : null}
                    <div className={cn('space-y-3 rounded-lg border border-[var(--accent)]/30 bg-[var(--accent-soft)]/40 p-3', !fingerprintConfigOpen && 'hidden')}>
                      <div className="flex justify-end">
                        <button
                          type="button"
                          onClick={() => setFingerprintConfigOpen(false)}
                          aria-expanded={true}
                          aria-label={text(language, '收起 CloakBrowser 配置', 'Collapse CloakBrowser configuration')}
                          title={text(language, '收起配置', 'Collapse configuration')}
                          className="rounded-md p-1 text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
                        >
                          <ChevronDown className="h-4 w-4 rotate-180" />
                        </button>
                      </div>
                    <div className="flex items-start gap-2"><ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent)]" /><div><div className="text-xs font-semibold text-[var(--text-primary)]">{text(language, 'CloakBrowser 随机指纹配置', 'CloakBrowser random fingerprint')}</div><div className="mt-0.5 text-[11px] text-[var(--text-muted)]">{text(language, '随机指纹开启时会清空固定 Seed，让 CloakBrowser 每次启动生成新画像；原有省流无头和 Roxy 流程保持不变。', 'When random fingerprinting is enabled, the fixed seed is cleared so CloakBrowser generates a new profile on every launch; the existing headless and Roxy flows remain unchanged.')}</div></div></div>
                    <div className="grid gap-3 sm:grid-cols-2">
                      {!(config.cloak_random_fingerprint ?? true) ? <div><FieldLabel>{text(language, '固定指纹 Seed', 'Fixed fingerprint seed')}</FieldLabel><input value={String(config.cloak_fingerprint_seed || '')} disabled={runActive} onChange={(event) => updateConfig('cloak_fingerprint_seed', event.target.value)} placeholder="123456789" className="control-surface" /></div> : null}
                      <div><FieldLabel>{text(language, 'Pro License（可留空）', 'Pro license (optional)')}</FieldLabel><input type="password" value={String(config.cloak_license_key || '')} disabled={runActive} onChange={(event) => updateConfig('cloak_license_key', event.target.value)} placeholder={text(language, '留空则读取旧项目 .env 或使用免费版本', 'Use legacy .env or the free build when empty')} className="control-surface" /></div>
                      <div><FieldLabel>{text(language, '语言（可留空）', 'Locale (optional)')}</FieldLabel><input value={String(config.cloak_locale || '')} disabled={runActive || Boolean(config.cloak_geoip ?? true)} onChange={(event) => updateConfig('cloak_locale', event.target.value)} placeholder="en-US" className="control-surface" /></div>
                      <div><FieldLabel>{text(language, '时区（可留空）', 'Timezone (optional)')}</FieldLabel><input value={String(config.cloak_timezone || '')} disabled={runActive || Boolean(config.cloak_geoip ?? true)} onChange={(event) => updateConfig('cloak_timezone', event.target.value)} placeholder="America/New_York" className="control-surface" /></div>
                      <div><FieldLabel>{text(language, 'Selenium 兼容层超时（秒）', 'Selenium adapter timeout (seconds)')}</FieldLabel><input type="number" min="30" max="600" value={Number(config.cloak_selenium_timeout || 90)} disabled={runActive} onChange={(event) => updateConfig('cloak_selenium_timeout', Number(event.target.value))} className="control-surface" /></div>
                    </div>
                    <div className="grid gap-2 sm:grid-cols-3">
                      <Checkbox checked={Boolean(config.cloak_random_fingerprint ?? true)} disabled={runActive} onChange={(value) => updateConfig('cloak_random_fingerprint', value)} label={text(language, '每次随机指纹', 'Fresh fingerprint each launch')} description={text(language, '默认开启；不传固定 Seed，由 CloakBrowser 随机生成浏览器画像。', 'Enabled by default; omit a fixed seed and let CloakBrowser generate the browser profile.')} />
                      <Checkbox checked={Boolean(config.cloak_humanize ?? true)} disabled={runActive} onChange={(value) => updateConfig('cloak_humanize', value)} label={text(language, 'Humanize 行为', 'Humanized behavior')} description={text(language, '启用 CloakBrowser 自带的人类化交互。', 'Enable CloakBrowser built-in humanized interactions.')} />
                      <Checkbox checked={Boolean(config.cloak_geoip ?? true)} disabled={runActive} onChange={(value) => updateConfig('cloak_geoip', value)} label={text(language, '按出口 IP 匹配', 'Match exit IP')} description={text(language, '自动匹配语言、时区和 WebRTC；关闭后可手动填写。', 'Automatically match locale, timezone, and WebRTC; disable for manual values.')} />
                      <Checkbox checked={Boolean(config.cloak_use_proxy ?? true)} disabled={runActive} onChange={(value) => updateConfig('cloak_use_proxy', value)} label={text(language, '使用注册代理', 'Use registration proxy')} description={text(language, '把下方注册代理池分配的代理传给 CloakBrowser。', 'Pass the registration proxy assigned below to CloakBrowser.')} />
                      <Checkbox checked={Boolean(config.cloak_keep_browser_open)} disabled={runActive} onChange={(value) => updateConfig('cloak_keep_browser_open', value)} label={text(language, '保留浏览器窗口', 'Keep browser open')} description={text(language, '仅用于人工调试，批量注册建议关闭。', 'For manual debugging only; disable for batch registration.')} />
                    </div>
                  </div>
                  </>
                ) : null}
                <div className="grid gap-3 sm:grid-cols-2">
                  <div><FieldLabel>{selectedMailboxes.size ? text(language, '已选注册数量', 'Selected registration count') : text(language, '注册数量', 'Registration count')}</FieldLabel><input type="number" min="1" max="1000" value={selectedMailboxes.size || config.count || 1} disabled={runActive || selectedMailboxes.size > 0} onChange={(event) => updateConfig('count', Number(event.target.value))} className="control-surface" /></div>
                  <div><FieldLabel>{text(language, '并发数', 'Concurrency')}</FieldLabel><input type="number" min="1" max={cloakFreeMode ? 1 : 10} value={cloakFreeMode ? 1 : config.concurrency || 1} disabled={runActive || cloakFreeMode} onChange={(event) => updateConfig('concurrency', Number(event.target.value))} className="control-surface" />{cloakFreeMode ? <div className="mt-1 text-[10px] leading-4 text-[var(--text-muted)]">{text(language, '未填写 Pro License 时按 Cloak 免费版限制串行运行，账号数量不受影响。', 'Without a Pro license, Cloak runs serially; the account count is unchanged.')}</div> : null}</div>
                </div>
                <div className="grid gap-2 sm:grid-cols-3">
                  <Checkbox checked={Boolean(config.low_traffic)} disabled={runActive || registrationDriver === 'cloak'} onChange={(value) => updateConfig('low_traffic', value)} label={text(language, '省流模式', 'Low traffic')} description={registrationDriver === 'roxy' ? text(language, '拦截遥测及非必要图片、字体和媒体，并跨独立环境复用公开 HTTP 缓存；不共享 Cookie 或登录态，安全验证资源保持放行。', 'Block telemetry and nonessential assets and reuse a public HTTP cache across isolated profiles; cookies and sessions stay isolated, and security challenges remain allowed.') : registrationDriver === 'cloak' ? text(language, 'Cloak 使用自身网络与指纹环境，不启用省流拦截。', 'Cloak uses its own network and fingerprint environment without low-traffic interception.') : text(language, '拦截非必要图片、字体和遥测。', 'Block nonessential images, fonts, and telemetry.')} />
                  <Checkbox checked={Boolean(config.static_cache)} disabled={runActive || registrationDriver === 'cloak'} onChange={(value) => updateConfig('static_cache', value)} label={text(language, '共享 JS/CSS 缓存', 'Shared JS/CSS cache')} description={registrationDriver === 'roxy' ? text(language, '仅复用公开 JS/CSS；不共享 Cookie、登录态或每个账号的随机指纹。', 'Reuse public JS/CSS only; cookies, sessions, and each account fingerprint remain isolated.') : registrationDriver === 'cloak' ? text(language, 'Cloak 每个账号使用独立临时持久化画像，不复用工作台静态缓存。', 'Cloak uses a separate temporary persistent profile per account and does not reuse the workbench cache.') : text(language, '跨任务复用公开 JS/CSS；不共享 Cookie、登录态或指纹上下文。', 'Reuse public JS/CSS across tasks; never share cookies, sessions, or fingerprint context.')} />
                  <Checkbox checked={registrationDriver === 'cloak' ? Boolean(config.cloak_headless) : Boolean(config.headless)} disabled={runActive} onChange={(value) => updateConfig(registrationDriver === 'cloak' ? 'cloak_headless' : 'headless', value)} label={registrationDriver === 'roxy' ? text(language, 'Roxy 无头启动', 'Open Roxy headless') : registrationDriver === 'cloak' ? text(language, 'Cloak 无头启动', 'Open Cloak headless') : text(language, '无头浏览器', 'Headless')} description={registrationDriver === 'roxy' ? text(language, '由 Roxy /browser/open 的 headless 参数控制。', 'Controls the headless flag sent to Roxy /browser/open.') : registrationDriver === 'cloak' ? text(language, '控制 CloakBrowser 后台运行；默认关闭以便观察首次运行和依赖下载。', 'Run CloakBrowser in the background; disabled by default so the first run and dependency download remain visible.') : text(language, '后台运行；每个账号独立启动浏览器和上下文。', 'Run in background with a fresh browser and context per account.')} />
                </div>
                <div className="grid gap-2 sm:grid-cols-2">
                  <Checkbox checked={Boolean(config.post_registration_trial_check)} disabled={runActive} onChange={(value) => updateConfig('post_registration_trial_check', value)} label={text(language, '注册后检测试用资格', 'Check trial eligibility after registration')} description={text(language, '可选。开启后才会验证套餐和 Free 试用优惠。', 'Optional. Verify the plan and Free trial offers only when enabled.')} />
                  <Checkbox checked={Boolean(config.post_registration_oai_chain_audit)} disabled={runActive} onChange={(value) => updateConfig('post_registration_oai_chain_audit', value)} label={text(language, '注册后检测 OAI 链接', 'Audit OAI link after registration')} description={text(language, '可选。开启后会为新账号提交 OAI / CS 链接格式检测任务。', 'Optional. Queue an OAI / CS link-format audit for each new account.')} />
                </div>
<div className="overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--bg-input)]">
                  <CompactProxyPoolRow
                    label={text(language, '自动注册代理', 'Registration proxy')}
                    description={text(language, '仅用于自动注册和账号准备', 'Used for automatic registration and account preparation')}
                    routeLabel={text(language, '账号准备 → 后续流程', 'Account preparation → next workflow')}
                    value={String(config.registration_proxy_pool || '')}
                    savedAt={proxySavedAt.registration_proxy_pool || profile?.updated_at}
                    disabled={runActive}
                    placeholder="http://user:pass@host:port"
                    language={language}
                    testKind="registration"
                    onSave={(value) => saveProxyPool('registration_proxy_pool', value)}
                  />
                  {config.post_registration_trial_check ? <CompactProxyPoolRow
                    label={text(language, '试用检测代理（日本）', 'Trial check proxy (Japan)')}
                    description={text(language, '注册后检测 Free 试用优惠；留空时回退注册代理', 'Checks Free trial offers after registration; falls back to the registration proxy when empty')}
                    routeLabel={text(language, '日本出口 → 套餐与优惠资格检测', 'Japan exit → plan and trial eligibility')}
                    value={String(config.trial_proxy_pool || '')}
                    savedAt={proxySavedAt.trial_proxy_pool || profile?.updated_at}
                    disabled={runActive}
                    placeholder="http://user-region-JP-session-id:pass@host:port"
                    language={language}
                    testKind="registration"
                    onSave={(value) => saveProxyPool('trial_proxy_pool', value)}
                  /> : null}
                </div>
              </div>
            ) : mode === 'existing_accounts' ? (
              <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-3 text-sm text-[var(--text-secondary)]"><div className="flex flex-wrap items-center gap-2"><Badge variant="success">{text(language, `已选 ${selectedAccounts.size}`, `${selectedAccounts.size} selected`)}</Badge><span>{text(language, '请在页面底部账号目录中筛选和勾选。', 'Filter and select accounts in the directory at the bottom of the page.')}</span></div></div>
            ) : (
              <ManualCredentialPanel
                value={manualValue}
                onChange={setManualValue}
                parsed={parsedCredentials}
                selected={selectedCredentials}
                onParsed={setParsedCredentials}
                onSelectedChange={setSelectedCredentials}
                disabled={runActive}
                language={language}
              />
            )}
          </Card>

          {moduleKey !== 'register' ? (
            <Card>
              <div className="mb-4 flex items-center gap-2">
                <Route className="h-4 w-4 text-[var(--accent)]" />
                <div>
                  <h2 className="text-base font-semibold text-[var(--text-primary)]">{text(language, '提链代理配置', 'Extraction proxy profile')}</h2>
                  <p className="mt-0.5 text-xs text-[var(--text-muted)]">{text(language, '与入口模式解耦，切换模式和重启后继续复用。', 'Shared across entry modes and application restarts.')}</p>
                </div>
              </div>
              <div className="overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--bg-input)]">
                {moduleKey === 'kakao' ? (
                  <>
                    <CompactProxyPoolRow
                      label={text(language, '韩国 KR 代理池', 'Korea KR proxy pool')}
                      description={text(language, 'Checkout、Provider、Approve 共用；每账号按游标领取独立起始窗口', 'Shared by checkout, provider, and approve with a per-account cursor window')}
                      routeLabel="KR 出口 + ChatGPT /me"
                      value={String(config.kakao_kr_proxy_pool || '')}
                      savedAt={proxySavedAt.kakao_kr_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="http://user:pass@kr-host:port"
                      language={language}
                      testKind="kakao_kr"
                      onSave={(value) => saveProxyPool('kakao_kr_proxy_pool', value)}
                    />
                    <CompactProxyPoolRow
                      label={text(language, '越南 VN 代理池', 'Vietnam VN proxy pool')}
                      description={text(language, '仅用于 checkout/update Promotion 中间段', 'Used only for the checkout/update promotion stage')}
                      routeLabel="VN Promotion 出口"
                      value={String(config.kakao_vn_proxy_pool || '')}
                      savedAt={proxySavedAt.kakao_vn_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="http://user:pass@vn-host:port"
                      language={language}
                      testKind="kakao_vn"
                      onSave={(value) => saveProxyPool('kakao_vn_proxy_pool', value)}
                    />
                    <UpiServiceDialogRow kind="kakao" value={config.api_payment || {}} savedAt={proxySavedAt.api_payment || profile?.updated_at} disabled={runActive} language={language} onSave={(value) => saveSettingsSection('api_payment', value)} />
                    <UpiServiceDialogRow kind="codex" value={config.codex_followup || {}} savedAt={proxySavedAt.codex_followup || profile?.updated_at} disabled={runActive} language={language} onSave={(value) => saveSettingsSection('codex_followup', value)} />
                  </>
                ) : moduleKey === 'gopay' ? (
                  <>
                    <CompactProxyPoolRow
                      label={text(language, 'Indonesia ID 代理池', 'Indonesia ID proxy pool')}
                      description={text(language, 'Checkout / Provider 共用；每个账号固定游标窗口', 'Shared by checkout and provider with a per-account cursor window')}
                      routeLabel="ID Checkout / Provider"
                      value={String(config.gopay_id_proxy_pool || '')}
                      savedAt={proxySavedAt.gopay_id_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="http://user:pass@id-host:port"
                      language={language}
                      testKind="gopay_id"
                      onSave={(value) => saveProxyPool('gopay_id_proxy_pool', value)}
                    />
                    <CompactProxyPoolRow
                      label={text(language, 'Thailand TH 代理池', 'Thailand TH proxy pool')}
                      description={text(language, '仅用于 Promotion 阶段', 'Used only for the promotion stage')}
                      routeLabel="TH Promotion"
                      value={String(config.gopay_th_proxy_pool || '')}
                      savedAt={proxySavedAt.gopay_th_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="http://user:pass@th-host:port"
                      language={language}
                      testKind="gopay_th"
                      onSave={(value) => saveProxyPool('gopay_th_proxy_pool', value)}
                    />
                    <div className="border-t border-[var(--border)] px-3 py-2.5 text-xs text-[var(--text-secondary)]">
                      <div className="flex flex-wrap items-center gap-2">
                        <Route className="h-3.5 w-3.5 text-[var(--accent)]" />
                        <span className="font-semibold text-[var(--text-primary)]">{text(language, 'GoPay 流程', 'GoPay flow')}</span>
                        <Badge variant="secondary">ID Checkout</Badge>
                        <span>→</span>
                        <Badge variant="secondary">ID Provider</Badge>
                        <span>→</span>
                        <Badge variant="secondary">TH Promotion</Badge>
                        <span>→</span>
                        <Badge variant="success">0 IDR</Badge>
                      </div>
                    </div>
                  </>
                ) : moduleKey === 'ideal' ? (
                  <>
                    <CompactProxyPoolRow
                      label={text(language, '荷兰 NL 代理池', 'Netherlands NL proxy pool')}
                      description={text(language, 'Checkout、Provider、Approve 共用；每账号使用独立游标窗口', 'Shared by checkout, provider, and approve with a per-account cursor window')}
                      routeLabel="NL Checkout / Provider / Approve"
                      value={String(config.ideal_nl_proxy_pool || '')}
                      savedAt={proxySavedAt.ideal_nl_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="http://user-region-NL-session-id:pass@host:port"
                      language={language}
                      testKind="ideal_nl"
                      onSave={(value) => saveProxyPool('ideal_nl_proxy_pool', value)}
                    />
                    <CompactProxyPoolRow
                      label={text(language, '越南 VN 优惠代理池', 'Vietnam VN promotion pool')}
                      description={text(language, '只用于 checkout/update 优惠阶段；无优惠只验证两次', 'Used only for checkout/update promotion; no-discount is checked twice')}
                      routeLabel="VN Promotion"
                      value={String(config.ideal_vn_proxy_pool || '')}
                      savedAt={proxySavedAt.ideal_vn_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="http://user-region-VN-session-id:pass@host:port"
                      language={language}
                      testKind="ideal_vn"
                      onSave={(value) => saveProxyPool('ideal_vn_proxy_pool', value)}
                    />
                    <IdealPaymentApiRow value={config.api_payment || {}} savedAt={proxySavedAt.api_payment || profile?.updated_at} language={language} />
                  </>
                ) : moduleKey === 'gcash' ? (
                  <>
                    <CompactProxyPoolRow
                      label={text(language, '菲律宾 Checkout 代理池', 'Philippines checkout proxy pool')}
                      description={text(language, '创建 PH/PHP Checkout，并在账单同步、GCash 提交和扫码解析阶段复用；每账号使用独立游标窗口', 'Creates PH/PHP checkout and is reused for billing sync, GCash submission, and QR resolution with a per-account cursor window')}
                      routeLabel="PH Checkout / Billing / GCash QR"
                      value={String(config.gcash_checkout_proxy_pool || '')}
                      savedAt={proxySavedAt.gcash_checkout_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="socks5h://user:pass@ph-host:port"
                      language={language}
                      testKind="direct_card_ph"
                      onSave={(value) => saveProxyPool('gcash_checkout_proxy_pool', value)}
                    />
                    <CompactProxyPoolRow
                      label={text(language, 'Promotion 优惠代理池', 'Promotion proxy pool')}
                      description={text(language, '仅用于复用同一 Checkout ID 提交 checkout/update 优惠', 'Used only to submit the checkout/update promotion for the same checkout ID')}
                      routeLabel="Promotion checkout/update"
                      value={String(config.gcash_promotion_proxy_pool || '')}
                      savedAt={proxySavedAt.gcash_promotion_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="socks5h://user:pass@promotion-host:port"
                      language={language}
                      testKind="promotion"
                      onSave={(value) => saveProxyPool('gcash_promotion_proxy_pool', value)}
                    />
                    <UpiServiceDialogRow kind="codex" value={config.codex_followup || {}} savedAt={proxySavedAt.codex_followup || profile?.updated_at} disabled={runActive} language={language} onSave={(value) => saveSettingsSection('codex_followup', value)} />
                  </>
                ) : moduleKey === 'paypal' ? (
                  <>
                    <PaypalExtractionModeSwitch
                      mode={paypalMode}
                      onChange={updatePaypalMode}
                      disabled={runActive}
                      language={language}
                    />
                    <CompactProxyPoolRow
                      label={text(language, 'Checkout 代理池', 'Checkout proxy pool')}
                      description={text(language, 'OAI 和 CS 均从此池取一个代理，并在 Checkout、更新、Stripe、PayPal 确认、Approve 和最终解析全程复用', 'OAI and CS each take one proxy from this pool and reuse it for checkout, update, Stripe, PayPal confirmation, approval, and final resolution')}
                      routeLabel="Checkout / Update / Stripe / Confirm / Approve / Resolve"
                      value={String(config.paypal_main_proxy_pool || '')}
                      savedAt={proxySavedAt.paypal_main_proxy_pool || profile?.updated_at}
                      disabled={runActive}
                      placeholder="http://user-region-XX-session-id:pass@host:10000"
                      language={language}
                      testKind={paypalMode === 'oaics' ? 'paypal_oaics_main' : paypalMode === 'auto' ? 'paypal_auto_main' : 'paypal_main'}
                      onSave={(value) => saveProxyPool('paypal_main_proxy_pool', value)}
                    />
                    <UpiServiceDialogRow kind="codex" value={config.codex_followup || {}} savedAt={proxySavedAt.codex_followup || profile?.updated_at} disabled={runActive} language={language} onSave={(value) => saveSettingsSection('codex_followup', value)} />
                    <div className="border-t border-[var(--border)] px-3 py-2.5 text-xs text-[var(--text-secondary)]">
                      <div className="flex flex-wrap items-center gap-2">
                        <Route className="h-3.5 w-3.5 text-[var(--accent)]" />
                        <span className="font-semibold text-[var(--text-primary)]">{paypalOaicsOnly ? text(language, 'OAI 九步路由', 'OAI nine-step route') : paypalMode === 'cs' ? text(language, 'CS 提链路由', 'CS extraction route') : text(language, '自动 OAI / CS 路由', 'Automatic OAI / CS route')}</span>
                        <Badge variant="secondary">Checkout End-to-end</Badge>
                        <Badge variant="success">{paypalDisplayedCountry} / {paypalDisplayedCurrency}</Badge>
                        <Badge variant="default">BA</Badge>
                      </div>
                    </div>
                  </>
                ) : (
                  <CompactProxyPoolRow
                    label={text(language, 'PIX 巴西代理池', 'PIX Brazil proxy pool')}
                    description={text(language, '按尝试次数轮换 BR 节点', 'Rotate BR nodes across attempts')}
                    routeLabel={text(language, 'BR Checkout → Promotion → Approve', 'BR Checkout → Promotion → Approve')}
                    value={String(config.pix_proxy_pool || '')}
                    savedAt={proxySavedAt.pix_proxy_pool || profile?.updated_at}
                    disabled={runActive}
                    placeholder="http://user:pass@host:port"
                    language={language}
                    testKind="promotion"
                    onSave={(value) => saveProxyPool('pix_proxy_pool', value)}
                  />
                )}
              </div>
            </Card>
          ) : null}

          <Card className="p-0">
            <button type="button" onClick={() => setAdvancedOpen((value) => !value)} className="flex w-full items-center gap-2 px-4 py-3 text-left">
              <Settings2 className="h-4 w-4 text-[var(--text-muted)]" />
              <span className="text-sm font-medium text-[var(--text-primary)]">{text(language, '高级运行选项', 'Advanced run options')}</span>
              <ChevronDown className={cn('ml-auto h-4 w-4 text-[var(--text-muted)] transition-transform', advancedOpen && 'rotate-180')} />
            </button>
            {advancedOpen ? (
              <div className="grid gap-3 border-t border-[var(--border)] px-4 py-4 sm:grid-cols-2">
                {moduleKey === 'register' ? <div><FieldLabel>{text(language, '最大重试次数', 'Max retries')}</FieldLabel><input type="number" min="0" max="10" value={config.max_retries || 0} disabled={runActive} onChange={(event) => updateConfig('max_retries', Number(event.target.value))} className="control-surface" /></div> : null}
                {moduleKey === 'pix' ? <div><FieldLabel>{text(language, '单账号代理尝试次数', 'Proxy attempts per account')}</FieldLabel><input type="number" min="1" max="10" value={config.pix_max_attempts || 5} disabled={runActive} onChange={(event) => updateConfig('pix_max_attempts', Number(event.target.value))} className="control-surface" /></div> : null}
                {moduleKey === 'gopay' ? <>
                  <div><FieldLabel>{text(language, '最大确认重试', 'Maximum confirmation retries')}</FieldLabel><input type="number" min="0" max="100" value={config.gopay_max_retries ?? 20} disabled={runActive} onChange={(event) => updateConfig('gopay_max_retries', Number(event.target.value))} className="control-surface" /></div>
                  <div><FieldLabel>{text(language, '单账号超时（秒）', 'Per-account timeout (s)')}</FieldLabel><input type="number" min="5" max="900" value={config.gopay_timeout || 120} disabled={runActive} onChange={(event) => updateConfig('gopay_timeout', Number(event.target.value))} className="control-surface" /></div>
                </> : null}
                {['kakao', 'ideal', 'gcash'].includes(moduleKey) ? <>
                {moduleKey === 'kakao' ? <><div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="100" value={config.kakao_max_attempts || 5} disabled={runActive} onChange={(event) => updateConfig('kakao_max_attempts', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, '候选预检并发', 'Preflight workers')}</FieldLabel><input type="number" min="1" max="8" value={config.kakao_preflight_workers || 3} disabled={runActive} onChange={(event) => updateConfig('kakao_preflight_workers', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Approve 并发出口', 'Approve workers')}</FieldLabel><input type="number" min="1" max="12" value={config.kakao_approve_workers || 6} disabled={runActive} onChange={(event) => updateConfig('kakao_approve_workers', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Nicepay 轮询秒数', 'Nicepay poll seconds')}</FieldLabel><input type="number" min="15" max="300" value={config.kakao_poll_timeout || 45} disabled={runActive} onChange={(event) => updateConfig('kakao_poll_timeout', Number(event.target.value))} className="control-surface" /></div></> : moduleKey === 'ideal' ? <><div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="10" value={config.ideal_max_attempts || 3} disabled={runActive} onChange={(event) => updateConfig('ideal_max_attempts', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, '单次提链超时（秒）', 'Extract timeout (s)')}</FieldLabel><input type="number" min="60" max="900" value={config.ideal_timeout || 240} disabled={runActive} onChange={(event) => updateConfig('ideal_timeout', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Approve 出口数量', 'Approve exits')}</FieldLabel><input type="number" min="1" max="16" value={config.ideal_approve_workers || 6} disabled={runActive} onChange={(event) => updateConfig('ideal_approve_workers', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Approve 尝试数量', 'Approve attempts')}</FieldLabel><input type="number" min="1" max="32" value={config.ideal_approve_attempts || 8} disabled={runActive} onChange={(event) => updateConfig('ideal_approve_attempts', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Stripe 物化轮询秒数', 'Stripe materialization poll seconds')}</FieldLabel><input type="number" min="1" max="300" value={config.ideal_poll_seconds || 40} disabled={runActive} onChange={(event) => updateConfig('ideal_poll_seconds', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, '外层出口代理', 'Outer proxy')}</FieldLabel><input type="text" value={config.ideal_outer_proxy || 'auto'} disabled={runActive} onChange={(event) => updateConfig('ideal_outer_proxy', event.target.value)} placeholder="auto / direct / http://127.0.0.1:7890" className="control-surface" /></div><div><FieldLabel>{text(language, 'VN 无优惠尝试', 'VN no-discount attempts')}</FieldLabel><input type="number" value={2} readOnly className="control-surface opacity-75" /></div></> : moduleKey === 'gcash' ? <><div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="10" value={config.gcash_max_attempts || 3} disabled={runActive} onChange={(event) => updateConfig('gcash_max_attempts', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, '等待扫码到账（秒）', 'Payment wait timeout (s)')}</FieldLabel><input type="number" min="60" max="7200" value={config.gcash_payment_timeout || 3600} disabled={runActive} onChange={(event) => updateConfig('gcash_payment_timeout', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, '旧 AT 轮询间隔（秒）', 'Old AT poll interval (s)')}</FieldLabel><input type="number" value={10} readOnly className="control-surface opacity-75" /></div><Checkbox checked={Boolean(config.gcash_browser_headless)} disabled={runActive} onChange={(value) => updateConfig('gcash_browser_headless', value)} label={text(language, 'GCash 浏览器无头', 'Headless GCash browser')} description={text(language, '常规运行保持开启；需要观察真实测试时关闭。', 'Keep enabled normally; turn off when observing a real test.')} /></> : null}
                </> : null}
                {['paypal'].includes(moduleKey) ? <>
                {moduleKey === 'kakao' ? <><div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="100" value={config.kakao_max_attempts || 5} disabled={runActive} onChange={(event) => updateConfig('kakao_max_attempts', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, '候选预检并发', 'Preflight workers')}</FieldLabel><input type="number" min="1" max="8" value={config.kakao_preflight_workers || 3} disabled={runActive} onChange={(event) => updateConfig('kakao_preflight_workers', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Approve 并发出口', 'Approve workers')}</FieldLabel><input type="number" min="1" max="12" value={config.kakao_approve_workers || 6} disabled={runActive} onChange={(event) => updateConfig('kakao_approve_workers', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Nicepay 轮询秒数', 'Nicepay poll seconds')}</FieldLabel><input type="number" min="15" max="300" value={config.kakao_poll_timeout || 45} disabled={runActive} onChange={(event) => updateConfig('kakao_poll_timeout', Number(event.target.value))} className="control-surface" /></div></> : moduleKey === 'ideal' ? <><div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="10" value={config.ideal_max_attempts || 3} disabled={runActive} onChange={(event) => updateConfig('ideal_max_attempts', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, '单次提链超时（秒）', 'Extract timeout (s)')}</FieldLabel><input type="number" min="60" max="900" value={config.ideal_timeout || 240} disabled={runActive} onChange={(event) => updateConfig('ideal_timeout', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Approve 出口数量', 'Approve exits')}</FieldLabel><input type="number" min="1" max="16" value={config.ideal_approve_workers || 6} disabled={runActive} onChange={(event) => updateConfig('ideal_approve_workers', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Approve 尝试数量', 'Approve attempts')}</FieldLabel><input type="number" min="1" max="32" value={config.ideal_approve_attempts || 8} disabled={runActive} onChange={(event) => updateConfig('ideal_approve_attempts', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, 'Stripe 物化轮询秒数', 'Stripe materialization poll seconds')}</FieldLabel><input type="number" min="1" max="300" value={config.ideal_poll_seconds || 40} disabled={runActive} onChange={(event) => updateConfig('ideal_poll_seconds', Number(event.target.value))} className="control-surface" /></div><div><FieldLabel>{text(language, '外层出口代理', 'Outer proxy')}</FieldLabel><input type="text" value={config.ideal_outer_proxy || 'auto'} disabled={runActive} onChange={(event) => updateConfig('ideal_outer_proxy', event.target.value)} placeholder="auto / direct / http://127.0.0.1:7890" className="control-surface" /></div><div><FieldLabel>{text(language, 'VN 无优惠尝试', 'VN no-discount attempts')}</FieldLabel><input type="number" value={2} readOnly className="control-surface opacity-75" /></div></> : moduleKey === 'paypal' ? <>
                  <div><FieldLabel>{text(language, '单账号完整链路尝试', 'Full-chain attempts')}</FieldLabel><input type="number" min="1" max="500" value={config.paypal_max_attempts || 100} disabled={runActive} onChange={(event) => updateConfig('paypal_max_attempts', Number(event.target.value))} className="control-surface" /></div>
                  <div><FieldLabel>{text(language, '账单国家', 'Billing country')}</FieldLabel><select value={paypalCountry} disabled={runActive} onChange={(event) => updateConfig('paypal_billing_country', event.target.value)} className="control-surface">{PAYPAL_BILLING_COUNTRIES.map(([code, zh, en]) => <option key={code} value={code}>{code} · {text(language, zh, en)}</option>)}</select></div>
                  {!paypalOaicsOnly ? <div><FieldLabel>{text(language, '支付页语言', 'Payment locale')}</FieldLabel><select value={String(config.paypal_payment_locale || 'en')} disabled={runActive} onChange={(event) => updateConfig('paypal_payment_locale', event.target.value)} className="control-surface">{PAYPAL_PAYMENT_LOCALES.map(([value, label]) => <option key={value} value={value}>{label} · {value}</option>)}</select></div> : null}
                  <div><FieldLabel>{text(language, '账单币种', 'Billing currency')}</FieldLabel><input type="text" value={paypalDisplayedCurrency} readOnly className="control-surface opacity-75" /></div>
                  <div><FieldLabel>{text(language, '付款邮箱（可选）', 'Billing email (optional)')}</FieldLabel><input type="email" value={String(config.paypal_billing_email || '')} disabled={runActive} onChange={(event) => updateConfig('paypal_billing_email', event.target.value)} placeholder={text(language, '留空则每次随机生成', 'Randomly generated when empty')} className="control-surface" /></div>
                  <div><FieldLabel>{text(language, 'ChatGPT Cookie（可选）', 'ChatGPT cookie (optional)')}</FieldLabel><input type="password" value={String(config.paypal_chatgpt_cookie || '')} disabled={runActive} onChange={(event) => updateConfig('paypal_chatgpt_cookie', event.target.value)} placeholder={text(language, 'Access Token approve 受限时使用', 'Used when access-token approve is restricted')} className="control-surface" /></div>
                  <div className="sm:col-span-2 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2 text-[11px] leading-5 text-[var(--text-muted)]">{text(language, `自动模式按每个账号的检测结果分别选择 OAI 或 CS。两种提链都只使用 Checkout 代理池中的一个代理，并在整条链路中保持不变。账单国家 ${paypalDisplayedCountry} 与代理出口国家相互独立。`, `Automatic mode selects OAI or CS separately for each account. Both flows use one proxy from the Checkout pool and keep it unchanged throughout the complete chain. Billing country ${paypalDisplayedCountry} is independent of the proxy exit country.`)}</div>
                </> : null}
                </> : null}
                <div className="sm:col-span-2 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-3 py-2 text-[11px] text-[var(--text-muted)]">
                  {text(language, '任务开始后使用不可变配置快照；页面中的配置变化只影响下一次运行。', 'Every run uses an immutable profile snapshot; later profile changes apply to the next run.')}
                </div>
              </div>
            ) : null}
          </Card>
        </div>
        )}

        <div className="min-w-0 space-y-4">
          <div ref={logPanelRef} className="min-w-0 scroll-mt-24">
            <StructuredLogPanel key={taskId || `idle-${moduleKey}`} taskId={taskId || undefined} runId={runId || undefined} terminal={runTerminal} language={language} selectedItem={selectedProgressItem || (moduleKey === 'register' ? undefined : activeItem)} accountScope={logAccountScope} onAccountScopeChange={setLogAccountScope} />
          </div>
          <Card>
            <div className="flex flex-wrap items-center gap-3">
              <div className="flex min-w-0 flex-1 items-center gap-3">
                <div className={cn('flex h-10 w-10 shrink-0 items-center justify-center rounded-lg', runActive || codexProgressRunning ? 'bg-sky-500/12 text-sky-500' : runStatus === 'succeeded' && !codexProgressVisible ? 'bg-emerald-500/12 text-emerald-500' : runStatus === 'failed' || codexProgressFailed ? 'bg-red-500/12 text-red-500' : 'bg-[var(--chip-bg)] text-[var(--text-muted)]')}>
                  {runActive || codexProgressRunning ? <Activity className="h-5 w-5 animate-pulse" /> : runStatus === 'succeeded' && !codexProgressVisible ? <CheckCircle2 className="h-5 w-5" /> : runStatus === 'failed' || codexProgressFailed ? <AlertCircle className="h-5 w-5" /> : <Clock3 className="h-5 w-5" />}
                </div>
                <div className="min-w-0"><div className="flex flex-wrap items-center gap-2"><h2 className="text-base font-semibold text-[var(--text-primary)]">{run ? displayedProgressHeadline : text(language, '等待开始', 'Ready to start')}</h2>{runId ? <span className="font-mono text-[11px] text-[var(--text-muted)]">{shortId(runId)}</span> : null}</div><p className="mt-0.5 truncate text-xs text-[var(--text-muted)]">{run ? `${selectedProgressAccount ? `${selectedProgressAccount} · ` : ''}${text(language, selectedProgressAccount ? '选中账号阶段' : '当前阶段', selectedProgressAccount ? 'Selected account stage' : 'Current stage')}: ${STAGE_LABELS[currentStage]?.[language === 'zh-CN' ? 0 : 1] || currentStage}` : moduleKey === 'upi' ? text(language, '配置完成后在顶部启动 UPI 流程', 'Configure the workbench and start the UPI flow above') : text(language, '配置完成后开始任务', 'Configure the workbench and start the run')}</p></div>
              </div>
              <div className="grid grid-cols-3 gap-2 text-center sm:grid-cols-6">
                {[[text(language, moduleKey === 'register' ? '总进度' : activeItem ? '账号进度' : '进度', moduleKey === 'register' ? 'Batch progress' : activeItem ? 'Account progress' : 'Progress'), displayedProgressValue], [text(language, '运行中', 'Running'), runningCount], [text(language, '等待', 'Waiting'), waitingCount], [text(language, moduleKey === 'register' ? '完成' : '成功', 'Success'), success], [text(language, '失败', 'Failed'), failed], [text(language, '耗时', 'Elapsed'), <LiveDuration startedAt={displayedStartedAt} finishedAt={displayedFinishedAt} active={displayedDurationActive} />]].map(([label, value]) => <div key={String(label)} className="min-w-16 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-2 py-2"><div className="text-[11px] text-[var(--text-muted)]">{label}</div><div className="mt-0.5 truncate text-sm font-semibold text-[var(--text-primary)]">{value}</div></div>)}
              </div>
            </div>
            <div className="mt-4 h-1.5 overflow-hidden rounded-full bg-[var(--bg-input)]"><div className={cn('h-full rounded-full transition-all duration-500', displayedProgressStatus === 'failed' || (moduleKey !== 'register' && codexProgressFailed) ? 'bg-red-500' : ['succeeded', 'partially_succeeded'].includes(displayedProgressStatus) && (moduleKey === 'register' || !codexProgressVisible) ? 'bg-emerald-500' : 'bg-[var(--accent)]')} style={{ width: `${Math.max(runActive || (moduleKey !== 'register' && codexProgressRunning) ? 3 : 0, displayedProgressPercent)}%` }} /></div>
            {moduleKey === 'upi' ? displayedAccountProgressItems.length > 0 ? (
              <div className="mt-4">
                <div className="grid gap-3 2xl:grid-cols-2">
                {displayedAccountProgressItems.map((item, index) => {
                  const meta = upiItemProgressMeta(
                    item,
                    language,
                    paymentEnabledForRun,
                    codexEnabledForRun,
                    upiCodexByAccount[String(item?.account_id || runItemResult(item).account_id || '')],
                    now,
                  )
                  const itemStatus = String(item?.status || 'pending')
                  const itemCodexVisible = meta.stage === 'upi_codex_followup'
                  const account = String(item?.email || item?.account_email || item?.subject || text(language, `账号 #${item?.sequence || index + 1}`, `Account #${item?.sequence || index + 1}`))
                  const worker = String(item?.worker_label || item?.worker_id || item?.subtask_label || text(language, `并发槽 ${index + 1} / ${Math.max(1, Number(run?.concurrency || config.concurrency || 1))}`, `Slot ${index + 1} / ${Math.max(1, Number(run?.concurrency || config.concurrency || 1))}`))
                  const perAccountProgress = meta.progress
                  const details = [
                    { label: 'Worker', value: worker, icon: Cpu, tone: 'text-violet-500' },
                    { label: text(language, '账号耗时', 'Account elapsed'), value: <LiveDuration startedAt={item?.started_at} finishedAt={effectiveFinishedAt(itemStatus, item?.finished_at, item?.updated_at)} active={!TERMINAL_RUN_STATUSES.has(itemStatus)} />, icon: Clock3, tone: 'text-sky-500' },
                    { label: text(language, '链接剩余', 'Link remaining'), value: meta.rawExpiry || meta.explicitRemaining >= 0 ? <LiveCountdown key={String(meta.rawExpiry || meta.remainingSeconds)} expiry={meta.rawExpiry} fallbackSeconds={meta.remainingSeconds} /> : '-', icon: Timer, tone: meta.remainingSeconds > 0 && meta.remainingSeconds <= 60 ? 'text-red-500' : 'text-amber-500' },
                    { label: text(language, '支付/回调', 'Payment/callback'), value: meta.paymentReached ? (meta.remoteStatus !== '-' ? paymentStatusLabel(meta.remoteStatus, language) : meta.paymentTaskId !== '-' ? shortId(meta.paymentTaskId) : '-') : '-', icon: CreditCard, tone: 'text-emerald-500' },
                  ]
                  return (
                    <div key={String(item?.id || item?.run_item_id || index)} className="min-w-0 rounded-xl border border-[var(--border)] bg-[var(--bg-input)]/45 p-3">
                      <div className="mb-3 flex flex-wrap items-center gap-2">
                        <UserRound className="h-4 w-4 shrink-0 text-sky-500" />
                        <div className="min-w-0 flex-1 truncate text-sm font-semibold text-[var(--text-primary)]" title={account}>{account}</div>
                        <Badge variant={itemCodexVisible ? codexProgressVariant(meta.codexStatus) : statusVariant(itemStatus)}>
                          {itemCodexVisible && ['queued', 'running'].includes(meta.codexStatus) ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
                          {itemCodexVisible ? codexProgressLabel(meta.codexStatus, language) : statusLabel(itemStatus, language)}
                        </Badge>
                        <span className="font-mono text-[11px] text-[var(--text-muted)]">{perAccountProgress}%</span>
                      </div>
                      <StageProgress stages={stages} currentStage={meta.stage} status={itemStatus} language={language} stageResults={meta.stageResults} />
                      <div className="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-4 2xl:grid-cols-2 min-[1900px]:grid-cols-4">
                        {details.map(({ label, value, icon: Icon, tone }) => (
                          <div key={label} className="flex min-w-0 items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-base)]/55 px-2.5 py-2">
                            <Icon className={cn('h-3.5 w-3.5 shrink-0', tone)} />
                            <div className="min-w-0"><div className="text-[11px] text-[var(--text-muted)]">{label}</div><div className="mt-0.5 truncate text-xs font-semibold text-[var(--text-primary)]" title={String(value)}>{value}</div></div>
                          </div>
                        ))}
                      </div>
                    </div>
                  )
                })}
                </div>
              </div>
            ) : (
              <div className="mt-4 rounded-lg border border-dashed border-[var(--border)] px-3 py-4 text-center text-xs text-[var(--text-muted)]">{run ? text(language, '当前没有正在执行的账号；可在下方结果表查看每个账号的进度与结果。', 'No account is active; review per-account progress and results in the table below.') : text(language, '任务启动后，这里会按并发账号分别显示进度。', 'Per-account progress will appear here after the run starts.')}</div>
            ) : moduleKey === 'kakao' ? displayedAccountProgressItems.length > 0 ? (
              <div className="mt-4">
                <div className="grid gap-3 2xl:grid-cols-2">
                  {displayedAccountProgressItems.map((item, index) => {
                    const meta = kakaoItemProgressMeta(
                      item,
                      language,
                      paymentEnabledForRun,
                      codexEnabledForRun,
                      upiCodexByAccount[String(item?.account_id || runItemResult(item).account_id || '')],
                    )
                    const itemStatus = String(item?.status || 'pending')
                    const itemCodexVisible = meta.stage === 'kakao_codex_followup'
                    const account = String(item?.email || item?.account_email || item?.subject || text(language, `账号 #${item?.sequence || index + 1}`, `Account #${item?.sequence || index + 1}`))
                    const worker = String(item?.worker_label || item?.worker_id || item?.subtask_label || text(language, `并发槽 ${index + 1} / ${Math.max(1, Number(run?.concurrency || config.concurrency || 1))}`, `Slot ${index + 1} / ${Math.max(1, Number(run?.concurrency || config.concurrency || 1))}`))
                    const details = [
                      { label: 'Worker', value: worker, icon: Cpu, tone: 'text-violet-500' },
                      { label: text(language, '账号耗时', 'Account elapsed'), value: <LiveDuration startedAt={item?.started_at} finishedAt={effectiveFinishedAt(itemStatus, item?.finished_at, item?.updated_at)} active={!TERMINAL_RUN_STATUSES.has(itemStatus)} />, icon: Clock3, tone: 'text-sky-500' },
                      { label: text(language, '支付 API', 'Payment API'), value: meta.model.paymentReached ? (meta.paymentStatus !== '-' ? paymentStatusLabel(meta.paymentStatus, language) : meta.paymentTaskId !== '-' ? shortId(meta.paymentTaskId) : '-') : '-', icon: CreditCard, tone: 'text-emerald-500' },
                      { label: text(language, 'Plus / 续订', 'Plus / renewal'), value: meta.model.cancellationReached ? text(language, '续订已处理', 'Renewal handled') : meta.model.plusRecheckReached ? text(language, 'Plus 已进入复检', 'Plus verification reached') : '-', icon: ShieldCheck, tone: 'text-amber-500' },
                    ]
                    return (
                      <div key={String(item?.id || item?.run_item_id || index)} className="min-w-0 rounded-xl border border-[var(--border)] bg-[var(--bg-input)]/45 p-3">
                        <div className="mb-3 flex flex-wrap items-center gap-2">
                          <UserRound className="h-4 w-4 shrink-0 text-sky-500" />
                          <div className="min-w-0 flex-1 truncate text-sm font-semibold text-[var(--text-primary)]" title={account}>{account}</div>
                          <Badge variant={itemCodexVisible ? codexProgressVariant(meta.codexStatus) : statusVariant(itemStatus)}>
                            {itemCodexVisible && ['queued', 'running'].includes(meta.codexStatus) ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
                            {itemCodexVisible ? codexProgressLabel(meta.codexStatus, language) : statusLabel(itemStatus, language)}
                          </Badge>
                          <span className="font-mono text-[11px] text-[var(--text-muted)]">{meta.progress}%</span>
                        </div>
                        <StageProgress stages={stages} currentStage={meta.stage} status={itemStatus} language={language} stageResults={meta.stageResults} />
                        <div className="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-4 2xl:grid-cols-2 min-[1900px]:grid-cols-4">
                          {details.map(({ label, value, icon: Icon, tone }) => (
                            <div key={label} className="flex min-w-0 items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-base)]/55 px-2.5 py-2">
                              <Icon className={cn('h-3.5 w-3.5 shrink-0', tone)} />
                              <div className="min-w-0"><div className="text-[11px] text-[var(--text-muted)]">{label}</div><div className="mt-0.5 truncate text-xs font-semibold text-[var(--text-primary)]" title={String(value)}>{value}</div></div>
                            </div>
                          ))}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            ) : (
              <div className="mt-4 rounded-lg border border-dashed border-[var(--border)] px-3 py-4 text-center text-xs text-[var(--text-muted)]">{run ? text(language, '当前没有正在执行的账号；可在下方结果表查看每个账号的进度与结果。', 'No account is active; review per-account progress and results in the table below.') : text(language, '任务启动后，这里会按并发账号分别显示进度。', 'Per-account progress will appear here after the run starts.')}</div>
            ) : moduleKey === 'gopay' ? displayedAccountProgressItems.length > 0 ? (
              <div className="mt-4">
                <div className="grid gap-3 2xl:grid-cols-2">
                  {displayedAccountProgressItems.map((item, index) => {
                    const meta = gopayItemProgressMeta(item, language)
                    const itemStatus = String(item?.status || 'pending')
                    const account = String(item?.email || item?.account_email || item?.subject || text(language, `账号 #${item?.sequence || index + 1}`, `Account #${item?.sequence || index + 1}`))
                    const worker = String(item?.worker_label || item?.worker_id || item?.subtask_label || text(language, `并发槽 ${index + 1} / ${Math.max(1, Number(run?.concurrency || config.concurrency || 1))}`, `Slot ${index + 1} / ${Math.max(1, Number(run?.concurrency || config.concurrency || 1))}`))
                    const details = [
                      { label: 'Worker', value: worker, icon: Cpu, tone: 'text-violet-500' },
                      { label: text(language, '账号耗时', 'Account elapsed'), value: <LiveDuration startedAt={item?.started_at} finishedAt={effectiveFinishedAt(itemStatus, item?.finished_at, item?.updated_at)} active={!TERMINAL_RUN_STATUSES.has(itemStatus)} />, icon: Clock3, tone: 'text-sky-500' },
                      { label: text(language, '金额', 'Amount'), value: meta.amount, icon: CreditCard, tone: 'text-emerald-500' },
                      { label: text(language, '重试', 'Retries'), value: meta.retries, icon: RotateCcw, tone: 'text-amber-500' },
                    ]
                    return (
                      <div key={String(item?.id || item?.run_item_id || index)} className="min-w-0 rounded-xl border border-[var(--border)] bg-[var(--bg-input)]/45 p-3">
                        <div className="mb-3 flex flex-wrap items-center gap-2">
                          <UserRound className="h-4 w-4 shrink-0 text-sky-500" />
                          <div className="min-w-0 flex-1 truncate text-sm font-semibold text-[var(--text-primary)]" title={account}>{account}</div>
                          <Badge variant={statusVariant(itemStatus)}>{statusLabel(itemStatus, language)}</Badge>
                          <span className="font-mono text-[11px] text-[var(--text-muted)]">{meta.percent}%</span>
                        </div>
                        <StageProgress stages={stages} currentStage={meta.stage} status={itemStatus} language={language} stageResults={meta.stageResults} />
                        <div className="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-4 2xl:grid-cols-2 min-[1900px]:grid-cols-4">
                          {details.map(({ label, value, icon: Icon, tone }) => (
                            <div key={String(label)} className="flex min-w-0 items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-base)]/55 px-2.5 py-2">
                              <Icon className={cn('h-3.5 w-3.5 shrink-0', tone)} />
                              <div className="min-w-0"><div className="text-[11px] text-[var(--text-muted)]">{label}</div><div className="mt-0.5 truncate text-xs font-semibold text-[var(--text-primary)]" title={String(value)}>{value}</div></div>
                            </div>
                          ))}
                        </div>
                        <div className="mt-2 flex flex-wrap gap-2 text-[10px] text-[var(--text-muted)]">
                          <span>{meta.protocol}</span><span>·</span><span>{meta.methods}</span>
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            ) : (
              <div className="mt-4"><StageProgress stages={stages} currentStage={currentStage} status={activeItemStatus || runStatus} language={language} stageResults={activeItem ? gopayItemProgressMeta(activeItem, language).stageResults : undefined} /></div>
            ) : (
              <div className="mt-4"><StageProgress stages={stages} currentStage={currentStage} status={activeItemStatus || runStatus} language={language} stageResults={activeGcashProgress?.stageResults} /></div>
            )}
          </Card>
        </div>
      </div>

      {moduleKey === 'register'
        ? <RegistrationBatchAccounts items={progressItems} loading={resultsLoading} language={language} runId={runId} stages={stages} selectedItemId={selectedProgressItemId} onSelectItem={selectProgressItem} />
        : <ResultsTable items={runItems} loading={resultsLoading} language={language} moduleKey={moduleKey} entryMode={runEntryMode} currentRunId={runId} selectedItemId={selectedProgressItemId} paymentEnabled={['upi', 'kakao'].includes(moduleKey) ? paymentEnabledForRun : undefined} codexEnabled={['upi', 'kakao', 'gcash'].includes(moduleKey) ? codexEnabledForRun : undefined} onSelectItem={selectProgressItem} onCodexStatusesChange={['upi', 'kakao', 'gcash'].includes(moduleKey) ? setUpiCodexByAccount : undefined} onHistoryChanged={['upi', 'kakao', 'gcash'].includes(moduleKey) && runId ? () => loadResults(runId) : undefined} onRunCreated={['upi', 'kakao'].includes(moduleKey) ? adoptCreatedRun : undefined} selectedAccountIds={['kakao', 'gcash', 'gopay'].includes(moduleKey) ? selectedAccounts : undefined} onSelectedAccountIdsChange={['kakao', 'gcash', 'gopay'].includes(moduleKey) ? setSelectedAccounts : undefined} selectionDisabled={runActive} />}

      {moduleKey === 'register' || moduleKey === 'upi' || moduleKey === 'kakao' || (moduleKey === 'gopay' && mode !== 'existing_accounts') ? null : (
        <Card className="overflow-hidden p-0">
          <div className="flex flex-wrap items-center gap-3 border-b border-[var(--border)] px-4 py-3">
            <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent)]"><Users className="h-4 w-4" /></span>
            <div className="min-w-0 flex-1">
              <h2 className="text-base font-semibold text-[var(--text-primary)]">{text(language, '账号目录', 'Account directory')}</h2>
              <p className="mt-0.5 text-xs text-[var(--text-muted)]">{['pix', 'ideal', 'gcash', 'paypal', 'gopay'].includes(moduleKey) ? text(language, '在这里筛选并勾选账号；切换到“已有账号”模式后按选择顺序运行。', 'Filter and select accounts here; existing-account mode runs the selection.') : text(language, '查看注册账号的套餐、有效性和凭证状态。', 'Review registered-account plan, validity, and credential status.')}</p>
            </div>
            {['pix', 'ideal', 'gcash', 'paypal', 'gopay'].includes(moduleKey) ? <Badge variant="secondary">{text(language, `已选 ${selectedAccounts.size}`, `${selectedAccounts.size} selected`)}</Badge> : <Badge variant="secondary">{text(language, '只读', 'Read only')}</Badge>}
          </div>
          <div className="p-4">
            <AccountSelector
              selected={selectedAccounts}
              onSelectedChange={setSelectedAccounts}
              disabled={runActive}
              language={language}
              enhanced
              selectable={['pix', 'ideal', 'gcash', 'paypal', 'gopay'].includes(moduleKey)}
              showSort={['pix', 'ideal', 'gcash', 'paypal', 'gopay'].includes(moduleKey)}
              activityModule={moduleKey}
              showOaiChainAudit={moduleKey === 'paypal'}
              allowCodexFollowup={['paypal', 'gcash'].includes(moduleKey)}
              codexFollowup={config.codex_followup || {}}
            />
          </div>
        </Card>
      )}
    </div>
  )
}
