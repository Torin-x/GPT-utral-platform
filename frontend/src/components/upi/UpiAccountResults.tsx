/* eslint-disable @typescript-eslint/no-explicit-any */
import { Fragment, useCallback, useEffect, useMemo, useState } from 'react'
import {
  Activity,
  AlertCircle,
  Check,
  CheckCircle2,
  ChevronDown,
  Clock3,
  Copy,
  ExternalLink,
  Link2,
  Loader2,
  FileKey2,
  RefreshCw,
  RotateCcw,
  Search,
  TerminalSquare,
  Users,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Card } from '@/components/ui/card'
import { apiFetch, cn } from '@/lib/utils'

type UpiAccountResultsProps = {
  items: any[]
  loading: boolean
  language: string
  currentRunId?: string
  selectedItemId?: string
  onSelectItem?: (item: any | null) => void
  onHistoryChanged?: () => void | Promise<void>
  onRunCreated?: (response: any) => void
}

type WorkflowStatus =
  | 'not_run'
  | 'queued'
  | 'registering'
  | 'free_preflight'
  | 'extracting_link'
  | 'waiting_payment'
  | 'paying'
  | 'plus_rechecking'
  | 'completed'
  | 'link_expired'
  | 'link_failed'
  | 'payment_failed'
  | 'plus_recheck_failed'
  | 'banned'
  | 'not_eligible'
  | 'uncertain'
  | 'cancelled'

type FilterValue = 'all' | WorkflowStatus
type ViewMode = 'current' | 'history'
type BadgeVariant = 'default' | 'success' | 'warning' | 'danger' | 'secondary'
type StageTone = 'success' | 'active' | 'error' | 'warning' | 'neutral'

type StageDetail = {
  key: 'preflight' | 'link' | 'payment' | 'plus' | 'complete'
  zh: string
  en: string
  value: string
  elapsed: string
  tone: StageTone
}

type AccountMeta = {
  item: any
  id: string
  accountId: string
  email: string
  plan: string
  status: WorkflowStatus
  url: string
  progress: number
  paymentStatus: string
  paymentTaskId: string
  expiryMs: number
  startedAt: unknown
  finishedAt: unknown
  errorMessage: string
  codex: any
}

const DEFAULT_UPI_LINK_WINDOW_MS = 5 * 60_000

const STATUS_LABELS: Record<WorkflowStatus, [string, string]> = {
  not_run: ['未运行', 'Not run'],
  queued: ['排队中', 'Queued'],
  registering: ['注册中', 'Registering'],
  free_preflight: ['Free 预检', 'Free preflight'],
  extracting_link: ['提链中', 'Extracting link'],
  waiting_payment: ['等待支付', 'Waiting payment'],
  paying: ['支付处理中', 'Payment processing'],
  plus_rechecking: ['Plus 复检中', 'Plus recheck'],
  completed: ['已完成', 'Completed'],
  link_expired: ['链接已过期', 'Link expired'],
  link_failed: ['提链失败', 'Link failed'],
  payment_failed: ['支付失败', 'Payment failed'],
  plus_recheck_failed: ['Plus 复检失败', 'Plus recheck failed'],
  banned: ['账号已封禁', 'Banned'],
  not_eligible: ['不符合条件', 'Not eligible'],
  uncertain: ['状态待确认', 'Uncertain'],
  cancelled: ['已取消', 'Cancelled'],
}

const FILTER_GROUPS: Array<{
  zh: string
  en: string
  options: WorkflowStatus[]
}> = [
  {
    zh: '进行中',
    en: 'In progress',
    options: ['queued', 'registering', 'free_preflight', 'extracting_link', 'waiting_payment', 'paying', 'plus_rechecking'],
  },
  {
    zh: '最终状态',
    en: 'Final status',
    options: ['completed', 'link_expired', 'link_failed', 'payment_failed', 'plus_recheck_failed', 'banned', 'not_eligible', 'uncertain', 'cancelled', 'not_run'],
  },
]

const RUNNING_STATUSES = new Set<WorkflowStatus>([
  'queued',
  'registering',
  'free_preflight',
  'extracting_link',
  'waiting_payment',
  'paying',
  'plus_rechecking',
])

const ATTENTION_STATUSES = new Set<WorkflowStatus>([
  'link_expired',
  'link_failed',
  'payment_failed',
  'plus_recheck_failed',
  'banned',
  'not_eligible',
  'uncertain',
  'cancelled',
])

const PROGRESS_BY_STATUS: Record<WorkflowStatus, number> = {
  not_run: 0,
  queued: 5,
  registering: 15,
  free_preflight: 28,
  extracting_link: 45,
  waiting_payment: 60,
  paying: 76,
  plus_rechecking: 90,
  completed: 100,
  link_expired: 60,
  link_failed: 45,
  payment_failed: 76,
  plus_recheck_failed: 90,
  banned: 28,
  not_eligible: 28,
  uncertain: 76,
  cancelled: 0,
}

function t(language: string, zh: string, en: string) {
  return language === 'zh-CN' ? zh : en
}

function resultOf(item: any) {
  if (item?.result && typeof item.result === 'object') return item.result
  if (item?.result_summary_json && typeof item.result_summary_json === 'object') return item.result_summary_json
  return {}
}

function stateOf(item: any) {
  const result = resultOf(item)
  return result.upi_state && typeof result.upi_state === 'object' ? result.upi_state : {}
}

function normalized(value: unknown) {
  return String(value || '').trim().toLowerCase()
}

function parseDateMs(value: unknown) {
  if (!value) return 0
  const numeric = Number(value)
  if (Number.isFinite(numeric) && numeric > 0) return numeric > 10_000_000_000 ? numeric : numeric * 1000
  const raw = String(value).trim()
  const normalizedValue = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(raw)
    ? `${raw.replace(' ', 'T')}Z`
    : raw
  const parsed = new Date(normalizedValue).getTime()
  return Number.isFinite(parsed) ? parsed : 0
}

function safeUrl(value: unknown) {
  const raw = String(value || '').trim()
  if (!raw) return ''
  try {
    const parsed = new URL(raw)
    return ['http:', 'https:'].includes(parsed.protocol) ? parsed.toString() : ''
  } catch {
    return ''
  }
}

function linkUrl(item: any) {
  const result = resultOf(item)
  const state = stateOf(item)
  const extraction = result.extraction && typeof result.extraction === 'object' ? result.extraction : {}
  const fields = extraction.fields && typeof extraction.fields === 'object' ? extraction.fields : {}
  return safeUrl(
    result.url
      || result.link
      || result.long_link
      || state.link_window?.link
      || extraction.upi_url
      || fields.hosted_instructions_url
      || item?.url,
  )
}

function linkExpiryMs(item: any) {
  const result = resultOf(item)
  const state = stateOf(item)
  const linkWindow = state.link_window && typeof state.link_window === 'object' ? state.link_window : {}
  const explicitExpiry = parseDateMs(
    result.link_expires_at
      || state.link_expires_at
      || linkWindow.link_expires_at
      || linkWindow.deadline_at
      || item?.link_expires_at,
  )
  if (explicitExpiry > 0) return explicitExpiry
  if (!linkUrl(item)) return 0

  const history = Array.isArray(state.history) ? state.history : []
  const linkReadyAt = history.find((entry: any) => normalized(entry?.stage) === 'link_ready')?.at
  const extractedAt = parseDateMs(linkWindow.extracted_at || result.extracted_at || linkReadyAt)
  if (!extractedAt) return 0

  const configuredWindowSeconds = Number(linkWindow.max_window_seconds)
  const windowMs = Number.isFinite(configuredWindowSeconds) && configuredWindowSeconds > 0
    ? configuredWindowSeconds * 1000
    : DEFAULT_UPI_LINK_WINDOW_MS
  return extractedAt + windowMs
}

