/* eslint-disable @typescript-eslint/no-explicit-any */
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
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
  Copy,
  Download,
  Ellipsis,
  ExternalLink,
  FileKey2,
  Image as ImageIcon,
  Loader2,
  Mail,
  Minus,
  MonitorUp,
  RefreshCw,
  RotateCcw,
  Search,
  ShieldCheck,
  Trash2,
  XCircle,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { GCASH_PROGRESS_STAGES, GCASH_STAGE_META, buildGcashProgress } from '@/lib/gcash-progress'
import { buildKakaoProgress, type KakaoProgressModel, type KakaoStageState, type KakaoWorkflowStatus } from '@/lib/kakao-progress'
import { apiDownload, apiFetch, cn, triggerBrowserDownload } from '@/lib/utils'

type KakaoAccountResultsProps = {
  moduleKey?: 'kakao' | 'gcash'
  items: any[]
  loading: boolean
  language: string
  currentRunId?: string
  selectedItemId?: string
  paymentEnabled?: boolean
  codexEnabled?: boolean
  onSelectItem?: (item: any | null, itemId?: string) => void
  onCodexStatusesChange?: (statuses: Record<string, any>) => void
  onHistoryChanged?: () => void | Promise<void>
  onRunCreated?: (response: any) => void
  selectedAccountIds?: ReadonlySet<string>
  onSelectedAccountIdsChange?: (selected: Set<string>) => void
  selectionDisabled?: boolean
}

type ViewMode = 'current' | 'history'
type FilterValue =
  | 'all'
  | 'running'
  | 'linked'
  | 'failed'
  | 'post_pending'
  | 'payment_issue'
  | 'plus_pending'
  | 'codex_pending'
  | 'complete'
  | 'attention'

type StateTone = 'success' | 'active' | 'error' | 'warning' | 'neutral'
type BadgeVariant = 'default' | 'success' | 'warning' | 'danger' | 'secondary'

type StageState = {
  key: string
  zh: string
  en: string
  valueZh: string
  valueEn: string
  tone: StateTone
  elapsed: string
  timingKeys?: string[]
  active?: boolean
}

type PostState = {
  key: 'payment' | 'plus' | 'codex'
  zh: string
  en: string
  valueZh: string
  valueEn: string
  tone: StateTone
  pending: boolean
}

type AccountMeta = {
  item: any
  id: string
  accountId: string
  email: string
  url: string
  gcashQrImage: {
    available: boolean
    url: string
    filename: string
    width: number
    height: number
    copied: boolean
    copiedAt: string
  }
  gcashBrowserControl: {
    headless: boolean
    visible: boolean
    canShow: boolean
    requested: boolean
  }
  planLabel: string
  rawStatus: string
  workflowStatus: KakaoWorkflowStatus
  active: boolean
  mainFailed: boolean
  mainLabelZh: string
  mainLabelEn: string
  mainTone: StateTone
  progress: number
  elapsed: string
  activity: string
  post: PostState[]
  stages: StageState[]
  fullComplete: boolean
  needsAttention: boolean
  paymentIssue: boolean
  plusPending: boolean
  codexPending: boolean
  postPending: boolean
  codex: any
  subscriptionCancelled: boolean
  progressModel: KakaoProgressModel
  selectable: boolean
  selectionReason: string
}

const ACTIVE_STATUSES = new Set(['pending', 'claimed', 'queued', 'running', 'registering', 'extracting', 'cancel_requested'])
const FAILURE_STATUSES = new Set(['failed', 'cancelled', 'interrupted', 'banned'])
const TERMINAL_STATUSES = new Set(['succeeded', 'failed', 'cancelled', 'interrupted', 'banned'])
const HISTORY_PAGE_SIZE_OPTIONS = [10, 20, 50]
const PAYMENT_ERROR_STATUSES = new Set(['error', 'failed', 'cancelled', 'expired'])
const CODEX_ACTIVE_STATUSES = new Set(['queued', 'running'])
const CODEX_ERROR_STATUSES = new Set(['failed', 'interrupted', 'deactivated'])
const CODEX_TERMINAL_STATUSES = new Set(['succeeded', 'failed', 'cancelled', 'interrupted', 'skipped', 'deactivated'])
const EMPTY_SELECTED_ACCOUNT_IDS = new Set<string>()

const KAKAO_STATUS_LABELS: Record<KakaoWorkflowStatus, [string, string]> = {
  not_run: ['未运行', 'Not run'],
  queued: ['排队中', 'Queued'],
  registering: ['账号准备中', 'Preparing account'],
  preflight: ['预检中', 'Preflight'],
  extracting_link: ['韩国提链中', 'Extracting Kakao link'],
  link_ready: ['链接已生成', 'Link ready'],
  paying: ['支付 API 处理中', 'Payment API processing'],
  payment_failed: ['支付 API 失败', 'Payment API failed'],
  plus_rechecking: ['Plus 复检中', 'Plus verification'],
  plus_recheck_failed: ['Plus 复检失败', 'Plus verification failed'],
  cancelling_renewal: ['取消续订中', 'Cancelling renewal'],
  cancellation_failed: ['取消续订失败', 'Renewal cancellation failed'],
  banned: ['账号已封禁', 'Account banned'],
  blocked: ['提链被阻止', 'Link blocked'],
  not_eligible: ['账号不符合条件', 'Account not eligible'],
  uncertain: ['状态待确认', 'Status uncertain'],
  completed: ['全流程完成', 'Workflow completed'],
  cancelled: ['已取消', 'Cancelled'],
  link_failed: ['韩国提链失败', 'Kakao link failed'],
}

const FILTER_GROUPS: Array<{ labelZh: string; labelEn: string; options: Array<{ value: FilterValue; zh: string; en: string }> }> = [
  {
    labelZh: '主流程',
    labelEn: 'Main flow',
    options: [
      { value: 'running', zh: '正在运行', en: 'Running' },
      { value: 'linked', zh: '提链成功', en: 'Link succeeded' },
      { value: 'failed', zh: '提链失败', en: 'Link failed' },
    ],
  },
  {
    labelZh: '后处理',
    labelEn: 'Post-processing',
    options: [
      { value: 'post_pending', zh: '后处理待完成', en: 'Post-processing pending' },
      { value: 'payment_issue', zh: '支付 API 异常', en: 'Payment API issue' },
      { value: 'plus_pending', zh: 'Plus 待确认', en: 'Plus pending' },
      { value: 'codex_pending', zh: 'Codex 待补跑', en: 'Codex pending' },
    ],
  },
  {
    labelZh: '结果',
    labelEn: 'Result',
    options: [
      { value: 'complete', zh: '全流程完成', en: 'Full workflow complete' },
      { value: 'attention', zh: '需要处理', en: 'Needs attention' },
    ],
  },
]

function t(language: string, zh: string, en: string) {
  return language === 'zh-CN' ? zh : en
}

function runItemResult(item: any) {
  if (item?.result && typeof item.result === 'object') return item.result
  if (item?.result_summary_json && typeof item.result_summary_json === 'object') return item.result_summary_json
  return {}
}

function queuedCodexFollowup(item: any) {
  const result = runItemResult(item)
  const followup = result.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
  const taskId = String(followup.task_id || '').trim()
  return followup.queued && taskId ? { followup, taskId } : null
}

function parseDate(value: unknown) {
  if (!value) return null
  const raw = String(value).trim()
  if (!raw) return null
  // Database timestamps are stored as UTC but may arrive without an offset.
  // Mark those values explicitly so browsers do not reinterpret them as local time.
  const normalized = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(raw)
    ? `${raw.replace(' ', 'T')}Z`
    : raw
  const date = new Date(normalized)
  return Number.isNaN(date.getTime()) ? null : date
}

function formatDurationSeconds(value: number | null | undefined) {
  if (!Number.isFinite(Number(value)) || Number(value) < 0) return '—'
  const seconds = Math.max(0, Math.round(Number(value)))
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  if (minutes < 60) return `${minutes}m ${rest}s`
  const hours = Math.floor(minutes / 60)
  return `${hours}h ${minutes % 60}m`
}

function formatDuration(startedAt: unknown, finishedAt: unknown, now: number, active = false) {
  const started = parseDate(startedAt)
  const finished = parseDate(finishedAt)
  if (!started) return '—'
  const end = finished?.getTime() ?? (active ? now : 0)
  if (!end) return '—'
  return formatDurationSeconds((end - started.getTime()) / 1000)
}

function formatActivity(value: unknown, language: string, now: number) {
  const date = parseDate(value)
  if (!date) return '—'
  const seconds = Math.max(0, Math.round((now - date.getTime()) / 1000))
  if (seconds < 45) return t(language, '刚刚', 'Just now')
  if (seconds < 3600) return t(language, `${Math.floor(seconds / 60)} 分钟前`, `${Math.floor(seconds / 60)}m ago`)
  if (seconds < 86400) return t(language, `${Math.floor(seconds / 3600)} 小时前`, `${Math.floor(seconds / 3600)}h ago`)
  return new Intl.DateTimeFormat(language === 'zh-CN' ? 'zh-CN' : 'en-US', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(date)
}

function normalizeStage(value: unknown) {
  const raw = String(value || '').trim().toLowerCase()
  const aliases: Record<string, string> = {
    preparation: 'preparing',
    register: 'registering',
    registration: 'registering',
    credential: 'credential_ready',
    credentials: 'credential_ready',
    parse: 'parse_credentials',
    select: 'select_accounts',
    extract: 'extracting',
    checkout: 'extracting',
    promotion: 'extracting',
    provider: 'extracting',
    save: 'saving',
    persisted: 'saving',
  }
  return aliases[raw] || raw
}

function normalizeCodexStatus(value: unknown) {
  const raw = String(value || 'not_run').trim().toLowerCase()
  if (raw === 'success') return 'succeeded'
  if (raw === 'retrying') return 'running'
  return raw || 'not_run'
}

function stageElapsed(result: any, keys: string[], now: number, active: boolean) {
  const timings = result?.stage_timings && typeof result.stage_timings === 'object' ? result.stage_timings : {}
  let total = 0
  let found = false
  keys.forEach((key) => {
    const timing = timings[key]
    if (!timing || typeof timing !== 'object') return
    const explicit = Number(timing.elapsed_seconds)
    const hasExplicit = Number.isFinite(explicit) && explicit >= 0
    const started = parseDate(timing.started_at)
    const finished = parseDate(timing.finished_at)
    if (active && started && !finished) {
      total += (hasExplicit ? explicit : 0) + Math.max(0, (now - started.getTime()) / 1000)
      found = true
      return
    }
    if (hasExplicit) {
      total += explicit
      found = true
      return
    }
    if (!started || !finished) return
    total += Math.max(0, (finished.getTime() - started.getTime()) / 1000)
    found = true
  })
  return found ? formatDurationSeconds(total) : '—'
}

function codexElapsed(codex: any, now: number) {
  if (!codex || typeof codex !== 'object') return '—'
  const status = normalizeCodexStatus(codex.status)
  const started = codex.started_at || codex.queued_at || codex.created_at
  const finished = codex.finished_at || (TERMINAL_STATUSES.has(status) || status === 'succeeded' ? codex.updated_at : null)
  return formatDuration(started, finished, now, CODEX_ACTIVE_STATUSES.has(status))
}

function LiveElapsed({ startedAt, finishedAt, active }: { startedAt: unknown; finishedAt: unknown; active: boolean }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active || finishedAt) return undefined
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [active, finishedAt])
  return <>{formatDuration(startedAt, finishedAt, now, active)}</>
}