function workflowStatus(item: any, now: number): WorkflowStatus {
  const result = resultOf(item)
  const state = stateOf(item)
  const itemStatus = normalized(item?.status)
  const stage = normalized(state.current_stage || item?.stage)
  const terminal = normalized(state.terminal)
  const errorCode = normalized(item?.error_code || state.error?.code || result.bridge_error?.error_code)
  const errorStage = normalized(state.error?.stage || result.failed_stage)
  const errorMessage = normalized(item?.error_message || state.error?.message || result.bridge_error?.message)
  const remoteStatus = normalized(result.remote_status || state.remote_status || item?.remote_status)
  const postflightPlan = normalized(result.postflight_plan || state.postflight_plan || state.postcheck?.plan)
  const expiryMs = linkExpiryMs(item)
  const url = linkUrl(item)

  if (
    result.account_banned?.banned
    || Number(result.account_banned?.status_code || result.bridge_error?.status_code || 0) === 401
    || ['account_banned_401', 'unauthorized'].includes(errorCode)
    || errorMessage.includes('http 401')
  ) return 'banned'

  if (itemStatus === 'cancelled' || itemStatus === 'interrupted' || terminal === 'cancelled') return 'cancelled'
  if (terminal === 'plus_confirmed' || postflightPlan === 'plus') return 'completed'
  if (expiryMs > 0 && expiryMs <= now && url) return 'link_expired'

  if (errorCode.includes('not_eligible') || errorCode.includes('not_free') || terminal === 'not_eligible') return 'not_eligible'
  if (errorCode.includes('plus_not_confirmed') || errorCode.includes('plus_verification') || errorStage.includes('postcheck')) return 'plus_recheck_failed'
  if (
    errorCode.includes('api_payment')
    || errorCode.includes('api_task')
    || ['failed', 'rejected', 'cancelled', 'canceled'].includes(remoteStatus)
  ) return 'payment_failed'
  if (itemStatus === 'failed' && (url || errorStage.includes('payment'))) return 'payment_failed'
  if (itemStatus === 'failed') return 'link_failed'
  if (terminal === 'uncertain' || errorCode.includes('uncertain')) return 'uncertain'

  if (stage.includes('plus') || stage.includes('postcheck')) return 'plus_rechecking'
  if (stage.includes('payment') || stage.includes('api_task')) return 'paying'
  if (url || terminal === 'link_ready' || stage.includes('waiting_payment') || stage.includes('countdown')) return 'waiting_payment'
  if (stage.includes('extract') || stage.includes('generate') || stage.includes('promotion') || stage.includes('checkout')) return 'extracting_link'
  if (stage.includes('preflight') || stage.includes('free_check')) return 'free_preflight'
  if (stage.includes('register')) return 'registering'
  if (['pending', 'claimed', 'queued'].includes(itemStatus)) return 'queued'
  if (itemStatus === 'running') return 'free_preflight'
  if (itemStatus === 'succeeded') return url ? 'waiting_payment' : 'completed'
  return 'not_run'
}

function planLabel(item: any) {
  const result = resultOf(item)
  const state = stateOf(item)
  const raw = normalized(
    item?.plan_name
      || item?.plan_state
      || result.postflight_plan
      || state.postflight_plan
      || state.postcheck?.plan
      || result.preflight_plan
      || state.preflight_plan,
  )
  if (raw === 'plus') return 'Plus'
  if (raw === 'free') return 'Free'
  if (raw === 'team') return 'Team'
  if (raw === 'trial') return 'Trial'
  return raw ? raw.charAt(0).toUpperCase() + raw.slice(1) : '—'
}

function paymentLabel(meta: Pick<AccountMeta, 'status' | 'paymentStatus' | 'paymentTaskId'>, language: string) {
  const remote = normalized(meta.paymentStatus)
  const remoteLabels: Record<string, [string, string]> = {
    queued: ['排队中', 'Queued'],
    pending: ['等待接单', 'Pending'],
    assigned: ['支付中', 'Assigned'],
    processing: ['支付中', 'Processing'],
    refresh_required: ['需要刷新链接', 'Refresh required'],
    refreshing: ['刷新链接中', 'Refreshing link'],
    completed: ['支付完成', 'Paid'],
    succeeded: ['支付完成', 'Paid'],
    paid: ['支付完成', 'Paid'],
    expired: ['支付链接过期', 'Payment link expired'],
    failed: ['支付失败', 'Payment failed'],
    rejected: ['支付被拒绝', 'Payment rejected'],
    cancelled: ['已取消', 'Cancelled'],
    canceled: ['已取消', 'Cancelled'],
  }
  if (remoteLabels[remote]) return t(language, ...remoteLabels[remote])
  if (meta.status === 'waiting_payment') return t(language, '等待支付', 'Waiting payment')
  if (meta.status === 'paying') return t(language, '支付处理中', 'Payment processing')
  if (meta.status === 'plus_rechecking' || meta.status === 'completed') return t(language, '支付已完成', 'Payment completed')
  if (meta.status === 'payment_failed') return t(language, '支付失败', 'Payment failed')
  if (meta.paymentTaskId) return t(language, '已提交', 'Submitted')
  return t(language, '未提交', 'Not submitted')
}

function statusVariant(status: WorkflowStatus): BadgeVariant {
  if (status === 'completed') return 'success'
  if (RUNNING_STATUSES.has(status)) return status === 'waiting_payment' ? 'warning' : 'default'
  if (ATTENTION_STATUSES.has(status)) return ['uncertain', 'not_eligible', 'cancelled'].includes(status) ? 'warning' : 'danger'
  return 'secondary'
}

function paymentVariant(status: WorkflowStatus, paymentStatus: string): BadgeVariant {
  const remote = normalized(paymentStatus)
  if (['completed', 'succeeded', 'paid'].includes(remote) || ['plus_rechecking', 'completed'].includes(status)) return 'success'
  if (['failed', 'rejected', 'cancelled', 'canceled', 'expired'].includes(remote) || status === 'payment_failed') return 'danger'
  if (remote || ['waiting_payment', 'paying'].includes(status)) return 'warning'
  return 'secondary'
}

function paymentSucceeded(status: WorkflowStatus, paymentStatus: string) {
  const remote = normalized(paymentStatus)
  return ['completed', 'succeeded', 'paid'].includes(remote) || ['plus_rechecking', 'completed'].includes(status)
}

function codexStatus(meta: AccountMeta) {
  const live = normalized(meta.codex?.status)
  if (live) return live
  const followup = resultOf(meta.item).codex_followup
  if (followup?.queued) return 'queued'
  if (followup?.reason === 'source_completed') return 'succeeded'
  return 'not_run'
}

function codexLabel(meta: AccountMeta, language: string) {
  const labels: Record<string, [string, string]> = {
    not_run: ['未补跑', 'Not run'],
    queued: ['等待补跑', 'Queued'],
    running: ['补跑中', 'Running'],
    succeeded: ['补跑成功', 'Succeeded'],
    failed: ['补跑失败', 'Failed'],
    cancelled: ['已取消', 'Cancelled'],
    interrupted: ['已中断', 'Interrupted'],
    skipped: ['已跳过', 'Skipped'],
    deactivated: ['账号已废', 'Deactivated'],
  }
  const status = codexStatus(meta)
  return t(language, ...(labels[status] || [status || '未补跑', status || 'Not run']))
}

function codexVariant(meta: AccountMeta): BadgeVariant {
  const status = codexStatus(meta)
  if (status === 'succeeded') return 'success'
  if (['queued', 'running'].includes(status)) return 'default'
  if (['failed', 'deactivated'].includes(status)) return 'danger'
  if (['cancelled', 'interrupted'].includes(status)) return 'warning'
  return 'secondary'
}

function planVariant(plan: string): BadgeVariant {
  if (plan === 'Plus') return 'success'
  if (plan === 'Free') return 'secondary'
  if (plan === '—') return 'secondary'
  return 'warning'
}

const UPI_STAGE_DEFINITIONS: Array<Pick<StageDetail, 'key' | 'zh' | 'en'>> = [
  { key: 'preflight', zh: 'Free 预检', en: 'Free preflight' },
  { key: 'link', zh: '生成链接', en: 'Generate link' },
  { key: 'payment', zh: 'API 支付', en: 'API payment' },
  { key: 'plus', zh: 'Plus 复检', en: 'Plus recheck' },
  { key: 'complete', zh: '完成', en: 'Complete' },
]

function stageIndexFromRaw(value: unknown) {
  const stage = normalized(value)
  if (!stage) return -1
  if (stage.startsWith('terminal_') || stage === 'completed') return 4
  if (stage.includes('postflight') || stage.includes('postcheck') || stage.includes('plus_')) return 3
  if (stage.includes('payment') || stage === 'paid_remote' || stage.includes('api_task')) return 2
  if (stage.includes('link') || stage.includes('bridge') || stage.includes('extract') || stage.includes('checkout') || stage.includes('promotion')) return 1
  if (stage.includes('preflight') || stage.includes('free_check') || stage.includes('register')) return 0
  return -1
}

function currentStageIndex(meta: AccountMeta) {
  const result = resultOf(meta.item)
  const state = stateOf(meta.item)
  const errorStage = stageIndexFromRaw(state.error?.stage || result.failed_stage)
  if (errorStage >= 0 && ATTENTION_STATUSES.has(meta.status)) return errorStage
  const statusIndexes: Partial<Record<WorkflowStatus, number>> = {
    not_run: 0,
    queued: 0,
    registering: 0,
    free_preflight: 0,
    banned: 0,
    not_eligible: 0,
    extracting_link: 1,
    link_failed: 1,
    waiting_payment: 2,
    paying: 2,
    link_expired: 2,
    payment_failed: 2,
    uncertain: 2,
    plus_rechecking: 3,
    plus_recheck_failed: 3,
    completed: 4,
    cancelled: 4,
  }
  const statusIndex = statusIndexes[meta.status]
  const rawIndex = stageIndexFromRaw(state.current_stage || meta.item?.stage)
  return Math.max(statusIndex ?? 0, rawIndex >= 0 && rawIndex < 4 ? rawIndex : 0)
}

function stageTone(meta: AccountMeta, index: number, currentIndex: number): StageTone {
  if (meta.status === 'completed') return 'success'
  if (index < currentIndex) return 'success'
  if (index > currentIndex) return 'neutral'
  if (meta.status === 'not_eligible' || meta.status === 'uncertain' || meta.status === 'cancelled' || meta.status === 'waiting_payment') return 'warning'
  if (ATTENTION_STATUSES.has(meta.status)) return 'error'
  if (meta.status === 'not_run') return 'neutral'
  return 'active'
}

function formatStageElapsed(milliseconds: number) {
  const seconds = Math.max(0, Math.round(milliseconds / 1000))
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  return `${minutes}m ${rest}s`
}

function stageBoundaries(meta: AccountMeta) {
  const state = stateOf(meta.item)
  const history = Array.isArray(state.history) ? state.history : []
  const entries = history
    .map((entry: any) => ({ stage: normalized(entry?.stage), at: parseDateMs(entry?.at) }))
    .filter((entry: { stage: string; at: number }) => Boolean(entry.stage) && entry.at > 0)
    .sort((left: { at: number }, right: { at: number }) => left.at - right.at)
  const firstMatching = (predicate: (stage: string) => boolean) => entries.find((entry: { stage: string }) => predicate(entry.stage))?.at || 0
  return [
    firstMatching((stage) => stage.includes('preflight')),
    firstMatching((stage) => stage === 'preflight_free') || firstMatching((stage) => stageIndexFromRaw(stage) === 1),
    firstMatching((stage) => stage === 'link_ready') || firstMatching((stage) => stageIndexFromRaw(stage) === 2),
    firstMatching((stage) => ['paid_remote', 'payment_uncertain'].includes(stage) || stage.includes('postflight')) || firstMatching((stage) => stageIndexFromRaw(stage) === 3),
    firstMatching((stage) => stage.startsWith('terminal_')) || (entries.length > 0 && meta.status === 'completed' ? parseDateMs(meta.finishedAt) : 0),
  ]
}

function stageValue(meta: AccountMeta, key: StageDetail['key'], tone: StageTone, language: string) {
  const result = resultOf(meta.item)
  const state = stateOf(meta.item)
  if (tone === 'neutral') return t(language, '未开始', 'Not started')
  if (tone === 'error' || tone === 'warning') {
    if (key === 'payment' && meta.status === 'waiting_payment') return t(language, '等待支付', 'Waiting payment')
    if (key === 'payment') return paymentLabel(meta, language)
    return meta.errorMessage || t(language, ...STATUS_LABELS[meta.status])
  }
  if (key === 'preflight') {
    if (tone === 'active') return t(language, '正在检查套餐', 'Checking plan')
    const preflightPlan = normalized(result.preflight_plan || state.preflight_plan || state.precheck?.plan)
    if (preflightPlan === 'free') return t(language, 'Free · 已通过', 'Free · passed')
    if (preflightPlan === 'plus') return t(language, 'Plus · 不符合条件', 'Plus · not eligible')
    return meta.plan
  }
  if (key === 'link') {
    if (tone === 'active') return t(language, '正在生成链接', 'Generating link')
    return meta.url ? t(language, '链接已生成', 'Link generated') : t(language, '已完成', 'Completed')
  }
  if (key === 'payment') return paymentLabel(meta, language)
  if (key === 'plus') {
    if (tone === 'active') return t(language, '正在确认 Plus', 'Verifying Plus')
    return meta.plan === 'Plus' || meta.status === 'completed' ? t(language, 'Plus 已确认', 'Plus confirmed') : t(language, '复检完成', 'Recheck completed')
  }
  return meta.status === 'completed' ? t(language, '全流程完成', 'Workflow complete') : t(language, '正在收尾', 'Finalizing')
}

function buildStageDetails(meta: AccountMeta, now: number, language: string): StageDetail[] {
  const currentIndex = currentStageIndex(meta)
  const boundaries = stageBoundaries(meta)
  return UPI_STAGE_DEFINITIONS.map((definition, index) => {
    const tone = stageTone(meta, index, currentIndex)
    const start = boundaries[index]
    const nextBoundary = boundaries.slice(index + 1).find((value) => value > 0) || 0
    const terminalEnd = parseDateMs(meta.finishedAt)
    const end = nextBoundary || (tone === 'active' || tone === 'warning' ? now : terminalEnd)
    return {
      ...definition,
      tone,
      value: stageValue(meta, definition.key, tone, language),
      elapsed: start > 0 && end >= start ? formatStageElapsed(end - start) : '—',
    }
  })
}