function LiveStageElapsed({ result, keys, active, fallback }: { result: any; keys: string[]; active: boolean; fallback: string }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return undefined
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [active])
  return <>{active ? stageElapsed(result, keys, now, true) : fallback}</>
}

function toneVariant(tone: StateTone): 'default' | 'success' | 'warning' | 'danger' | 'secondary' {
  if (tone === 'success') return 'success'
  if (tone === 'error') return 'danger'
  if (tone === 'warning') return 'warning'
  if (tone === 'active') return 'default'
  return 'secondary'
}

function workflowTone(status: KakaoWorkflowStatus): StateTone {
  if (['completed', 'link_ready'].includes(status)) return 'success'
  if (['payment_failed', 'plus_recheck_failed', 'cancellation_failed', 'banned', 'blocked', 'link_failed'].includes(status)) return 'error'
  if (['uncertain', 'not_eligible', 'cancelled'].includes(status)) return 'warning'
  if (!['not_run', 'queued'].includes(status)) return 'active'
  return 'neutral'
}

function stageTone(state: KakaoStageState): StateTone {
  if (state === 'success') return 'success'
  if (state === 'active') return 'active'
  if (state === 'error') return 'error'
  if (state === 'warning') return 'warning'
  return 'neutral'
}

function stageFailure(result: any, item: any) {
  return normalizeStage(result.failed_stage || result.last_stage || (FAILURE_STATUSES.has(String(item?.status || '').toLowerCase()) ? item?.stage : ''))
}

function statusForStage(args: {
  reached: boolean
  active: boolean
  failed: boolean
  success: boolean
  waitingZh?: string
  waitingEn?: string
  activeZh?: string
  activeEn?: string
  successZh?: string
  successEn?: string
}) {
  if (args.failed) return { valueZh: '失败', valueEn: 'Failed', tone: 'error' as StateTone }
  if (args.success) return { valueZh: args.successZh || '完成', valueEn: args.successEn || 'Completed', tone: 'success' as StateTone }
  if (args.active) return { valueZh: args.activeZh || '处理中', valueEn: args.activeEn || 'In progress', tone: 'active' as StateTone }
  if (args.reached) return { valueZh: '待确认', valueEn: 'Pending confirmation', tone: 'warning' as StateTone }
  return { valueZh: args.waitingZh || '未执行', valueEn: args.waitingEn || 'Not run', tone: 'neutral' as StateTone }
}