function formatDuration(startValue: unknown, finishValue: unknown, now: number) {
  const start = parseDateMs(startValue)
  if (!start) return '—'
  const finish = parseDateMs(finishValue) || now
  const seconds = Math.max(0, Math.floor((finish - start) / 1000))
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const rest = seconds % 60
  if (hours > 0) return `${hours}h ${minutes}m ${rest}s`
  if (minutes > 0) return `${minutes}m ${rest}s`
  return `${rest}s`
}

function formatRemaining(expiryMs: number, now: number, language: string) {
  if (!expiryMs) return t(language, '未提供有效期', 'No expiry provided')
  const seconds = Math.max(0, Math.floor((expiryMs - now) / 1000))
  if (seconds <= 0) return t(language, '已过期', 'Expired')
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const rest = seconds % 60
  return hours > 0
    ? t(language, `剩余 ${hours}时 ${minutes}分`, `${hours}h ${minutes}m left`)
    : t(language, `剩余 ${String(minutes).padStart(2, '0')}:${String(rest).padStart(2, '0')}`, `${String(minutes).padStart(2, '0')}:${String(rest).padStart(2, '0')} left`)
}

function shortId(value: string) {
  if (!value) return ''
  return value.length > 16 ? `${value.slice(0, 6)}…${value.slice(-6)}` : value
}

async function copyText(value: string) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(value)
    return
  }
  const textarea = document.createElement('textarea')
  textarea.value = value
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  document.body.appendChild(textarea)
  textarea.select()
  document.execCommand('copy')
  document.body.removeChild(textarea)
}

const DEMO_BASE_TIME = Date.now()

function buildDemoItems(runId: string) {
  const timestamp = (offsetMs: number) => new Date(DEMO_BASE_TIME + offsetMs).toISOString()
  const paymentLink = (key: string) => `https://pay.example.com/upi/${key}`
  const history = (...entries: Array<[string, number, string]>) => entries.map(([stage, offsetMs, message]) => ({ stage, at: timestamp(offsetMs), message }))
  return [
    {
      id: 'demo-extracting',
      run_id: runId,
      account_id: '10241',
      email: 'extracting.demo@example.com',
      status: 'running',
      stage: 'extracting_link',
      started_at: timestamp(-49_000),
      result: {
        preflight_plan: 'free',
        upi_state: {
          current_stage: 'generate_link',
          preflight_plan: 'free',
          history: history(
            ['preflight_checking', -49_000, '正在检查套餐'],
            ['preflight_free', -42_000, 'Free 预检通过'],
          ),
        },
      },
    },
    {
      id: 'demo-waiting-payment',
      run_id: runId,
      account_id: '10242',
      email: 'waiting.payment@example.com',
      status: 'running',
      stage: 'waiting_payment',
      started_at: timestamp(-132_000),
      result: {
        preflight_plan: 'free',
        url: paymentLink('waiting-payment'),
        link_expires_at: timestamp(5 * 60_000),
        upi_state: {
          current_stage: 'countdown',
          terminal: 'link_ready',
          history: history(
            ['preflight_checking', -132_000, '正在检查套餐'],
            ['preflight_free', -124_000, 'Free 预检通过'],
            ['link_ready', -95_000, 'UPI 链接已生成'],
          ),
        },
      },
    },
    {
      id: 'demo-paying',
      run_id: runId,
      account_id: '10243',
      email: 'payment.processing@example.com',
      status: 'running',
      stage: 'api_payment',
      started_at: timestamp(-205_000),
      result: {
        preflight_plan: 'free',
        url: paymentLink('processing'),
        link_expires_at: timestamp(4 * 60_000),
        payment_task_id: 'upi-pay-demo-883104',
        remote_status: 'processing',
        upi_state: {
          current_stage: 'api_payment',
          history: history(
            ['preflight_checking', -205_000, '正在检查套餐'],
            ['preflight_free', -195_000, 'Free 预检通过'],
            ['link_ready', -158_000, 'UPI 链接已生成'],
            ['api_payment', -151_000, 'Foarge 支付处理中'],
          ),
        },
      },
    },
    {
      id: 'demo-plus-recheck',
      run_id: runId,
      account_id: '10244',
      email: 'plus.rechecking@example.com',
      status: 'running',
      stage: 'plus_rechecking',
      started_at: timestamp(-281_000),
      result: {
        preflight_plan: 'free',
        url: paymentLink('plus-recheck'),
        link_expires_at: timestamp(3 * 60_000),
        payment_task_id: 'upi-pay-demo-883105',
        remote_status: 'completed',
        upi_state: {
          current_stage: 'postcheck_plus',
          history: history(
            ['preflight_checking', -281_000, '正在检查套餐'],
            ['preflight_free', -270_000, 'Free 预检通过'],
            ['link_ready', -226_000, 'UPI 链接已生成'],
            ['paid_remote', -104_000, '远端支付已完成'],
            ['postflight_checking', -96_000, '正在复检 Plus'],
          ),
        },
      },
    },
    {
      id: 'demo-completed',
      run_id: runId,
      account_id: '10245',
      email: 'completed.plus@example.com',
      plan_name: 'Plus',
      status: 'succeeded',
      stage: 'completed',
      started_at: timestamp(-418_000),
      finished_at: timestamp(-72_000),
      result: {
        preflight_plan: 'free',
        postflight_plan: 'plus',
        url: paymentLink('completed'),
        link_expires_at: timestamp(2 * 60_000),
        payment_task_id: 'upi-pay-demo-883106',
        remote_status: 'completed',
        upi_state: {
          current_stage: 'completed',
          terminal: 'plus_confirmed',
          history: history(
            ['preflight_checking', -418_000, '正在检查套餐'],
            ['preflight_free', -406_000, 'Free 预检通过'],
            ['link_ready', -354_000, 'UPI 链接已生成'],
            ['paid_remote', -172_000, '远端支付已完成'],
            ['postflight_checking', -162_000, '正在复检 Plus'],
            ['plus_confirmed', -78_000, 'Plus 已确认'],
            ['terminal_plus_confirmed', -72_000, '全流程完成'],
          ),
        },
      },
    },
    {
      id: 'demo-expired',
      run_id: runId,
      account_id: '10246',
      email: 'expired.link@example.com',
      status: 'failed',
      stage: 'api_payment',
      error_code: 'link_expired',
      error_message: '支付链接在接单前已过期',
      started_at: timestamp(-611_000),
      finished_at: timestamp(-121_000),
      result: {
        preflight_plan: 'free',
        url: paymentLink('expired'),
        link_expires_at: timestamp(-121_000),
        payment_task_id: 'upi-pay-demo-883107',
        remote_status: 'expired',
        upi_state: {
          current_stage: 'api_payment',
          history: history(
            ['preflight_checking', -611_000, '正在检查套餐'],
            ['preflight_free', -598_000, 'Free 预检通过'],
            ['link_ready', -540_000, 'UPI 链接已生成'],
            ['api_payment', -522_000, '等待支付'],
            ['terminal_failed', -121_000, '支付链接已过期'],
          ),
        },
      },
    },
    {
      id: 'demo-plus-failed',
      run_id: runId,
      account_id: '10247',
      email: 'plus.check.failed@example.com',
      status: 'failed',
      stage: 'plus_rechecking',
      error_code: 'plus_not_confirmed',
      error_message: '支付完成，但复检仍未确认 Plus',
      started_at: timestamp(-512_000),
      finished_at: timestamp(-66_000),
      result: {
        preflight_plan: 'free',
        url: paymentLink('plus-failed'),
        link_expires_at: timestamp(60_000),
        payment_task_id: 'upi-pay-demo-883108',
        remote_status: 'completed',
        upi_state: {
          current_stage: 'postcheck_plus',
          error: { stage: 'postcheck_plus', code: 'plus_not_confirmed' },
          history: history(
            ['preflight_checking', -512_000, '正在检查套餐'],
            ['preflight_free', -500_000, 'Free 预检通过'],
            ['link_ready', -452_000, 'UPI 链接已生成'],
            ['paid_remote', -188_000, '远端支付已完成'],
            ['postflight_checking', -176_000, '正在复检 Plus'],
            ['plus_not_confirmed', -66_000, '未确认 Plus'],
          ),
        },
      },
    },
    {
      id: 'demo-not-eligible',
      run_id: runId,
      account_id: '10248',
      email: 'existing.plus@example.com',
      plan_name: 'Plus',
      status: 'failed',
      stage: 'free_preflight',
      error_code: 'account_not_eligible',
      error_message: '账号当前套餐不是 Free，已跳过提链',
      started_at: timestamp(-42_000),
      finished_at: timestamp(-31_000),
      result: {
        preflight_plan: 'plus',
        upi_state: {
          current_stage: 'free_preflight',
          terminal: 'not_eligible',
          history: history(
            ['preflight_checking', -42_000, '正在检查套餐'],
            ['preflight_free', -31_000, '当前套餐为 Plus'],
          ),
        },
      },
    },
    {
      id: 'demo-banned',
      run_id: runId,
      account_id: '10249',
      email: 'banned.account@example.com',
      status: 'failed',
      stage: 'free_preflight',
      error_code: 'account_banned_401',
      error_message: 'ChatGPT 返回 HTTP 401，账号已标记封禁',
      started_at: timestamp(-36_000),
      finished_at: timestamp(-24_000),
      result: {
        account_banned: { banned: true, status_code: 401 },
        upi_state: {
          current_stage: 'free_preflight',
          history: history(
            ['preflight_checking', -36_000, '正在检查套餐'],
            ['terminal_failed', -24_000, '账号返回 HTTP 401'],
          ),
        },
      },
    },
  ]
}

function buildDemoHistoryItems(currentRunId: string) {
  const currentItems = buildDemoItems(currentRunId)
  return [
    ...currentItems,
    {
      ...currentItems[4],
      id: 'demo-history-completed',
      run_id: 'demo-upi-history-1',
      account_id: '10187',
      email: 'history.completed@example.com',
    },
    {
      ...currentItems[5],
      id: 'demo-history-expired',
      run_id: 'demo-upi-history-2',
      account_id: '10152',
      email: 'history.expired@example.com',
    },
    {
      ...currentItems[8],
      id: 'demo-history-banned',
      run_id: 'demo-upi-history-3',
      account_id: '10121',
      email: 'history.banned@example.com',
    },
  ]
}

export function UpiAccountResults({
  items,
  loading,
  language,
  currentRunId = '',
  selectedItemId = '',
  onSelectItem,
  onHistoryChanged,
  onRunCreated,
}: UpiAccountResultsProps) {
  const demoEnabled = import.meta.env.DEV && new URLSearchParams(window.location.search).get('demo') === '1'
  const [view, setView] = useState<ViewMode>('current')
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<FilterValue>('all')
  const [copiedId, setCopiedId] = useState('')
  const [expandedId, setExpandedId] = useState('')
  const [now, setNow] = useState(() => Date.now())
  const [historyItems, setHistoryItems] = useState<any[]>([])
  const [historyLoading, setHistoryLoading] = useState(!demoEnabled)
  const [historyError, setHistoryError] = useState('')
  const [codexByAccount, setCodexByAccount] = useState<Record<string, any>>({})
  const [actionId, setActionId] = useState('')
  const [actionMessage, setActionMessage] = useState('')
  const [codexLogTaskId, setCodexLogTaskId] = useState('')
  const [codexLogs, setCodexLogs] = useState<any[]>([])
  const [codexLogsLoading, setCodexLogsLoading] = useState(false)

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])

  const loadHistory = useCallback(async () => {
    if (demoEnabled) return
    setHistoryLoading(true)
    setHistoryError('')
    try {
      const response = await apiFetch('/workbenches/upi/results?page=1&page_size=1000')
      setHistoryItems(Array.isArray(response?.items) ? response.items : Array.isArray(response) ? response : [])
    } catch (caught) {
      setHistoryError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setHistoryLoading(false)
    }
  }, [demoEnabled])

  useEffect(() => { void loadHistory() }, [loadHistory])

  const currentSourceItems = useMemo(() => {
    if (demoEnabled) return buildDemoItems(currentRunId || 'demo-upi-run')
    return currentRunId
      ? items.filter((item) => String(item?.run_id || '') === currentRunId)
      : items
  }, [currentRunId, demoEnabled, items])

  const historySourceItems = useMemo(() => {
    if (demoEnabled) return buildDemoHistoryItems(currentRunId || 'demo-upi-run')
    const merged = new Map<string, any>()
    historyItems.forEach((item) => merged.set(String(item?.id || item?.run_item_id || `${item?.run_id || ''}-${item?.sequence || ''}-${item?.email || ''}`), item))
    currentSourceItems.forEach((item) => merged.set(String(item?.id || item?.run_item_id || `${item?.run_id || ''}-${item?.sequence || ''}-${item?.email || ''}`), item))
    return Array.from(merged.values())
  }, [currentRunId, currentSourceItems, demoEnabled, historyItems])

  const metas = useMemo<AccountMeta[]>(() => {
    const sourceItems = view === 'current' ? currentSourceItems : historySourceItems
    return sourceItems.map((item) => {
      const result = resultOf(item)
      const state = stateOf(item)
      const status = workflowStatus(item, now)
      return {
        item,
        id: String(item?.id || item?.run_item_id || `${item?.email || 'account'}-${item?.sequence || 0}`),
        accountId: String(item?.account_id || result.account_id || ''),
        email: String(item?.email || item?.credential?.email || result.email || '—'),
        plan: planLabel(item),
        status,
        url: linkUrl(item),
        progress: PROGRESS_BY_STATUS[status],
        paymentStatus: String(result.remote_status || state.remote_status || item?.remote_status || ''),
        paymentTaskId: String(result.payment_task_id || state.payment_task_id || item?.payment_task_id || ''),
        expiryMs: linkExpiryMs(item),
        startedAt: item?.started_at,
        finishedAt: item?.finished_at || (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(normalized(item?.status)) ? item?.updated_at : ''),
        errorMessage: String(item?.error_message || state.error?.message || result.bridge_error?.message || ''),
        codex: codexByAccount[String(item?.account_id || result.account_id || '')] || result.codex_followup || {},
      }
    })
  }, [codexByAccount, currentSourceItems, historySourceItems, now, view])

  const codexAccountKey = useMemo(() => Array.from(new Set(metas.map((meta) => Number(meta.accountId || 0)).filter((id) => id > 0))).join(','), [metas])

  useEffect(() => {
    const ids = codexAccountKey.split(',').map(Number).filter((id) => id > 0)
    if (ids.length === 0 || demoEnabled) return undefined
    let closed = false
    const load = async () => {
      try {
        const response = await apiFetch('/workbenches/accounts/codex-status', {
          method: 'POST',
          body: JSON.stringify({ ids }),
        })
        if (closed) return
        const next: Record<string, any> = {}
        for (const entry of response?.items || []) next[String(entry?.account_id || '')] = entry?.latest_codex || {}
        setCodexByAccount(next)
      } catch {
        // The persisted run result remains available when live Codex status cannot be loaded.
      }
    }
    void load()
    const timer = window.setInterval(load, 2500)
    return () => {
      closed = true
      window.clearInterval(timer)
    }
  }, [codexAccountKey, demoEnabled])

  const visibleMetas = useMemo(() => {
    const needle = search.trim().toLowerCase()
    return metas.filter((meta) => {
      if (filter !== 'all' && meta.status !== filter) return false
      if (!needle) return true
      return meta.email.toLowerCase().includes(needle) || meta.accountId.toLowerCase().includes(needle)
    })
  }, [filter, metas, search])

  const runningCount = metas.filter((meta) => RUNNING_STATUSES.has(meta.status)).length
  const linkedCount = metas.filter((meta) => Boolean(meta.url)).length
  const attentionCount = metas.filter((meta) => ATTENTION_STATUSES.has(meta.status)).length
  const loadingForView = view === 'current' ? loading : historyLoading

  const switchView = (nextView: ViewMode) => {
    setView(nextView)
    setFilter('all')
    setSearch('')
    setExpandedId('')
  }

  const handleCopy = async (meta: AccountMeta) => {
    if (!meta.url) return
    await copyText(meta.url)
    setCopiedId(meta.id)
    window.setTimeout(() => setCopiedId((current) => current === meta.id ? '' : current), 1600)
  }

  const refreshAfterAction = async () => {
    await Promise.all([loadHistory(), onHistoryChanged?.()])
  }

  const reconcilePayment = async (meta: AccountMeta) => {
    setActionId(`reconcile:${meta.id}`)
    setActionMessage('')
    try {
      const response = await apiFetch(`/workbenches/upi/items/${encodeURIComponent(meta.id)}/reconcile`, { method: 'POST' })
      const plan = String(response?.subscription?.plan || 'unknown')
      setActionMessage(t(language, `支付与套餐状态已刷新：${plan}`, `Payment and subscription refreshed: ${plan}`))
      await refreshAfterAction()
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setActionId('')
    }
  }

  const retryAccount = async (meta: AccountMeta) => {
    setActionId(`retry:${meta.id}`)
    setActionMessage('')
    try {
      const response = await apiFetch(`/workbenches/upi/items/${encodeURIComponent(meta.id)}/retry`, { method: 'POST' })
      setActionMessage(t(language, '已为该账号创建新的补跑任务', 'A new retry run was created for this account'))
      onRunCreated?.(response)
      await refreshAfterAction()
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setActionId('')
    }
  }

  const runCodex = async (meta: AccountMeta) => {
    const accountId = Number(meta.accountId || 0)
    if (!accountId) return
    setActionId(`codex:${meta.id}`)
    setActionMessage('')
    try {
      await apiFetch('/tasks/codex-oauth', {
        method: 'POST',
        body: JSON.stringify({ platform: 'chatgpt', ids: [accountId], concurrency: 1 }),
      })
      setActionMessage(t(language, 'Codex 补跑已提交', 'Codex follow-up submitted'))
      await refreshAfterAction()
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setActionId('')
    }
  }

  const loadCodexLogs = async (meta: AccountMeta) => {
    const taskId = String(meta.codex?.task_id || resultOf(meta.item).codex_followup?.task_id || '')
    if (!taskId) return
    if (codexLogTaskId === taskId) {
      setCodexLogTaskId('')
      setCodexLogs([])
      return
    }
    setCodexLogTaskId(taskId)
    setCodexLogsLoading(true)
    try {
      const response = await apiFetch(`/tasks/${encodeURIComponent(taskId)}/events?since=0`)
      setCodexLogs(Array.isArray(response?.items) ? response.items : Array.isArray(response) ? response : [])
    } catch (caught) {
      setCodexLogs([{ id: 'error', level: 'error', message: caught instanceof Error ? caught.message : String(caught) }])
    } finally {
      setCodexLogsLoading(false)
    }
  }

  const toggleExpanded = (meta: AccountMeta) => {
    const nextExpanded = expandedId !== meta.id
    setExpandedId(nextExpanded ? meta.id : '')
    onSelectItem?.(nextExpanded ? meta.item : null)
    if (!nextExpanded) {
      setCodexLogTaskId('')
      setCodexLogs([])
    }
  }

  return (
    <Card className="overflow-hidden p-0">
      <div className="flex items-center gap-2 border-b border-[var(--border)] px-4 py-3">
        <div className="flex gap-1 rounded-lg bg-[var(--bg-input)] p-1" role="tablist" aria-label={t(language, '账号视图', 'Account view')}>
          {([
            ['current', t(language, '当前任务', 'Current run'), currentSourceItems.length],
            ['history', t(language, '账号历史', 'Account history'), historySourceItems.length],
          ] as Array<[ViewMode, string, number]>).map(([key, label, count]) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={view === key}
              onClick={() => switchView(key)}
              className={cn(
                'inline-flex items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs font-medium transition-colors',
                view === key
                  ? 'bg-[var(--accent)] text-white'
                  : 'text-[var(--text-muted)] hover:text-[var(--text-primary)]',
              )}
            >
              {key === 'current' ? <Activity className="h-3.5 w-3.5" /> : <CheckCircle2 className="h-3.5 w-3.5" />}
              {label}
              <span className={cn('rounded px-1.5 py-0.5 font-mono text-[10px]', view === key ? 'bg-white/15' : 'bg-[var(--bg-card)]')}>{count}</span>
            </button>
          ))}
        </div>
        <div className="ml-auto flex items-center gap-2">
          <button type="button" onClick={() => { void loadHistory(); void onHistoryChanged?.() }} disabled={historyLoading} className="table-action-btn h-8 px-2.5">
            <RefreshCw className={cn('mr-1.5 h-3.5 w-3.5', historyLoading && 'animate-spin')} />
            {t(language, '刷新', 'Refresh')}
          </button>
          {demoEnabled ? <Badge variant="warning">{t(language, '示例数据', 'Demo data')}</Badge> : null}
          <Badge variant="secondary">{t(language, `${metas.length} 个账号`, `${metas.length} accounts`)}</Badge>
        </div>
      </div>

      {actionMessage ? <div className="border-b border-[var(--border)] bg-[var(--accent-soft)] px-4 py-2 text-xs text-[var(--accent)]">{actionMessage}</div> : null}

      <div className="grid grid-cols-4 gap-2 border-b border-[var(--border)] bg-[var(--bg-pane)]/35 p-3">
        {[
          [view === 'current' ? t(language, '当前账号', 'Current accounts') : t(language, '历史记录', 'History records'), metas.length, Users, 'text-[var(--accent)]'],
          [t(language, '运行中', 'Running'), runningCount, Loader2, 'text-sky-500'],
          [t(language, '链接已生成', 'Links generated'), linkedCount, Link2, 'text-emerald-500'],
          [t(language, '需要处理', 'Needs attention'), attentionCount, AlertCircle, attentionCount ? 'text-amber-500' : 'text-[var(--text-muted)]'],
        ].map(([label, value, Icon, tone]) => {
          const SummaryIcon = Icon as typeof Users
          return (
            <div key={String(label)} className="rounded-lg border border-[var(--border)] bg-[var(--bg-card)] px-3 py-2.5">
              <div className="flex items-center justify-between gap-3">
                <span className="text-[11px] text-[var(--text-muted)]">{label as string}</span>
                <SummaryIcon className={cn('h-3.5 w-3.5', tone as string, label === t(language, '运行中', 'Running') && runningCount > 0 && 'animate-spin')} />
              </div>
              <div className="mt-1 text-xl font-semibold text-[var(--text-primary)]">{value as number}</div>
            </div>
          )
        })}
      </div>

      <div className="flex items-end gap-3 border-b border-[var(--border)] px-4 py-3">
        <label className="min-w-0 flex-1 text-[11px] font-medium text-[var(--text-secondary)]">
          {t(language, '搜索账号', 'Search account')}
          <span className="relative mt-1 block">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-muted)]" />
            <input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              type="search"
              placeholder={t(language, '邮箱或账号 ID', 'Email or account ID')}
              className="control-surface control-surface-compact w-full !pl-9"
            />
          </span>
        </label>
        <label className="w-64 text-[11px] font-medium text-[var(--text-secondary)]">
          {t(language, '状态筛选', 'Status filter')}
          <select
            value={filter}
            onChange={(event) => setFilter(event.target.value as FilterValue)}
            className="control-surface control-surface-compact mt-1 w-full"
          >
            <option value="all">{t(language, '全部状态', 'All statuses')}</option>
            {FILTER_GROUPS.map((group) => (
              <optgroup key={group.en} label={t(language, group.zh, group.en)}>
                {group.options.map((status) => (
                  <option key={status} value={status}>{t(language, ...STATUS_LABELS[status])}</option>
                ))}
              </optgroup>
            ))}
          </select>
        </label>
        <div className="w-28 pb-2 text-right text-[11px] text-[var(--text-muted)]">
          {t(language, `${visibleMetas.length} / ${metas.length} 条`, `${visibleMetas.length} / ${metas.length}`)}
        </div>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full min-w-[1180px] text-xs">
          <thead>
            <tr className="border-b border-[var(--border)] bg-[var(--bg-pane)] text-left">
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '账号', 'Account')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '套餐', 'Plan')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, 'UPI 进度', 'UPI progress')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '支付', 'Payment')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '链接有效期', 'Link validity')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '耗时', 'Elapsed')}</th>
              <th className="px-4 py-2.5 text-right font-medium text-[var(--text-muted)]">{t(language, '操作', 'Actions')}</th>
            </tr>
          </thead>
          <tbody>
            {visibleMetas.length === 0 ? (
              <tr>
                <td colSpan={7} className="px-4 py-14 text-center text-sm text-[var(--text-muted)]">
                  {loadingForView
                    ? view === 'current'
                      ? t(language, '正在加载当前任务账号…', 'Loading current task accounts…')
                      : t(language, '正在加载账号历史…', 'Loading account history…')
                    : view === 'history' && historyError
                      ? t(language, `账号历史加载失败：${historyError}`, `Failed to load account history: ${historyError}`)
                      : t(language, '当前筛选条件下没有账号', 'No accounts match the current filters')}
                </td>
              </tr>
            ) : visibleMetas.map((meta) => {
              const statusLabel = t(language, ...STATUS_LABELS[meta.status])
              const linkExpired = Boolean(meta.expiryMs && meta.expiryMs <= now)
              const hideLinkValidity = paymentSucceeded(meta.status, meta.paymentStatus)
              const expanded = expandedId === meta.id
              const stages = buildStageDetails(meta, now, language)
              const rawItemStatus = normalized(meta.item?.status)
              const canReconcile = Boolean(meta.accountId) && ['waiting_payment', 'paying', 'payment_failed', 'plus_recheck_failed', 'uncertain', 'cancelled'].includes(meta.status)
              const canRetry = ['failed', 'interrupted', 'cancelled'].includes(rawItemStatus)
              const currentCodexStatus = codexStatus(meta)
              const canRunCodex = Boolean(meta.accountId) && (meta.plan === 'Plus' || meta.status === 'completed') && !['queued', 'running', 'succeeded'].includes(currentCodexStatus)
              const codexTaskId = String(meta.codex?.task_id || resultOf(meta.item).codex_followup?.task_id || '')
              return (
                <Fragment key={meta.id}>
                <tr
                  onClick={() => toggleExpanded(meta)}
                  aria-expanded={expanded}
                  className={cn('cursor-pointer border-b border-[var(--border)]/60 hover:bg-[var(--bg-hover)]', (expanded || selectedItemId === meta.id) && 'bg-[var(--accent-soft)]')}
                >
                  <td className="px-4 py-3">
                    <div className="max-w-64 truncate font-medium text-[var(--text-primary)]" title={meta.email}>{meta.email}</div>
                    <div className="mt-0.5 font-mono text-[10px] text-[var(--text-muted)]">#{meta.accountId || meta.id}</div>
                  </td>
                  <td className="px-4 py-3"><Badge variant={planVariant(meta.plan)}>{meta.plan}</Badge></td>
                  <td className="px-4 py-3">
                    <div className="flex items-center gap-2">
                      <Badge variant={statusVariant(meta.status)}>{RUNNING_STATUSES.has(meta.status) ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}{statusLabel}</Badge>
                      <span className="font-mono text-[10px] text-[var(--text-muted)]">{meta.progress}%</span>
                    </div>
                    <div className="mt-1.5 h-1 w-44 overflow-hidden rounded-full bg-[var(--bg-input)]">
                      <div
                        className={cn(
                          'h-full rounded-full transition-all',
                          ATTENTION_STATUSES.has(meta.status) ? 'bg-red-500' : meta.status === 'completed' ? 'bg-emerald-500' : 'bg-[var(--accent)]',
                        )}
                        style={{ width: `${meta.progress}%` }}
                      />
                    </div>
                    {meta.errorMessage ? <div className="mt-1 max-w-56 truncate text-[10px] text-red-400" title={meta.errorMessage}>{meta.errorMessage}</div> : null}
                  </td>
                  <td className="px-4 py-3">
                    <Badge variant={paymentVariant(meta.status, meta.paymentStatus)}>{paymentLabel(meta, language)}</Badge>
                    {meta.paymentTaskId ? <div className="mt-1 font-mono text-[10px] text-[var(--text-muted)]" title={meta.paymentTaskId}>#{shortId(meta.paymentTaskId)}</div> : null}
                  </td>
                  <td className="px-4 py-3">
                    {meta.expiryMs > 0 && !hideLinkValidity ? (
                      <div className={cn('flex items-center gap-1.5', linkExpired ? 'text-red-500' : 'text-[var(--text-secondary)]')}>
                        <Clock3 className="h-3.5 w-3.5" />
                        <span>{formatRemaining(meta.expiryMs, now, language)}</span>
                      </div>
                    ) : <span className="text-[var(--text-muted)]">—</span>}
                  </td>
                  <td className="whitespace-nowrap px-4 py-3 font-mono text-[11px] text-[var(--text-secondary)]">
                    {formatDuration(meta.startedAt, meta.finishedAt, now)}
                  </td>
                  <td onClick={(event) => event.stopPropagation()} className="px-4 py-3">
                    <div className="flex justify-end gap-1.5">
                      {canReconcile ? <button
                        type="button"
                        className="table-action-btn h-8 w-8"
                        disabled={Boolean(actionId)}
                        onClick={() => { void reconcilePayment(meta) }}
                        title={t(language, '刷新支付与套餐状态', 'Refresh payment and subscription')}
                      >
                        {actionId === `reconcile:${meta.id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
                      </button> : null}
                      {canRetry ? <button
                        type="button"
                        className="table-action-btn h-8 w-8"
                        disabled={Boolean(actionId)}
                        onClick={() => { void retryAccount(meta) }}
                        title={t(language, '为该账号创建补跑任务', 'Create a retry run for this account')}
                      >
                        {actionId === `retry:${meta.id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : <RotateCcw className="h-4 w-4" />}
                      </button> : null}
                      <button
                        type="button"
                        className="table-action-btn h-8 w-8"
                        disabled={!meta.url}
                        onClick={() => { void handleCopy(meta) }}
                        title={t(language, '复制支付链接', 'Copy payment link')}
                      >
                        {copiedId === meta.id ? <Check className="h-4 w-4 text-emerald-500" /> : <Copy className="h-4 w-4" />}
                      </button>
                      <button
                        type="button"
                        className="table-action-btn h-8 w-8"
                        disabled={!meta.url}
                        onClick={() => { if (meta.url) window.open(meta.url, '_blank', 'noopener,noreferrer') }}
                        title={t(language, '打开支付链接', 'Open payment link')}
                      >
                        <ExternalLink className="h-4 w-4" />
                      </button>
                      <button
                        type="button"
                        className="table-action-btn h-8 px-2"
                        onClick={() => toggleExpanded(meta)}
                      >
                        {expanded ? t(language, '收起', 'Collapse') : t(language, '详情', 'Details')}
                        <ChevronDown className={cn('ml-1 h-3.5 w-3.5 transition-transform', expanded && 'rotate-180')} />
                      </button>
                    </div>
                  </td>
                </tr>
                {expanded ? (
                  <tr className="border-b border-[var(--border)] bg-[var(--bg-pane)]/35">
                    <td colSpan={7} className="px-4 py-3">
                      <div className="rounded-xl border border-[var(--border)] bg-[var(--bg-card)] p-3">
                        <div className="flex items-start justify-between gap-3">
                          <div className="min-w-0">
                            <div className="truncate text-sm font-semibold text-[var(--text-primary)]">{meta.email}</div>
                            <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                              {t(language, '每个并发账号独立记录阶段；缺少旧记录时间时显示“—”。', 'Each concurrent account keeps an independent timeline; unavailable legacy timings show “—”.')}
                            </div>
                          </div>
                          <Badge variant={statusVariant(meta.status)}>{statusLabel}</Badge>
                        </div>
                        <div className="mt-3 grid grid-cols-5 gap-2" aria-label={t(language, 'UPI 处理阶段', 'UPI processing stages')}>
                          {stages.map((stage) => {
                            const StageIcon = stage.tone === 'success'
                              ? CheckCircle2
                              : stage.tone === 'active'
                                ? Loader2
                                : stage.tone === 'error' || stage.tone === 'warning'
                                  ? AlertCircle
                                  : Clock3
                            return (
                              <div
                                key={stage.key}
                                className={cn(
                                  'rounded-lg border px-3 py-2.5',
                                  stage.tone === 'error' && 'border-red-500/25 bg-red-500/5',
                                  stage.tone === 'warning' && 'border-amber-500/25 bg-amber-500/5',
                                  stage.tone === 'success' && 'border-emerald-500/20 bg-emerald-500/5',
                                  stage.tone === 'active' && 'border-[var(--accent)]/35 bg-[var(--accent-soft)]',
                                  stage.tone === 'neutral' && 'border-[var(--border)] bg-[var(--bg-input)]/45',
                                )}
                              >
                                <div className="flex items-center gap-1.5 text-[11px] font-semibold text-[var(--text-primary)]">
                                  <StageIcon className={cn(
                                    'h-3.5 w-3.5 shrink-0',
                                    stage.tone === 'active' && 'animate-spin text-[var(--accent)]',
                                    stage.tone === 'success' && 'text-emerald-500',
                                    stage.tone === 'error' && 'text-red-500',
                                    stage.tone === 'warning' && 'text-amber-500',
                                    stage.tone === 'neutral' && 'text-[var(--text-muted)]',
                                  )} />
                                  {t(language, stage.zh, stage.en)}
                                </div>
                                <div className="mt-1 truncate text-[10px] text-[var(--text-muted)]" title={stage.value}>{stage.value}</div>
                                <div className="mt-1 font-mono text-[10px] text-[var(--text-secondary)]">{t(language, '耗时', 'Elapsed')} {stage.elapsed}</div>
                              </div>
                            )
                          })}
                        </div>
                        <div className="mt-3 rounded-lg border border-[var(--border)] bg-[var(--bg-input)]/45 px-3 py-2.5">
                          <div className="flex flex-wrap items-center gap-2">
                            <FileKey2 className="h-4 w-4 text-violet-500" />
                            <span className="text-xs font-semibold text-[var(--text-primary)]">{t(language, 'Codex 补跑', 'Codex follow-up')}</span>
                            <Badge variant={codexVariant(meta)}>{codexLabel(meta, language)}</Badge>
                            {codexTaskId ? <span className="font-mono text-[10px] text-[var(--text-muted)]">Task #{shortId(codexTaskId)}</span> : null}
                            <div className="ml-auto flex items-center gap-1.5">
                              {canRunCodex ? <button type="button" disabled={Boolean(actionId)} onClick={() => { void runCodex(meta) }} className="table-action-btn h-8 px-2.5">
                                {actionId === `codex:${meta.id}` ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <FileKey2 className="mr-1.5 h-3.5 w-3.5" />}
                                {t(language, '提交补跑', 'Run Codex')}
                              </button> : null}
                              {codexTaskId ? <button type="button" onClick={() => { void loadCodexLogs(meta) }} className="table-action-btn h-8 px-2.5">
                                <TerminalSquare className="mr-1.5 h-3.5 w-3.5" />{codexLogTaskId === codexTaskId ? t(language, '收起日志', 'Hide logs') : t(language, '查看日志', 'View logs')}
                              </button> : null}
                            </div>
                          </div>
                          {meta.codex?.message || meta.codex?.error ? <div className={cn('mt-1.5 text-[11px]', meta.codex?.error ? 'text-red-400' : 'text-[var(--text-muted)]')}>{String(meta.codex?.error || meta.codex?.message)}</div> : null}
                          {codexLogTaskId === codexTaskId ? <div className="mt-2 max-h-48 overflow-auto rounded-md border border-white/10 bg-[#0b1220] p-2 font-mono text-[10px] text-slate-300">
                            {codexLogsLoading ? <div className="flex items-center gap-2 py-3 text-slate-500"><Loader2 className="h-3.5 w-3.5 animate-spin" />{t(language, '正在读取 Codex 日志', 'Loading Codex logs')}</div> : codexLogs.length === 0 ? <div className="py-3 text-slate-500">{t(language, '暂无 Codex 日志', 'No Codex logs')}</div> : codexLogs.slice(-80).map((entry) => <div key={String(entry?.id || `${entry?.created_at}-${entry?.message}`)} className="border-b border-white/5 px-1 py-1.5 last:border-0"><span className={cn('mr-2', normalized(entry?.level) === 'error' ? 'text-red-400' : 'text-sky-400')}>[{String(entry?.level || 'info')}]</span>{String(entry?.message || entry?.line || entry?.detail?.message || '')}</div>)}
                          </div> : null}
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
    </Card>
  )
}