function buildAccountMeta(
  item: any,
  codexByAccount: Record<string, any>,
  verifiedPlans: Record<string, string>,
  cancelledAccounts: Set<string>,
  language: string,
  paymentEnabled: boolean,
  codexEnabled: boolean,
  moduleKey: 'kakao' | 'gcash',
): AccountMeta {
  const linkOnly = moduleKey === 'gcash'
  const now = Date.now()
  const result = runItemResult(item)
  const id = String(item?.id || item?.run_item_id || `${item?.run_id || 'item'}-${item?.sequence || 0}`)
  const accountId = String(item?.account_id || result.account_id || '')
  const email = String(item?.email || item?.account_email || result.email || t(language, '未知账号', 'Unknown account'))
  const url = String(item?.url || item?.link || item?.long_link || item?.checkout_url || item?.result_url || result.url || result.link || '')
  const qrImage = result.gcash_qr_image && typeof result.gcash_qr_image === 'object' ? result.gcash_qr_image : {}
  const gcashQrImage = {
    available: Boolean(qrImage.available),
    url: String(qrImage.url || ''),
    filename: String(qrImage.filename || `gcash-qr-${id}.png`),
    width: Math.max(1, Number(qrImage.width || 913)),
    height: Math.max(1, Number(qrImage.height || 734)),
    copied: Boolean(qrImage.copied || qrImage.copy_status === 'success'),
    copiedAt: String(qrImage.copied_at || ''),
  }
  const browserControl = result.gcash_browser_control && typeof result.gcash_browser_control === 'object' ? result.gcash_browser_control : {}
  const gcashBrowserControl = {
    headless: Boolean(browserControl.headless),
    visible: Boolean(browserControl.visible),
    canShow: Boolean(browserControl.can_show),
    requested: Boolean(browserControl.requested),
  }
  const rawStatus = String(item?.status || item?.result_status || 'pending').trim().toLowerCase()
  const currentStage = normalizeStage(item?.stage || result.last_stage || '')
  const failedStage = stageFailure(result, item)
  const active = ACTIVE_STATUSES.has(rawStatus) && !TERMINAL_STATUSES.has(rawStatus)
  const mainFailed = FAILURE_STATUSES.has(rawStatus) && (linkOnly || !url)
  const rawPlan = String(verifiedPlans[accountId] || item?.plan_name || item?.plan_state || result.preflight_plan || 'unknown').trim().toLowerCase()
  const planLabel = ['plus', 'subscribed'].includes(rawPlan) ? 'Plus' : rawPlan === 'free' ? 'Free' : rawPlan === 'team' ? 'Team' : t(language, '待验证', 'Unverified')
  const payment = result.payment && typeof result.payment === 'object' ? result.payment : {}
  const cancellation = item?.subscription_cancellation && typeof item.subscription_cancellation === 'object'
    ? item.subscription_cancellation
    : payment.cancellation && typeof payment.cancellation === 'object'
      ? payment.cancellation
      : {}
  const subscriptionCancelled = cancelledAccounts.has(accountId) || cancellation.status === 'cancelled' || cancellation.will_renew === false || payment.cancellation_confirmed === true
  const followup = result.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
  const cachedCodex = codexByAccount[accountId] || {}
  const cachedCodexStatus = normalizeCodexStatus(cachedCodex.status)
  const followupTaskId = String(followup.task_id || '').trim()
  const cachedTaskId = String(cachedCodex.task_id || '').trim()
  const followupRecordedAt = parseDate(followup.queued_at || item?.updated_at)?.getTime() || 0
  const cachedUpdatedAt = parseDate(cachedCodex.updated_at || cachedCodex.finished_at || cachedCodex.started_at)?.getTime() || 0
  const queuedFollowupIsNewer = Boolean(followup.queued && followupTaskId) && (
    ['not_run', 'skipped'].includes(cachedCodexStatus)
    || (
      cachedTaskId !== followupTaskId
      && (!cachedTaskId || !cachedUpdatedAt || followupRecordedAt >= cachedUpdatedAt)
    )
  )
  const codex = queuedFollowupIsNewer
    ? {
        ...cachedCodex,
        status: 'queued',
        task_id: followupTaskId,
        message: t(language, 'Codex OAuth 补跑已进入队列', 'Codex OAuth follow-up is queued'),
        queued_at: followup.queued_at || item?.updated_at || cachedCodex.queued_at,
        started_at: null,
        finished_at: null,
      }
    : cachedCodex
  const progressModel = buildKakaoProgress(item, {
    paymentEnabled,
    codexEnabled,
    codex,
  })
  const gcashProgress = linkOnly ? buildGcashProgress(item, { codexEnabled, codex }) : null
  const codexStatus = linkOnly ? gcashProgress?.codexStatus || 'not_run' : progressModel.codexStatus
  const workflowStatus = progressModel.status
  const accountPool = item?.account_pool && typeof item.account_pool === 'object' ? item.account_pool : {}

  const paymentStatus = String(payment.status || '').trim().toLowerCase()
  const paymentSucceeded = Boolean(
    payment.plus_confirmed
    || payment.remote_plus_confirmed
    || payment.payment_callback_received
    || ['completed', 'succeeded', 'success', 'paid'].includes(paymentStatus),
  )
  const paymentFailed = !paymentSucceeded && (
    PAYMENT_ERROR_STATUSES.has(paymentStatus)
    || workflowStatus === 'payment_failed'
    || (failedStage === 'api_payment' && FAILURE_STATUSES.has(rawStatus))
    || (payment.remote_result && typeof payment.remote_result === 'object' && payment.remote_result.ok === false && paymentStatus === 'error')
  )
  const paymentPresent = Object.keys(payment).length > 0
  const paymentActive = active && ['api_payment', 'plus_recheck'].includes(currentStage) && !paymentSucceeded && !paymentFailed
  const paymentState: PostState = paymentFailed
    ? { key: 'payment', zh: '支付 API', en: 'Payment API', valueZh: '异常', valueEn: 'Issue', tone: 'error', pending: false }
    : paymentSucceeded
      ? { key: 'payment', zh: '支付 API', en: 'Payment API', valueZh: '成功', valueEn: 'Succeeded', tone: 'success', pending: false }
      : paymentActive || paymentPresent
        ? { key: 'payment', zh: '支付 API', en: 'Payment API', valueZh: paymentActive ? '处理中' : '待完成', valueEn: paymentActive ? 'Processing' : 'Pending', tone: paymentActive ? 'active' : 'warning', pending: true }
        : url
          ? { key: 'payment', zh: '支付 API', en: 'Payment API', valueZh: '未启用', valueEn: 'Disabled', tone: 'neutral', pending: true }
          : { key: 'payment', zh: '支付 API', en: 'Payment API', valueZh: '未执行', valueEn: 'Not run', tone: 'neutral', pending: true }

  const plusConfirmed = ['plus', 'subscribed'].includes(rawPlan) || payment.plus_confirmed === true
  const plusFailed = !plusConfirmed && FAILURE_STATUSES.has(rawStatus) && (
    workflowStatus === 'plus_recheck_failed' || failedStage === 'plus_recheck'
  )
  const plusActive = active && currentStage === 'plus_recheck'
  const plusReached = progressModel.plusRecheckReached || paymentSucceeded
  const plusState: PostState = plusConfirmed
    ? { key: 'plus', zh: 'Plus', en: 'Plus', valueZh: '已确认', valueEn: 'Confirmed', tone: 'success', pending: false }
    : plusFailed
      ? { key: 'plus', zh: 'Plus', en: 'Plus', valueZh: '确认失败', valueEn: 'Verification failed', tone: 'error', pending: false }
      : plusActive
        ? { key: 'plus', zh: 'Plus', en: 'Plus', valueZh: '复检中', valueEn: 'Verifying', tone: 'active', pending: true }
        : plusReached
          ? { key: 'plus', zh: 'Plus', en: 'Plus', valueZh: '待确认', valueEn: 'Pending', tone: 'warning', pending: true }
          : { key: 'plus', zh: 'Plus', en: 'Plus', valueZh: '未执行', valueEn: 'Not run', tone: 'neutral', pending: false }

  const codexSucceeded = codexStatus === 'succeeded'
  const codexFailed = CODEX_ERROR_STATUSES.has(codexStatus)
  const codexActive = CODEX_ACTIVE_STATUSES.has(codexStatus)
  const codexState: PostState = codexSucceeded
    ? { key: 'codex', zh: 'Codex', en: 'Codex', valueZh: '成功', valueEn: 'Succeeded', tone: 'success', pending: false }
    : codexFailed
      ? { key: 'codex', zh: 'Codex', en: 'Codex', valueZh: '失败', valueEn: 'Failed', tone: 'error', pending: false }
      : codexActive
        ? { key: 'codex', zh: 'Codex', en: 'Codex', valueZh: codexStatus === 'queued' ? '等待补跑' : '补跑中', valueEn: codexStatus === 'queued' ? 'Queued' : 'Running', tone: codexStatus === 'queued' ? 'warning' : 'active', pending: true }
        : { key: 'codex', zh: 'Codex', en: 'Codex', valueZh: '未补跑', valueEn: 'Not run', tone: 'neutral', pending: true }

  const setupKeys = ['preparing', 'registering', 'credential_ready', 'parse_credentials', 'select_accounts']
  const setupReached = Boolean(item?.started_at) || !['pending', 'queued'].includes(rawStatus)
  const setupActive = active && setupKeys.includes(currentStage)
  const setupFailed = mainFailed && setupKeys.includes(failedStage)
  const setupSuccess = Boolean(result.account_id || item?.account_id || ['preflight', 'extracting', 'saving', 'api_payment', 'plus_recheck', 'subscription_cancel', 'codex_followup', 'completed'].includes(currentStage) || url)
  const setupStatus = statusForStage({ reached: setupReached, active: setupActive, failed: setupFailed, success: setupSuccess })
  const preflightReached = setupSuccess || currentStage === 'preflight'
  const preflightActive = active && currentStage === 'preflight'
  const preflightFailed = mainFailed && failedStage === 'preflight'
  const preflightSuccess = Boolean(result.preflight_plan || ['extracting', 'saving', 'api_payment', 'plus_recheck', 'subscription_cancel', 'codex_followup', 'completed'].includes(currentStage) || url)
  const preflightStatus = statusForStage({ reached: preflightReached, active: preflightActive, failed: preflightFailed, success: preflightSuccess })
  const extractActive = active && ['extracting', 'saving'].includes(currentStage)
  const extractFailed = mainFailed && ['extracting', 'saving'].includes(failedStage)
  const extractStatus = statusForStage({ reached: preflightSuccess, active: extractActive, failed: extractFailed, success: Boolean(url), successZh: '已提链', successEn: 'Linked' })

  const codexDuration = codexElapsed(codex, now)
  const poolStateKnown = Object.keys(accountPool).length > 0
  const selectable = Boolean(accountId)
    && !active
    && (poolStateKnown ? accountPool.selectable !== false : !plusConfirmed)
  const selectionReason = !accountId
    ? t(language, '账号未入库', 'Account is not in the library')
    : active
      ? t(language, '账号正在运行', 'Account is currently running')
      : String(accountPool.reason || '')
  const stages: StageState[] = [
    { key: 'setup', zh: '账号准备', en: 'Account setup', ...setupStatus, tone: stageTone(progressModel.stageStates.kakao_account_setup), elapsed: stageElapsed(result, setupKeys, now, setupActive), timingKeys: setupKeys, active: setupActive },
    { key: 'preflight', zh: '运行预检', en: 'Preflight', ...preflightStatus, tone: stageTone(progressModel.stageStates.kakao_preflight), elapsed: stageElapsed(result, ['preflight'], now, preflightActive), timingKeys: ['preflight'], active: preflightActive },
    { key: 'extracting', zh: '提取链接', en: 'Extract link', ...extractStatus, tone: stageTone(progressModel.stageStates.kakao_generate_link), elapsed: stageElapsed(result, ['extracting', 'saving'], now, extractActive), timingKeys: ['extracting', 'saving'], active: extractActive },
    { key: 'api_payment', zh: '支付 API', en: 'Payment API', valueZh: paymentState.valueZh, valueEn: paymentState.valueEn, tone: stageTone(progressModel.stageStates.kakao_api_payment), elapsed: stageElapsed(result, ['api_payment'], now, paymentActive), timingKeys: ['api_payment'], active: paymentActive },
    { key: 'plus_recheck', zh: 'Plus 复检', en: 'Plus verification', valueZh: plusState.valueZh, valueEn: plusState.valueEn, tone: stageTone(progressModel.stageStates.kakao_plus_recheck), elapsed: stageElapsed(result, ['plus_recheck'], now, plusActive), timingKeys: ['plus_recheck'], active: plusActive },
    { key: 'codex_followup', zh: 'Codex 补跑', en: 'Codex follow-up', valueZh: codexState.valueZh, valueEn: codexState.valueEn, tone: stageTone(progressModel.stageStates.kakao_codex_followup), elapsed: codexDuration !== '—' ? codexDuration : stageElapsed(result, ['codex_followup'], now, codexActive), timingKeys: ['codex_followup'], active: codexActive },
  ]
  const gcashStages: StageState[] = gcashProgress
    ? GCASH_PROGRESS_STAGES.filter((stage) => !['gcash_codex_followup', 'gcash_complete'].includes(stage)).map((stage) => {
        const state = gcashProgress.stageStates[stage]
        const meta = GCASH_STAGE_META[stage]
        const activeStage = state === 'active'
        return {
          key: stage,
          zh: meta.zh,
          en: meta.en,
          valueZh: state === 'success' ? '完成' : state === 'active' ? '处理中' : state === 'error' ? '失败' : state === 'warning' ? '已停止' : '未执行',
          valueEn: state === 'success' ? 'Completed' : state === 'active' ? 'In progress' : state === 'error' ? 'Failed' : state === 'warning' ? 'Stopped' : 'Not run',
          tone: stageTone(state),
          elapsed: stageElapsed(result, meta.timingKeys, now, activeStage),
          timingKeys: meta.timingKeys,
          active: activeStage,
        }
      })
    : []

  const post = linkOnly ? [codexState] : [paymentState, plusState, codexState]
  const fullComplete = linkOnly ? gcashProgress?.tone === 'success' : progressModel.stageStates.kakao_complete === 'success'
  const primaryComplete = progressModel.linkOnlyComplete || workflowStatus === 'completed'
  const workflowLabel = KAKAO_STATUS_LABELS[workflowStatus]
  const mainLabel = gcashProgress
    ? {
        zh: gcashProgress.labelZh,
        en: gcashProgress.labelEn,
        tone: gcashProgress.tone as StateTone,
        progress: gcashProgress.progress,
      }
    : primaryComplete
    ? {
        zh: fullComplete ? '全流程完成' : '主流程完成',
        en: fullComplete ? 'Full workflow complete' : 'Main flow complete',
        tone: 'success' as StateTone,
        progress: 100,
      }
    : {
        zh: linkOnly && workflowStatus === 'extracting_link' ? 'GCash 扫码链接提取中' : linkOnly && workflowStatus === 'link_failed' ? 'GCash 扫码链接提取失败' : workflowLabel[0],
        en: linkOnly && workflowStatus === 'extracting_link' ? 'Extracting GCash QR link' : linkOnly && workflowStatus === 'link_failed' ? 'GCash QR link failed' : workflowLabel[1],
        tone: workflowTone(workflowStatus),
        progress: progressModel.progress,
      }
  const paymentIssue = paymentState.tone === 'error'
  const plusPending = plusState.pending
  const codexPending = codexActive
  const postPending = !linkOnly && Boolean(url) && !fullComplete
  const needsAttention = mainFailed
    || paymentIssue
    || ['plus_recheck_failed', 'cancellation_failed', 'banned', 'blocked', 'uncertain'].includes(workflowStatus)
    || codexFailed
    || codexStatus === 'cancelled'
  const finishedAt = item?.finished_at || (TERMINAL_STATUSES.has(rawStatus) ? item?.updated_at : null)

  return {
    item,
    id,
    accountId,
    email,
    url,
    gcashQrImage,
    gcashBrowserControl,
    planLabel,
    rawStatus,
    workflowStatus,
    active,
    mainFailed,
    mainLabelZh: mainLabel.zh,
    mainLabelEn: mainLabel.en,
    mainTone: mainLabel.tone,
    progress: mainLabel.progress,
    elapsed: formatDuration(item?.started_at, finishedAt, now, active),
    activity: formatActivity(item?.updated_at || item?.finished_at || item?.started_at, language, now),
    post,
    stages: linkOnly ? gcashStages : stages,
    fullComplete,
    needsAttention,
    paymentIssue,
    plusPending,
    codexPending,
    postPending,
    codex,
    subscriptionCancelled,
    progressModel,
    selectable,
    selectionReason,
  }
}

function matchesFilter(meta: AccountMeta, filter: FilterValue) {
  if (filter === 'all') return true
  if (filter === 'running') return meta.active
  if (filter === 'linked') return Boolean(meta.url)
  if (filter === 'failed') return meta.mainFailed
  if (filter === 'post_pending') return meta.postPending
  if (filter === 'payment_issue') return meta.paymentIssue
  if (filter === 'plus_pending') return meta.plusPending
  if (filter === 'codex_pending') return meta.codexPending
  if (filter === 'complete') return meta.fullComplete
  if (filter === 'attention') return meta.needsAttention
  return true
}

function StateIcon({ tone, className = 'h-3 w-3' }: { tone: StateTone; className?: string }) {
  if (tone === 'success') return <Check className={className} />
  if (tone === 'active') return <Loader2 className={cn(className, 'animate-spin')} />
  if (tone === 'error') return <XCircle className={className} />
  if (tone === 'warning') return <AlertCircle className={className} />
  return <Minus className={className} />
}

function ActionMenuItem({ icon, title, description, tone, disabled = false, onSelect }: {
  icon: ReactNode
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

function GcashQrPanel({ meta, language, onMessage, onCopied }: { meta: AccountMeta; language: string; onMessage: (message: string) => void; onCopied?: () => void }) {
  const [blob, setBlob] = useState<Blob | null>(null)
  const [objectUrl, setObjectUrl] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [copying, setCopying] = useState(false)
  const image = meta.gcashQrImage

  useEffect(() => {
    let alive = true
    let nextObjectUrl = ''
    setBlob(null)
    setObjectUrl('')
    setError('')
    setLoading(false)
    if (!image.available || !image.url) return () => { alive = false }
    setLoading(true)
    const path = image.url.replace(/^\/api(?=\/)/, '')
    void apiDownload(path)
      .then(({ blob: downloaded }) => {
        if (!alive) return
        nextObjectUrl = URL.createObjectURL(downloaded)
        setBlob(downloaded)
        setObjectUrl(nextObjectUrl)
      })
      .catch((caught) => {
        if (alive) setError(caught instanceof Error ? caught.message : String(caught))
      })
      .finally(() => { if (alive) setLoading(false) })
    return () => {
      alive = false
      if (nextObjectUrl) URL.revokeObjectURL(nextObjectUrl)
    }
  }, [image.available, image.url, meta.id])

  const copyImage = async () => {
    if (!blob) return
    if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') {
      onMessage(t(language, '当前浏览器不支持复制图片，请使用下载按钮保存 PNG。', 'This browser cannot copy images; use the download button to save the PNG.'))
      return
    }
    setCopying(true)
    try {
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })])
      await apiFetch(`/workbenches/gcash/items/${encodeURIComponent(meta.id)}/qr-image/copied`, { method: 'POST' })
      onCopied?.()
      onMessage(t(language, `${meta.email} 的完整二维码图片已复制。`, `The complete QR image for ${meta.email} was copied.`))
    } catch (caught) {
      onMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setCopying(false)
    }
  }

  if (!image.available) {
    return (
      <div className="flex min-h-48 items-center justify-center border-t border-[var(--border)] px-4 pt-3 text-center text-xs text-[var(--text-muted)] xl:border-l xl:border-t-0 xl:pt-0">
        <div><ImageIcon className="mx-auto mb-2 h-5 w-5" />{t(language, '二维码生成后显示在这里', 'The QR image will appear here')}</div>
      </div>
    )
  }

  return (
    <section className="min-w-0 border-t border-[var(--border)] pt-3 xl:border-l xl:border-t-0 xl:pl-3 xl:pt-0" aria-label={t(language, 'GCash 二维码图片', 'GCash QR image')}>
      <div className="mb-2 flex items-center justify-between gap-2">
        <div className="min-w-0"><div className="text-xs font-semibold text-[var(--text-primary)]">{t(language, '完整 GCash 二维码', 'Complete GCash QR image')}</div><div className="text-[10px] text-[var(--text-muted)]">{image.width} x {image.height} PNG</div></div>
        <div className="flex shrink-0 gap-1">
          <button type="button" className="table-action-btn h-8 w-8" disabled={!blob || copying || image.copied} onClick={() => { void copyImage() }} title={image.copied ? t(language, '二维码图片已复制', 'QR image already copied') : t(language, '复制二维码图片', 'Copy QR image')}>{copying ? <Loader2 className="h-4 w-4 animate-spin" /> : image.copied ? <Check className="h-4 w-4 text-emerald-500" /> : <Clipboard className="h-4 w-4" />}</button>
          <button type="button" className="table-action-btn h-8 w-8" disabled={!blob} onClick={() => { if (blob) triggerBrowserDownload(blob, image.filename) }} title={t(language, '下载二维码 PNG', 'Download QR PNG')}><Download className="h-4 w-4" /></button>
        </div>
      </div>
      <div className="flex aspect-[913/734] w-full items-center justify-center overflow-hidden border border-[var(--border)] bg-white">
        {loading ? <Loader2 className="h-5 w-5 animate-spin text-slate-500" /> : error ? <div className="px-4 text-center text-xs text-red-500">{error}</div> : objectUrl ? <img src={objectUrl} alt={t(language, `${meta.email} 的 GCash 二维码`, `GCash QR code for ${meta.email}`)} className="h-full w-full object-contain" /> : null}
      </div>
    </section>
  )
}

function getPrimaryToken(account: any) {
  if (account?.primary_token) return String(account.primary_token)
  const credentials = Array.isArray(account?.credentials) ? account.credentials : []
  const primary = credentials.find((entry: any) => entry?.scope === 'platform' && entry?.is_primary && entry?.value)
    || credentials.find((entry: any) => entry?.scope === 'platform' && entry?.credential_type === 'token' && entry?.value)
  return String(primary?.value || '')
}

function historyItemTime(item: any) {
  const value = item?.updated_at || item?.finished_at || item?.run_created_at || item?.created_at
  const parsed = value ? Date.parse(String(value)) : 0
  return Number.isFinite(parsed) ? parsed : 0
}

function dedupeHistoryByEmail(items: any[]) {
  const merged = new Map<string, any>()
  items.forEach((item, index) => {
    const result = runItemResult(item)
    const email = String(item?.email || item?.account_email || result.email || '').trim().toLowerCase()
    const accountId = String(item?.account_id || result.account_id || '').trim()
    const key = email ? `email:${email}` : accountId ? `account:${accountId}` : `row:${item?.id || item?.run_item_id || index}`
    const previous = merged.get(key)
    if (!previous) {
      merged.set(key, { ...item })
      return
    }
    const latest = historyItemTime(item) >= historyItemTime(previous) ? item : previous
    const older = latest === item ? previous : item
    merged.set(key, {
      ...latest,
      account_id: latest?.account_id || runItemResult(latest).account_id || older?.account_id || runItemResult(older).account_id || null,
      account_pool: Object.keys(latest?.account_pool || {}).length > 0 ? latest.account_pool : older?.account_pool || {},
    })
  })
  return Array.from(merged.values()).sort((left, right) => historyItemTime(right) - historyItemTime(left))
}

export function KakaoAccountResults({
  moduleKey = 'kakao',
  items,
  loading,
  language,
  currentRunId = '',
  selectedItemId = '',
  paymentEnabled = false,
  codexEnabled = false,
  onSelectItem,
  onCodexStatusesChange,
  onHistoryChanged,
  onRunCreated,
  selectedAccountIds,
  onSelectedAccountIdsChange,
  selectionDisabled = false,
}: KakaoAccountResultsProps) {
  const linkOnly = moduleKey === 'gcash'
  const [view, setView] = useState<ViewMode>('current')
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<FilterValue>('all')
  const [historyPage, setHistoryPage] = useState(1)
  const [historyPageSize, setHistoryPageSize] = useState(20)
  const [expandedId, setExpandedId] = useState('')
  const [historyItems, setHistoryItems] = useState<any[]>([])
  const [historyTotal, setHistoryTotal] = useState(0)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyError, setHistoryError] = useState('')
  const [copied, setCopied] = useState('')
  const [copyingImageIds, setCopyingImageIds] = useState<Set<string>>(new Set())
  const [copiedImageIds, setCopiedImageIds] = useState<Set<string>>(new Set())
  const [refreshing, setRefreshing] = useState(false)
  const [clearingFailed, setClearingFailed] = useState(false)
  const [cancellingAccountId, setCancellingAccountId] = useState('')
  const [refreshingSessionAccountIds, setRefreshingSessionAccountIds] = useState<Set<string>>(new Set())
  const [verifyingAccountId, setVerifyingAccountId] = useState('')
  const [codexAccountId, setCodexAccountId] = useState('')
  const [retryingItemId, setRetryingItemId] = useState('')
  const [openingBrowserItemId, setOpeningBrowserItemId] = useState('')
  const [cancelledAccounts, setCancelledAccounts] = useState<Set<string>>(new Set())
  const [verifiedPlans, setVerifiedPlans] = useState<Record<string, string>>({})
  const [codexByAccount, setCodexByAccount] = useState<Record<string, any>>({})
  const [message, setMessage] = useState('')
  const historyRequestIdRef = useRef(0)

  const loadHistory = useCallback(async (signal?: AbortSignal) => {
    const requestId = ++historyRequestIdRef.current
    setHistoryLoading(true)
    setHistoryError('')
    setHistoryItems([])
    try {
      const response = await apiFetch(`/workbenches/${moduleKey}/results?page=${historyPage}&page_size=${historyPageSize}`, { signal })
      if (requestId !== historyRequestIdRef.current) return
      const nextItems = Array.isArray(response?.items) ? response.items : Array.isArray(response) ? response : []
      const nextTotal = Number(response?.total ?? nextItems.length)
      setHistoryItems(nextItems)
      setHistoryTotal(Number.isFinite(nextTotal) ? Math.max(0, nextTotal) : 0)
    } catch (caught) {
      if (requestId !== historyRequestIdRef.current || (caught as { name?: string })?.name === 'AbortError') return
      setHistoryError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      if (requestId === historyRequestIdRef.current) setHistoryLoading(false)
    }
  }, [historyPage, historyPageSize, moduleKey])

  useEffect(() => {
    if (view !== 'history') return undefined
    const controller = new AbortController()
    void loadHistory(controller.signal)
    return () => controller.abort()
  }, [loadHistory, view])

  const currentSourceItems = useMemo(
    () => currentRunId ? items.filter((item) => String(item?.run_id || '') === currentRunId) : items,
    [currentRunId, items],
  )
  const historySourceItems = useMemo(() => {
    return dedupeHistoryByEmail(historyItems)
  }, [historyItems])

  const viewSourceItems = useMemo(
    () => view === 'current' ? currentSourceItems : historySourceItems,
    [currentSourceItems, historySourceItems, view],
  )

  const accountIds = useMemo(() => Array.from(new Set(viewSourceItems.map((item) => Number(item?.account_id || runItemResult(item).account_id || 0)).filter((id) => Number.isFinite(id) && id > 0))), [viewSourceItems])
  const accountIdsKey = accountIds.join(',')

  const loadCodexStatuses = useCallback(async () => {
    const ids = accountIdsKey.split(',').map(Number).filter((id) => Number.isFinite(id) && id > 0)
    if (ids.length === 0) return
    try {
      const response = await apiFetch('/workbenches/accounts/codex-status', {
        method: 'POST',
        body: JSON.stringify({ ids }),
      })
      const nextItems = Array.isArray(response?.items) ? response.items : []
      const remoteStatuses: Record<string, any> = {}
      nextItems.forEach((entry: any) => {
        const accountId = String(entry?.account_id || '')
        if (!accountId) return
        remoteStatuses[accountId] = entry?.latest_codex && typeof entry.latest_codex === 'object' ? entry.latest_codex : {}
      })
      setCodexByAccount((current) => {
        const next = { ...current }
        Object.entries(remoteStatuses).forEach(([accountId, remote]) => {
          if (current[accountId]?.optimistic && normalizeCodexStatus(remote?.status) === 'not_run') return
          next[accountId] = remote
        })
        return next
      })
      onCodexStatusesChange?.(remoteStatuses)
    } catch {
      // Preserve the last visible state and retry on the next refresh/poll.
    }
  }, [accountIdsKey, onCodexStatusesChange])

  const queuedFollowupKey = useMemo(
    () => viewSourceItems
      .map((item) => {
        const queued = queuedCodexFollowup(item)
        if (!queued) return ''
        const result = runItemResult(item)
        const accountId = String(item?.account_id || result.account_id || '').trim()
        return accountId ? `${accountId}:${queued.taskId}` : ''
      })
      .filter(Boolean)
      .sort()
      .join(','),
    [viewSourceItems],
  )

  useEffect(() => {
    void loadCodexStatuses()
  }, [loadCodexStatuses, queuedFollowupKey])

  const hasPendingPersistedFollowup = viewSourceItems.some((item) => {
    const queued = queuedCodexFollowup(item)
    if (!queued) return false
    const result = runItemResult(item)
    const accountId = String(item?.account_id || result.account_id || '').trim()
    const live = codexByAccount[accountId] || {}
    const liveStatus = normalizeCodexStatus(live.status)
    const liveTaskId = String(live.task_id || '').trim()
    if (liveTaskId === queued.taskId) return !CODEX_TERMINAL_STATUSES.has(liveStatus)
    const followupRecordedAt = parseDate(queued.followup.queued_at || item?.updated_at)?.getTime() || 0
    const liveUpdatedAt = parseDate(live.updated_at || live.finished_at || live.started_at)?.getTime() || 0
    return !liveTaskId || !liveUpdatedAt || followupRecordedAt >= liveUpdatedAt
  })
  const hasActiveCodex = hasPendingPersistedFollowup
    || accountIds.some((accountId) => CODEX_ACTIVE_STATUSES.has(normalizeCodexStatus(codexByAccount[String(accountId)]?.status)))
  useEffect(() => {
    if (!hasActiveCodex) return undefined
    const timer = window.setInterval(() => { void loadCodexStatuses() }, 2500)
    return () => window.clearInterval(timer)
  }, [hasActiveCodex, loadCodexStatuses])

  const viewMetas = useMemo(
    () => viewSourceItems.map((item) => buildAccountMeta(item, codexByAccount, verifiedPlans, cancelledAccounts, language, paymentEnabled, codexEnabled, moduleKey)),
    [cancelledAccounts, codexByAccount, codexEnabled, language, moduleKey, paymentEnabled, verifiedPlans, viewSourceItems],
  )
  const normalizedSearch = search.trim().toLowerCase()
  const historyFiltersActive = Boolean(normalizedSearch) || filter !== 'all'
  const visibleMetas = viewMetas.filter((meta) => {
    const searchMatches = !normalizedSearch || meta.email.toLowerCase().includes(normalizedSearch) || meta.accountId.includes(normalizedSearch) || meta.id.includes(normalizedSearch)
    return searchMatches && matchesFilter(meta, filter)
  })
  const historyPageCount = Math.max(1, Math.ceil(historyTotal / historyPageSize))
  const effectiveHistoryPage = Math.min(historyPage, historyPageCount)
  const historyPageStart = (effectiveHistoryPage - 1) * historyPageSize
  const historyPageEnd = Math.min(historyPageStart + historyItems.length, historyTotal)
  const displayedMetas = visibleMetas
  const effectiveSelectedAccountIds = selectedAccountIds || EMPTY_SELECTED_ACCOUNT_IDS
  const selectableVisibleMetas = view === 'history' ? displayedMetas.filter((meta) => meta.selectable) : []
  const allVisibleSelected = selectableVisibleMetas.length > 0
    && selectableVisibleMetas.every((meta) => effectiveSelectedAccountIds.has(meta.accountId))
  const runningCount = viewMetas.filter((meta) => meta.active).length
  const linkedCount = viewMetas.filter((meta) => Boolean(meta.url)).length
  const attentionCount = viewMetas.filter((meta) => meta.needsAttention).length
  const loadingForView = view === 'current' ? loading : historyLoading
  const filterGroups = linkOnly && moduleKey !== 'gcash'
    ? FILTER_GROUPS.filter((group) => group.labelEn !== 'Post-processing')
    : FILTER_GROUPS

  useEffect(() => {
    if (historyPage !== effectiveHistoryPage) setHistoryPage(effectiveHistoryPage)
  }, [effectiveHistoryPage, historyPage])

  useEffect(() => {
    if (expandedId && !displayedMetas.some((meta) => meta.id === expandedId)) {
      setExpandedId('')
    }
  }, [displayedMetas, expandedId])

  const switchView = (nextView: ViewMode) => {
    setView(nextView)
    setFilter('all')
    setSearch('')
    setHistoryPage(1)
    setExpandedId('')
  }

  const toggleHistoryAccount = (meta: AccountMeta) => {
    if (!meta.selectable || selectionDisabled || !onSelectedAccountIdsChange) return
    const next = new Set(effectiveSelectedAccountIds)
    if (next.has(meta.accountId)) next.delete(meta.accountId)
    else next.add(meta.accountId)
    onSelectedAccountIdsChange(next)
  }

  const toggleVisibleHistoryAccounts = () => {
    if (selectionDisabled || !onSelectedAccountIdsChange || selectableVisibleMetas.length === 0) return
    const next = new Set(effectiveSelectedAccountIds)
    if (allVisibleSelected) selectableVisibleMetas.forEach((meta) => next.delete(meta.accountId))
    else selectableVisibleMetas.forEach((meta) => next.add(meta.accountId))
    onSelectedAccountIdsChange(next)
  }

  const reloadVisibleResults = () => Promise.all([
    ...(view === 'history' ? [loadHistory()] : []),
    onHistoryChanged?.(),
  ])

  const refresh = async () => {
    setRefreshing(true)
    setMessage('')
    try {
      await Promise.all([reloadVisibleResults(), loadCodexStatuses()])
      setMessage(t(language, '状态已刷新。', 'Status refreshed.'))
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setRefreshing(false)
    }
  }

  const clearFailedHistory = async () => {
    if (!window.confirm(t(language, '确认清空所有失败、取消或中断记录？成功提链不会删除。', 'Clear all failed, cancelled, or interrupted records? Successful links will be kept.'))) return
    setClearingFailed(true)
    setMessage('')
    try {
      const response = await apiFetch(`/workbenches/${moduleKey}/results/clear-failed`, { method: 'POST' })
      setMessage(t(language, `已清空 ${Number(response?.deleted_items || 0)} 条失败记录。`, `${Number(response?.deleted_items || 0)} failed records cleared.`))
      await reloadVisibleResults()
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setClearingFailed(false)
    }
  }

  const copyValue = async (value: string, key: string, successMessage: string) => {
    if (!value) return
    await writeClipboard(value)
    setCopied(key)
    setMessage(successMessage)
    window.setTimeout(() => setCopied(''), 1200)
  }

  const copyGcashImage = async (meta: AccountMeta) => {
    if (!linkOnly || !meta.gcashQrImage.available || meta.gcashQrImage.copied || copiedImageIds.has(meta.id)) return
    if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') {
      setMessage(t(language, '当前浏览器不支持复制图片，请展开详情使用下载按钮保存 PNG。', 'This browser cannot copy images; expand details and use the download button to save the PNG.'))
      return
    }
    setCopyingImageIds((current) => new Set(current).add(meta.id))
    try {
      const path = meta.gcashQrImage.url.replace(/^\/api(?=\/)/, '')
      const { blob } = await apiDownload(path)
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })])
      await apiFetch(`/workbenches/gcash/items/${encodeURIComponent(meta.id)}/qr-image/copied`, { method: 'POST' })
      setCopiedImageIds((current) => new Set(current).add(meta.id))
      setMessage(t(language, `${meta.email} 的二维码图片已复制，并已标记为复制成功。`, `The QR image for ${meta.email} was copied and marked as successful.`))
      await reloadVisibleResults()
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setCopyingImageIds((current) => {
        const next = new Set(current)
        next.delete(meta.id)
        return next
      })
    }
  }

  const copyAccountMaterial = async (meta: AccountMeta, kind: 'email' | 'token' | 'line') => {
    try {
      let value = meta.email
      if (kind !== 'email') {
        const accountId = Number(meta.accountId || 0)
        if (!accountId) return
        if (kind === 'line') {
          const response = await apiFetch(`/workbenches/accounts/${accountId}/export-line`)
          value = String(response?.line || '')
        } else {
          const account = await apiFetch(`/accounts/${accountId}`)
          value = getPrimaryToken(account)
        }
      }
      await copyValue(value, `${meta.id}-${kind}`, t(language, `${meta.email} 的${kind === 'email' ? '邮箱' : kind === 'token' ? ' Token' : '账号整行'}已复制。`, `${meta.email} copied.`))
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    }
  }

  const showGcashBrowser = async (meta: AccountMeta) => {
    setOpeningBrowserItemId(meta.id)
    setMessage('')
    try {
      const response = await apiFetch(`/workbenches/gcash/items/${encodeURIComponent(meta.id)}/show-browser`, { method: 'POST' })
      setMessage(response?.status === 'visible'
        ? t(language, `已打开 ${meta.email} 的 Roxy 窗口。`, `Opened the Roxy window for ${meta.email}.`)
        : t(language, `${meta.email} 的浏览器窗口尚不可用。`, `The browser window for ${meta.email} is not available yet.`))
      await reloadVisibleResults()
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setOpeningBrowserItemId('')
    }
  }

  const refreshAccountSession = async (meta: AccountMeta) => {
    if (!meta.accountId) return
    setRefreshingSessionAccountIds((current) => new Set(current).add(meta.accountId))
    setMessage(t(language, `${meta.email} 正在省流无头重新登录…`, `${meta.email} is signing in through the low-traffic headless flow…`))
    try {
      let response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(meta.accountId)}/session/refresh`, { method: 'POST' })
      const actionId = String(response?.action_id || '')
      if (!actionId) throw new Error('Refresh request did not return an action ID')
      while (!['succeeded', 'failed'].includes(String(response?.status || '').toLowerCase())) {
        await new Promise((resolve) => window.setTimeout(resolve, 1500))
        response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(meta.accountId)}/session/refresh/${encodeURIComponent(actionId)}`)
      }
      if (String(response?.status || '').toLowerCase() === 'failed') {
        throw new Error(String(response?.message || 'Refresh AT/Session failed'))
      }
      setMessage(t(
        language,
        `${meta.email} 已重新获取 AT 和 Session${response?.token_changed ? '，AT 已更新' : ''}。`,
        `${meta.email} refreshed its access token and session${response?.token_changed ? '; the token changed' : ''}.`,
      ))
      await reloadVisibleResults()
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setRefreshingSessionAccountIds((current) => {
        const next = new Set(current)
        next.delete(meta.accountId)
        return next
      })
    }
  }

  const verifySubscription = async (meta: AccountMeta) => {
    if (!meta.accountId) return
    setVerifyingAccountId(meta.accountId)
    setMessage('')
    try {
      const response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(meta.accountId)}/subscription/verify`, { method: 'POST' })
      const plan = String(response?.plan || 'unknown').toLowerCase()
      setVerifiedPlans((current) => ({ ...current, [meta.accountId]: plan }))
      setMessage(t(language, `${meta.email} 已验证为 ${plan === 'plus' ? 'Plus' : plan === 'free' ? 'Free' : plan}。`, `${meta.email} verified as ${plan}.`))
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setVerifyingAccountId('')
    }
  }

  const cancelSubscription = async (meta: AccountMeta) => {
    if (!meta.accountId || !window.confirm(t(language, `确认使用注册代理取消 ${meta.email} 的自动续订？`, `Cancel auto-renewal for ${meta.email} through the registration proxy?`))) return
    setCancellingAccountId(meta.accountId)
    setMessage(t(language, `${meta.email} 正在取消自动续订…`, `${meta.email} is cancelling auto-renewal…`))
    try {
      const response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(meta.accountId)}/subscription/cancel`, { method: 'POST' })
      setCancelledAccounts((current) => new Set(current).add(meta.accountId))
      setMessage(response?.already_cancelled
        ? t(language, `${meta.email} 已经取消续订。`, `${meta.email} was already set not to renew.`)
        : t(language, `${meta.email} 已取消续订。`, `${meta.email} auto-renewal was cancelled.`))
      await reloadVisibleResults()
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setCancellingAccountId('')
    }
  }

  const rerunCodex = async (meta: AccountMeta) => {
    if (!meta.accountId) return
    const previous = codexByAccount[meta.accountId]
    setCodexAccountId(meta.accountId)
    setMessage('')
    setCodexByAccount((current) => ({
      ...current,
      [meta.accountId]: { ...(current[meta.accountId] || {}), status: 'queued', message: t(language, '正在提交补跑任务…', 'Submitting follow-up task…'), queued_at: new Date().toISOString(), optimistic: true },
    }))
    try {
      const response = await apiFetch('/tasks/codex-oauth', {
        method: 'POST',
        body: JSON.stringify({ platform: 'chatgpt', ids: [Number(meta.accountId)], browser_mode: 'legacy_cloak', concurrency: 1 }),
      })
      const taskId = String(response?.task_id || response?.id || '')
      setCodexByAccount((current) => ({
        ...current,
        [meta.accountId]: { ...(current[meta.accountId] || {}), status: 'queued', task_id: taskId, message: t(language, '等待任务运行槽', 'Waiting for a task slot'), optimistic: false },
      }))
      setMessage(t(language, `${meta.email} 已进入 Codex 补跑队列。`, `${meta.email} queued for Codex follow-up.`))
      void loadCodexStatuses()
    } catch (caught) {
      setCodexByAccount((current) => {
        const next = { ...current }
        if (previous) next[meta.accountId] = previous
        else delete next[meta.accountId]
        return next
      })
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setCodexAccountId('')
    }
  }

  const retryAccount = async (meta: AccountMeta) => {
    setRetryingItemId(meta.id)
    setMessage('')
    try {
      const response = await apiFetch(`/workbenches/kakao/items/${encodeURIComponent(meta.id)}/retry`, { method: 'POST' })
      setMessage(t(language, '已为该账号创建新的补跑任务。', 'A new retry run was created for this account.'))
      onRunCreated?.(response)
      await reloadVisibleResults()
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setRetryingItemId('')
    }
  }

  const toggleDetails = (meta: AccountMeta) => {
    const nextExpanded = expandedId !== meta.id
    setExpandedId(nextExpanded ? meta.id : '')
    if (nextExpanded) onSelectItem?.(meta.item, meta.id)
  }

  return (
    <Card className="overflow-hidden p-0">
      <div className="flex flex-wrap items-center gap-2 border-b border-[var(--border)] px-4 py-3">
        <div className="flex flex-wrap gap-1 rounded-lg bg-[var(--bg-input)] p-1" role="tablist" aria-label={t(language, '账号视图', 'Account view')}>
          {([
            ['current', t(language, '当前任务', 'Current run'), currentSourceItems.length],
            ['history', t(language, '账号历史', 'Account history'), historyTotal],
          ] as Array<[ViewMode, string, number]>).map(([key, label, count]) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={view === key}
              onClick={() => switchView(key)}
              className={cn('inline-flex items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs font-medium transition-colors', view === key ? 'bg-[var(--accent)] text-white' : 'text-[var(--text-muted)] hover:text-[var(--text-primary)]')}
            >
              {key === 'current' ? <Activity className="h-3.5 w-3.5" /> : <CheckCircle2 className="h-3.5 w-3.5" />}
              {label}<span className={cn('rounded px-1.5 py-0.5 font-mono text-[10px]', view === key ? 'bg-white/15' : 'bg-[var(--bg-card)]')}>{count}</span>
            </button>
          ))}
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          {view === 'history' && onSelectedAccountIdsChange ? (
            <>
              <Badge variant={effectiveSelectedAccountIds.size > 0 ? 'default' : 'secondary'}>{t(language, `已选 ${effectiveSelectedAccountIds.size}`, `${effectiveSelectedAccountIds.size} selected`)}</Badge>
              {effectiveSelectedAccountIds.size > 0 ? <Button type="button" variant="outline" size="sm" onClick={() => onSelectedAccountIdsChange(new Set())} disabled={selectionDisabled}>{t(language, '清空选择', 'Clear selection')}</Button> : null}
            </>
          ) : null}
          {view === 'history' ? <Button type="button" variant="outline" size="sm" onClick={clearFailedHistory} disabled={clearingFailed || historyTotal === 0} className="border-red-500/25 text-red-500 hover:bg-red-500/10">
            {clearingFailed ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Trash2 className="mr-1.5 h-3.5 w-3.5" />}
            {t(language, '清空失败/取消', 'Clear failed/cancelled')}
          </Button> : null}
          <Button type="button" variant="outline" size="sm" onClick={() => { void refresh() }} disabled={refreshing}>
            <RefreshCw className={cn('mr-1.5 h-3.5 w-3.5', refreshing && 'animate-spin')} />{t(language, '刷新状态', 'Refresh status')}
          </Button>
        </div>
      </div>

      <div className="grid gap-2 border-b border-[var(--border)] bg-[var(--bg-pane)]/35 p-3 sm:grid-cols-3">
        {[
          [t(language, '当前账号', 'Accounts'), viewMetas.length, t(language, `${runningCount} 个运行中`, `${runningCount} running`)],
          [t(language, '链接已生成', 'Links generated'), linkedCount, t(language, '可直接复制或打开', 'Ready to copy or open')],
          [t(language, '需要处理', 'Needs attention'), attentionCount, t(language, '未执行不会显示为完成', 'Not-run stages stay incomplete')],
        ].map(([label, value, description]) => (
          <div key={String(label)} className="rounded-lg border border-[var(--border)] bg-[var(--bg-card)] px-3 py-2.5">
            <div className="text-[11px] text-[var(--text-muted)]">{label}</div>
            <div className="mt-0.5 text-xl font-semibold text-[var(--text-primary)]">{value}</div>
            <div className="mt-0.5 text-[10px] text-[var(--text-muted)]">{description}</div>
          </div>
        ))}
      </div>

      <div className="flex flex-col gap-3 border-b border-[var(--border)] px-4 py-3 lg:flex-row lg:items-end">
        <label className="min-w-0 flex-1 text-[11px] font-medium text-[var(--text-secondary)]">
          {view === 'history' ? t(language, '搜索当前页账号', 'Search current page') : t(language, '搜索账号', 'Search account')}
          <span className="relative mt-1 block">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" />
            <input value={search} onChange={(event) => setSearch(event.target.value)} type="search" placeholder={t(language, '邮箱或账号 ID', 'Email or account ID')} className="control-surface control-surface-compact w-full !pl-9" />
          </span>
        </label>
        <label className="min-w-56 text-[11px] font-medium text-[var(--text-secondary)]">
          {view === 'history' ? t(language, '筛选当前页状态', 'Filter current page') : t(language, '状态筛选', 'Status filter')}
          <select value={filter} onChange={(event) => setFilter(event.target.value as FilterValue)} className="control-surface control-surface-compact mt-1 w-full" aria-label={t(language, '状态筛选', 'Status filter')}>
            <option value="all">{t(language, '全部状态', 'All statuses')}</option>
            {filterGroups.map((group) => (
              <optgroup key={group.labelEn} label={t(language, group.labelZh, group.labelEn)}>
                {group.options.map((option) => <option key={option.value} value={option.value}>{t(language, option.zh, option.en)}</option>)}
              </optgroup>
            ))}
          </select>
        </label>
        <div className="whitespace-nowrap text-[11px] text-[var(--text-muted)]">{view === 'history'
          ? historyFiltersActive
            ? t(language, `当前页匹配 ${visibleMetas.length} / ${viewMetas.length} · 历史 ${historyTotal}`, `${visibleMetas.length} / ${viewMetas.length} match this page · ${historyTotal} total`)
            : historyItems.length > 0
              ? t(language, `显示 ${historyPageStart + 1}-${historyPageEnd} / ${historyTotal}`, `Showing ${historyPageStart + 1}-${historyPageEnd} / ${historyTotal}`)
              : t(language, `历史 ${historyTotal}`, `${historyTotal} total`)
          : t(language, `显示 ${visibleMetas.length} / ${viewMetas.length}`, `${visibleMetas.length} / ${viewMetas.length} visible`)}</div>
      </div>

      {message ? <div className="border-b border-[var(--border)] px-4 py-2 text-xs text-[var(--text-secondary)]">{message}</div> : null}

      <div className="overflow-x-auto">
        <table className={cn('w-full text-xs', linkOnly ? 'min-w-[900px]' : 'min-w-[1120px]')}>
          <thead>
            <tr className="border-b border-[var(--border)] bg-[var(--bg-pane)]">
              {view === 'history' ? <th className="w-12 px-4 py-2.5 text-left font-medium text-[var(--text-muted)]"><input type="checkbox" checked={allVisibleSelected} disabled={selectionDisabled || selectableVisibleMetas.length === 0} onChange={toggleVisibleHistoryAccounts} className="checkbox-accent" aria-label={allVisibleSelected ? t(language, '取消选择当前页账号', 'Clear current page accounts') : t(language, '选择当前页账号', 'Select current page accounts')} /></th> : null}
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{t(language, '账号', 'Account')}</th>
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{t(language, '套餐', 'Plan')}</th>
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{t(language, '主流程', 'Main flow')}</th>
              {!linkOnly ? <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{t(language, '后处理', 'Post-processing')}</th> : null}
              <th className="px-4 py-2.5 text-left font-medium text-[var(--text-muted)]">{t(language, '最近活动', 'Last activity')}</th>
              <th className="sticky right-0 bg-[var(--bg-pane)] px-4 py-2.5 text-right font-medium text-[var(--text-muted)]">{t(language, '结果与操作', 'Result and actions')}</th>
            </tr>
          </thead>
          <tbody>
            {visibleMetas.length === 0 ? (
              <tr><td colSpan={view === 'history' ? (linkOnly ? 6 : 7) : (linkOnly ? 5 : 6)} className="px-4 py-14 text-center text-sm text-[var(--text-muted)]">{loadingForView
                ? t(language, '载入结果…', 'Loading results…')
                : view === 'history' && historyError
                  ? t(language, `账号历史加载失败：${historyError}`, `Failed to load account history: ${historyError}`)
                  : t(language, '没有符合条件的账号', 'No matching accounts')}</td></tr>
            ) : displayedMetas.map((meta) => {
              const expanded = expandedId === meta.id
              const rowSelected = selectedItemId === meta.id || expanded
              const canRetry = !linkOnly && ['failed', 'interrupted', 'cancelled'].includes(meta.rawStatus)
              const accountActionBusy = Boolean(meta.accountId)
                && (refreshingSessionAccountIds.has(meta.accountId) || [verifyingAccountId, codexAccountId, cancellingAccountId].includes(meta.accountId))
              const cancellationActive = Boolean(meta.accountId)
                && cancellingAccountId === meta.accountId
              const busy = accountActionBusy || retryingItemId === meta.id
              const codexStatus = normalizeCodexStatus(meta.codex?.status)
              const codexActive = CODEX_ACTIVE_STATUSES.has(codexStatus)
              const gcashCodexStatus = meta.progressModel.codexStatus
              const gcashCodexVariant: BadgeVariant = gcashCodexStatus === 'succeeded' ? 'success' : ['failed', 'interrupted', 'deactivated'].includes(gcashCodexStatus) ? 'danger' : ['cancelled'].includes(gcashCodexStatus) ? 'warning' : ['queued', 'running'].includes(gcashCodexStatus) ? 'default' : 'secondary'
              return (
                <Fragment key={meta.id}>
                  <tr
                    onClick={() => toggleDetails(meta)}
                    aria-selected={rowSelected}
                    className={cn('cursor-pointer border-b border-[var(--border)]/50 hover:bg-[var(--bg-hover)]', rowSelected && 'bg-[var(--accent-soft)]')}
                  >
                    {view === 'history' ? <td onClick={(event) => event.stopPropagation()} className="px-4 py-3"><input type="checkbox" checked={effectiveSelectedAccountIds.has(meta.accountId)} disabled={selectionDisabled || !meta.selectable} onChange={() => toggleHistoryAccount(meta)} className="checkbox-accent" title={meta.selectionReason || undefined} aria-label={t(language, `选择 ${meta.email}`, `Select ${meta.email}`)} /></td> : null}
                    <td className="px-4 py-3">
                      <div className="max-w-64 truncate font-medium text-[var(--text-primary)]" title={meta.email}>{meta.email}</div>
                      <div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">#{meta.accountId || meta.id}</div>
                    </td>
                    <td className="px-4 py-3"><Badge variant={meta.planLabel === 'Plus' ? 'success' : meta.planLabel === 'Free' ? 'secondary' : 'warning'}>{meta.planLabel}</Badge></td>
                    <td className="px-4 py-3">
                      <div className="flex flex-wrap items-center gap-1.5"><Badge variant={toneVariant(meta.mainTone)}><StateIcon tone={meta.mainTone} className="mr-1 h-3 w-3" />{t(language, meta.mainLabelZh, meta.mainLabelEn)}</Badge>{linkOnly && meta.progressModel.codexEnabled ? <Badge variant={gcashCodexVariant}><StateIcon tone={gcashCodexStatus === 'succeeded' ? 'success' : ['failed', 'interrupted', 'deactivated'].includes(gcashCodexStatus) ? 'error' : ['cancelled'].includes(gcashCodexStatus) ? 'warning' : ['queued', 'running'].includes(gcashCodexStatus) ? 'active' : 'neutral'} className="mr-1 h-3 w-3" />{t(language, gcashCodexStatus === 'succeeded' ? 'Codex 补跑成功' : ['failed', 'interrupted', 'deactivated'].includes(gcashCodexStatus) ? 'Codex 补跑失败' : gcashCodexStatus === 'cancelled' ? 'Codex 补跑已取消' : gcashCodexStatus === 'queued' ? 'Codex 等待补跑' : gcashCodexStatus === 'running' ? 'Codex 补跑中' : 'Codex 未补跑', gcashCodexStatus === 'succeeded' ? 'Codex succeeded' : ['failed', 'interrupted', 'deactivated'].includes(gcashCodexStatus) ? 'Codex failed' : gcashCodexStatus === 'cancelled' ? 'Codex cancelled' : gcashCodexStatus === 'queued' ? 'Codex queued' : gcashCodexStatus === 'running' ? 'Codex running' : 'Codex not run')}</Badge> : null}{linkOnly && (meta.gcashQrImage.copied || copiedImageIds.has(meta.id)) ? <Badge variant="success"><Check className="mr-1 h-3 w-3" />{t(language, '图片已复制', 'Image copied')}</Badge> : null}<span className="font-mono text-[10px] text-[var(--text-muted)]">{meta.progress}%</span></div>
                      <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-[var(--bg-input)]"><div className={cn('h-full rounded-full transition-all', meta.mainTone === 'error' ? 'bg-red-500' : meta.mainTone === 'success' ? 'bg-emerald-500' : 'bg-[var(--accent)]')} style={{ width: `${meta.progress}%` }} /></div>
                      <div className="mt-1 text-[10px] text-[var(--text-muted)]"><LiveElapsed startedAt={meta.item?.started_at} finishedAt={meta.item?.finished_at || (TERMINAL_STATUSES.has(meta.rawStatus) ? meta.item?.updated_at : null)} active={meta.active} /></div>
                    </td>
                    {!linkOnly ? <td className="px-4 py-3">
                      <div className="flex max-w-[360px] flex-wrap gap-1.5">
                        {meta.post.map((state) => <Badge key={state.key} variant={toneVariant(state.tone)}><StateIcon tone={state.tone} className="mr-1 h-3 w-3" />{t(language, state.zh, state.en)} · {t(language, state.valueZh, state.valueEn)}</Badge>)}
                      </div>
                    </td> : null}
                    <td className="whitespace-nowrap px-4 py-3 text-[var(--text-muted)]">{meta.activity}</td>
                    <td onClick={(event) => event.stopPropagation()} className={cn('sticky right-0 px-4 py-3', rowSelected ? 'bg-[var(--accent-soft)]' : 'bg-[var(--bg-card)]')}>
                      <div className="flex items-center justify-end gap-1.5">
                        {linkOnly ? (meta.gcashQrImage.available ? <button type="button" className="table-action-btn h-8 w-8" disabled={meta.gcashQrImage.copied || copiedImageIds.has(meta.id) || copyingImageIds.has(meta.id)} onClick={() => { void copyGcashImage(meta) }} title={meta.gcashQrImage.copied || copiedImageIds.has(meta.id) ? t(language, '二维码图片已复制', 'QR image already copied') : t(language, '复制二维码图片', 'Copy QR image')}>{copyingImageIds.has(meta.id) ? <Loader2 className="h-4 w-4 animate-spin" /> : meta.gcashQrImage.copied || copiedImageIds.has(meta.id) ? <Check className="h-4 w-4 text-emerald-500" /> : <ImageIcon className="h-4 w-4" />}</button> : null) : (meta.url ? <button type="button" className="table-action-btn h-8 w-8" onClick={() => { void copyValue(meta.url, `${meta.id}-link`, t(language, `${meta.email} 的提链链接已复制。`, `${meta.email} payment link copied.`)) }} title={t(language, '复制提链链接', 'Copy payment link')}>{copied === `${meta.id}-link` ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}</button> : null)}
                        {meta.url ? <button type="button" className="table-action-btn h-8 w-8" onClick={() => window.open(meta.url, '_blank', 'noopener,noreferrer')} title={linkOnly ? t(language, '打开扫码链接', 'Open QR link') : t(language, '打开提链链接', 'Open payment link')}><ExternalLink className="h-4 w-4" /></button> : null}
                        {linkOnly && meta.active && meta.gcashBrowserControl.canShow ? <button type="button" className="table-action-btn h-8 w-8" disabled={openingBrowserItemId === meta.id || meta.gcashBrowserControl.requested} onClick={() => { void showGcashBrowser(meta) }} title={t(language, '查看当前账号窗口', 'View this account window')}>{openingBrowserItemId === meta.id || meta.gcashBrowserControl.requested ? <Loader2 className="h-4 w-4 animate-spin" /> : <MonitorUp className="h-4 w-4" />}</button> : null}
                        <button type="button" className="table-action-btn h-8 px-2" onClick={() => toggleDetails(meta)}>{expanded ? t(language, '收起', 'Collapse') : t(language, '详情', 'Details')}<ChevronDown className={cn('ml-1 h-3.5 w-3.5 transition-transform', expanded && 'rotate-180')} /></button>
                        <DropdownMenu.Root>
                          <DropdownMenu.Trigger asChild>
                            <button type="button" className="table-action-btn h-8 w-8" aria-label={t(language, '打开账号操作', 'Open account actions')} title={t(language, '账号操作', 'Account actions')}>{busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Ellipsis className="h-4 w-4" />}</button>
                          </DropdownMenu.Trigger>
                          <DropdownMenu.Portal>
                            <DropdownMenu.Content align="end" sideOffset={6} className="z-50 w-72 rounded-lg border border-[var(--border)] bg-[var(--bg-card)] p-1.5 shadow-2xl">
                              <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{linkOnly ? t(language, '账号操作', 'Account actions') : t(language, '账号与订阅', 'Account and subscription')}</DropdownMenu.Label>
                              {canRetry ? <ActionMenuItem icon={retryingItemId === meta.id ? <Loader2 className="h-4 w-4 animate-spin" /> : <RotateCcw className="h-4 w-4" />} title={t(language, '补跑该账号', 'Retry this account')} description={t(language, '仅在没有生成链接或支付副作用时允许补跑', 'Retry only when no link or payment side effect exists')} tone="amber" disabled={Boolean(retryingItemId)} onSelect={() => { void retryAccount(meta) }} /> : null}
                              <ActionMenuItem icon={refreshingSessionAccountIds.has(meta.accountId) ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />} title={t(language, '重新获取 AT', 'Refresh access token')} description={t(language, '省流无头登录并更新 AT、Session 与 Cookie', 'Low-traffic headless sign-in updates the token, session, and cookies')} tone="emerald" disabled={!meta.accountId || refreshingSessionAccountIds.has(meta.accountId)} onSelect={() => { void refreshAccountSession(meta) }} />
                              <ActionMenuItem icon={<ShieldCheck className="h-4 w-4" />} title={t(language, '验证订阅', 'Verify subscription')} description={t(language, '使用账号 AT 实时检测 Free / Plus', 'Check Free / Plus using the account token')} tone="sky" disabled={!meta.accountId || Boolean(verifyingAccountId)} onSelect={() => { void verifySubscription(meta) }} />
                              {linkOnly && moduleKey === 'gcash' ? <ActionMenuItem icon={codexActive ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileKey2 className="h-4 w-4" />} title={codexActive ? t(language, 'Codex 补跑中', 'Codex follow-up running') : t(language, '补跑 Codex', 'Run Codex follow-up')} description={codexActive ? t(language, '状态会自动刷新', 'Status refreshes automatically') : t(language, '把该账号加入 Codex OAuth 补跑队列并接收验证码', 'Queue this account for Codex OAuth and receive the SMS code')} tone="violet" disabled={!meta.accountId || Boolean(codexAccountId) || codexActive} onSelect={() => { void rerunCodex(meta) }} /> : null}
                              {!linkOnly ? <>
                                <ActionMenuItem icon={codexActive ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileKey2 className="h-4 w-4" />} title={codexActive ? t(language, 'Codex 补跑中', 'Codex follow-up running') : t(language, '补跑 Codex', 'Run Codex follow-up')} description={codexActive ? t(language, '状态会自动刷新', 'Status refreshes automatically') : t(language, '把该账号加入 Codex OAuth 补跑队列', 'Queue this account for Codex OAuth')} tone="violet" disabled={!meta.accountId || Boolean(codexAccountId) || codexActive} onSelect={() => { void rerunCodex(meta) }} />
                                <ActionMenuItem icon={cancellationActive ? <Loader2 className="h-4 w-4 animate-spin" /> : meta.subscriptionCancelled ? <Check className="h-4 w-4" /> : <CircleStop className="h-4 w-4" />} title={meta.subscriptionCancelled ? t(language, '已取消续订', 'Renewal cancelled') : t(language, '取消订阅', 'Cancel subscription')} description={meta.subscriptionCancelled ? t(language, '取消结果已持久化', 'Cancellation is persisted') : t(language, '使用注册代理关闭自动续订', 'Disable auto-renewal through the registration proxy')} tone={meta.subscriptionCancelled ? 'emerald' : 'red'} disabled={!meta.accountId || Boolean(cancellingAccountId) || meta.subscriptionCancelled} onSelect={() => { void cancelSubscription(meta) }} />
                              </> : null}
                              <DropdownMenu.Separator className="my-1 h-px bg-[var(--border)]" />
                              <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{t(language, '复制账号资料', 'Copy account data')}</DropdownMenu.Label>
                              <ActionMenuItem icon={<Mail className="h-4 w-4" />} title={t(language, '复制邮箱', 'Copy email')} description={t(language, '复制账号邮箱地址', 'Copy the account email')} tone="neutral" onSelect={() => { void copyAccountMaterial(meta, 'email') }} />
                              <ActionMenuItem icon={<FileKey2 className="h-4 w-4" />} title={t(language, '复制 Token', 'Copy token')} description={t(language, '复制 ChatGPT Access Token', 'Copy the ChatGPT access token')} tone="amber" disabled={!meta.accountId} onSelect={() => { void copyAccountMaterial(meta, 'token') }} />
                              <ActionMenuItem icon={<Clipboard className="h-4 w-4" />} title={t(language, '复制整行', 'Copy full row')} description={t(language, '复制邮箱管理器五段格式', 'Copy the five-field mailbox-manager row')} tone="emerald" disabled={!meta.accountId} onSelect={() => { void copyAccountMaterial(meta, 'line') }} />
                            </DropdownMenu.Content>
                          </DropdownMenu.Portal>
                        </DropdownMenu.Root>
                      </div>
                    </td>
                  </tr>
                  {expanded ? (
                    <tr className="border-b border-[var(--border)] bg-[var(--bg-pane)]/35">
                      <td colSpan={view === 'history' ? (linkOnly ? 6 : 7) : (linkOnly ? 5 : 6)} className="px-4 py-3">
                        <div className="rounded-xl border border-[var(--border)] bg-[var(--bg-card)] p-3">
                          <div className="flex flex-wrap items-start justify-between gap-3">
                            <div className="min-w-0"><div className="truncate text-sm font-semibold text-[var(--text-primary)]">{meta.email}</div><div className="mt-0.5 text-[11px] text-[var(--text-muted)]">{t(language, '每个并发账号独立记录阶段；缺少历史计时的数据明确显示 —。', 'Each concurrent account has an independent timeline; unavailable legacy timings show —.')}</div></div>
                            <Badge variant={meta.fullComplete ? 'success' : meta.needsAttention ? 'warning' : meta.postPending ? 'default' : toneVariant(meta.mainTone)}>
                              {meta.fullComplete
                                ? linkOnly ? t(language, 'GCash 到账并确认 Plus', 'GCash payment and Plus confirmed') : t(language, '全流程完成', 'Full workflow complete')
                                : meta.needsAttention
                                  ? t(language, '需要处理', 'Needs attention')
                                  : meta.postPending
                                    ? codexStatus === 'running'
                                      ? t(language, 'Codex 补跑中', 'Codex follow-up running')
                                      : t(language, '等待 Codex 补跑', 'Waiting for Codex follow-up')
                                    : t(language, meta.mainLabelZh, meta.mainLabelEn)}
                            </Badge>
                          </div>
                          <div className={cn('mt-3 grid gap-3', linkOnly && 'xl:grid-cols-[minmax(0,1fr)_minmax(320px,456px)]')}>
                            <div className={cn('grid content-start gap-2 sm:grid-cols-2', linkOnly ? '2xl:grid-cols-3' : 'lg:grid-cols-4 2xl:grid-cols-7')} aria-label={t(language, '账号处理阶段', 'Account processing stages')}>
                              {meta.stages.map((stage) => (
                                <div key={stage.key} className={cn('rounded-lg border px-3 py-2.5', stage.tone === 'error' ? 'border-red-500/25 bg-red-500/5' : stage.tone === 'success' ? 'border-emerald-500/20 bg-emerald-500/5' : stage.tone === 'active' ? 'border-[var(--accent)]/35 bg-[var(--accent-soft)]' : 'border-[var(--border)] bg-[var(--bg-input)]/45')}>
                                  <div className="flex items-center gap-1.5 text-[11px] font-semibold text-[var(--text-primary)]"><StateIcon tone={stage.tone} className={cn('h-3.5 w-3.5', stage.tone === 'success' && 'text-emerald-500', stage.tone === 'error' && 'text-red-500', stage.tone === 'warning' && 'text-amber-500', stage.tone === 'active' && 'text-[var(--accent)]')} />{t(language, stage.zh, stage.en)}</div>
                                  <div className="mt-1 text-[10px] text-[var(--text-muted)]">{t(language, stage.valueZh, stage.valueEn)} · <LiveStageElapsed result={runItemResult(meta.item)} keys={stage.timingKeys || []} active={Boolean(stage.active)} fallback={stage.elapsed} /></div>
                                </div>
                              ))}
                            </div>
                            {linkOnly ? <GcashQrPanel meta={meta} language={language} onMessage={setMessage} onCopied={() => { setCopiedImageIds((current) => new Set(current).add(meta.id)); void reloadVisibleResults() }} /> : null}
                          </div>
                        </div>
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              )
            })}
          </tbody>
        </table>
      </div>
      {view === 'history' && historyTotal > 0 ? (
        <div className="flex flex-col gap-2 border-t border-[var(--border)] bg-[var(--bg-pane)]/35 px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="text-[11px] text-[var(--text-muted)]">{t(
            language,
            `第 ${effectiveHistoryPage} / ${historyPageCount} 页 · 本页 ${displayedMetas.length} 个匹配账号`,
            `Page ${effectiveHistoryPage} / ${historyPageCount} · ${displayedMetas.length} matching accounts`,
          )}</div>
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
              {t(language, '每页', 'Per page')}
              <select
                value={historyPageSize}
                onChange={(event) => { setHistoryPageSize(Number(event.target.value)); setHistoryPage(1) }}
                className="control-surface control-surface-compact !h-8 !w-20"
                aria-label={t(language, '账号历史每页数量', 'Account history page size')}
              >
                {HISTORY_PAGE_SIZE_OPTIONS.map((size) => <option key={size} value={size}>{size}</option>)}
              </select>
            </label>
            <Button type="button" variant="outline" size="sm" onClick={() => setHistoryPage(1)} disabled={effectiveHistoryPage <= 1} className="h-8 px-2">{t(language, '首页', 'First')}</Button>
            <Button type="button" variant="outline" size="sm" onClick={() => setHistoryPage((page) => Math.max(1, page - 1))} disabled={effectiveHistoryPage <= 1} className="h-8 px-2"><ChevronLeft className="mr-1 h-3.5 w-3.5" />{t(language, '上一页', 'Previous')}</Button>
            <Button type="button" variant="outline" size="sm" onClick={() => setHistoryPage((page) => Math.min(historyPageCount, page + 1))} disabled={effectiveHistoryPage >= historyPageCount} className="h-8 px-2">{t(language, '下一页', 'Next')}<ChevronRight className="ml-1 h-3.5 w-3.5" /></Button>
            <Button type="button" variant="outline" size="sm" onClick={() => setHistoryPage(historyPageCount)} disabled={effectiveHistoryPage >= historyPageCount} className="h-8 px-2">{t(language, '末页', 'Last')}</Button>
          </div>
        </div>
      ) : null}
    </Card>
  )
}
