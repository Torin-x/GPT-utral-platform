/* eslint-disable @typescript-eslint/no-explicit-any */
import { Fragment, useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import {
  Activity,
  AlertCircle,
  Check,
  CheckCircle2,
  ChevronDown,
  Clipboard,
  Clock3,
  Copy,
  Ellipsis,
  ExternalLink,
  Link2,
  Loader2,
  FileKey2,
  Mail,
  RefreshCw,
  RotateCcw,
  Search,
  ShieldCheck,
  TerminalSquare,
  Users,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Card } from '@/components/ui/card'
import {
  UPI_PROGRESS_STAGES,
  buildUpiProgress,
  upiStageIndexFromRaw,
  type UpiProgressModel,
  type UpiWorkflowStatus,
} from '@/lib/upi-progress'
import { apiFetch, cn } from '@/lib/utils'

type UpiAccountResultsProps = {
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
}

type WorkflowStatus = UpiWorkflowStatus

type FilterValue = 'all' | WorkflowStatus
type ViewMode = 'current' | 'history'
type BadgeVariant = 'default' | 'success' | 'warning' | 'danger' | 'secondary'
type StageTone = 'success' | 'active' | 'error' | 'warning' | 'neutral' | 'skipped'

type StageDetail = {
  key: 'preflight' | 'link' | 'payment' | 'plus' | 'codex' | 'complete'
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
  progressModel: UpiProgressModel
}

const STATUS_LABELS: Record<WorkflowStatus, [string, string]> = {
  not_run: ['未运行', 'Not run'],
  queued: ['排队中', 'Queued'],
  registering: ['注册中', 'Registering'],
  free_preflight: ['账号准备', 'Account setup'],
  extracting_link: ['提链中', 'Extracting link'],
  link_ready: ['链接已生成', 'Link ready'],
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
    options: ['completed', 'link_ready', 'link_expired', 'link_failed', 'payment_failed', 'plus_recheck_failed', 'banned', 'not_eligible', 'uncertain', 'cancelled', 'not_run'],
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

function paymentLabel(meta: Pick<AccountMeta, 'status' | 'paymentStatus' | 'paymentTaskId' | 'progressModel'>, language: string) {
  const remote = normalized(meta.paymentStatus)
  if (!meta.progressModel.paymentReached) {
    if (meta.progressModel.linkOnlyComplete) return t(language, '未进入 API 支付', 'API payment not entered')
    return ATTENTION_STATUSES.has(meta.status)
      ? t(language, '未进入支付', 'Payment not entered')
      : t(language, '等待提链完成', 'Waiting for link extraction')
  }
  if (meta.status === 'link_expired') return t(language, '支付链接已过期', 'Payment link expired')
  if (meta.status === 'payment_failed') return t(language, '支付失败', 'Payment failed')
  if (meta.status === 'plus_rechecking' || meta.status === 'completed') return t(language, '支付已完成', 'Payment completed')
  const remoteLabels: Record<string, [string, string]> = {
    queued: ['排队中', 'Queued'],
    pending: ['等待接单', 'Pending'],
    assigned: ['支付中', 'Assigned'],
    processing: ['支付中', 'Processing'],
    awaiting_publisher: ['等待支付处理', 'Awaiting payment processing'],
    awaiting_refresh: ['等待链接释放', 'Awaiting link release'],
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
  if (meta.paymentTaskId) return t(language, '已提交', 'Submitted')
  return t(language, '未提交', 'Not submitted')
}

function statusVariant(status: WorkflowStatus): BadgeVariant {
  if (status === 'completed' || status === 'link_ready') return 'success'
  if (RUNNING_STATUSES.has(status)) return status === 'waiting_payment' ? 'warning' : 'default'
  if (ATTENTION_STATUSES.has(status)) return ['uncertain', 'not_eligible', 'cancelled'].includes(status) ? 'warning' : 'danger'
  return 'secondary'
}

function paymentVariant(meta: Pick<AccountMeta, 'status' | 'paymentStatus' | 'progressModel'>): BadgeVariant {
  const { status, paymentStatus } = meta
  if (!meta.progressModel.paymentReached) return 'secondary'
  const remote = normalized(paymentStatus)
  if (['completed', 'succeeded', 'paid'].includes(remote) || ['plus_rechecking', 'completed'].includes(status)) return 'success'
  if (['failed', 'rejected', 'cancelled', 'canceled', 'expired'].includes(remote) || ['link_expired', 'payment_failed'].includes(status)) return 'danger'
  if (remote || ['waiting_payment', 'paying'].includes(status)) return 'warning'
  return 'secondary'
}

function paymentSucceeded(meta: Pick<AccountMeta, 'status' | 'paymentStatus' | 'progressModel'>) {
  if (!meta.progressModel.paymentReached) return false
  const remote = normalized(meta.paymentStatus)
  return ['completed', 'succeeded', 'paid'].includes(remote) || ['plus_rechecking', 'completed'].includes(meta.status)
}

function codexStatus(meta: AccountMeta) {
  return meta.progressModel.codexStatus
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
  { key: 'preflight', zh: '账号准备', en: 'Account setup' },
  { key: 'link', zh: '生成链接', en: 'Generate link' },
  { key: 'payment', zh: 'API 支付', en: 'API payment' },
  { key: 'plus', zh: 'Plus 复检', en: 'Plus recheck' },
  { key: 'codex', zh: 'Codex 补跑', en: 'Codex follow-up' },
  { key: 'complete', zh: '完成', en: 'Complete' },
]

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
  const codexStartedAt = parseDateMs(meta.codex?.started_at || meta.codex?.queued_at)
    || firstMatching((stage) => stage === 'terminal_plus_confirmed')
  const codexFinishedAt = parseDateMs(meta.codex?.finished_at)
  return [
    firstMatching((stage) => stage.includes('preflight')),
    firstMatching((stage) => stage === 'preflight_free') || firstMatching((stage) => upiStageIndexFromRaw(stage) === 1),
    firstMatching((stage) => stage === 'link_ready'),
    firstMatching((stage) => ['paid_remote', 'payment_uncertain'].includes(stage) || stage.includes('postflight')),
    codexStartedAt,
    codexFinishedAt || (entries.length > 0 && meta.status === 'completed' ? parseDateMs(meta.finishedAt) : 0),
  ]
}

function stageValue(meta: AccountMeta, key: StageDetail['key'], tone: StageTone, language: string) {
  const result = resultOf(meta.item)
  const state = stateOf(meta.item)
  if (tone === 'skipped') {
    return key === 'payment'
      ? t(language, '未进入 API 支付', 'API payment was not entered')
      : key === 'plus'
        ? t(language, '未执行 Plus 复检', 'Plus recheck was not run')
        : key === 'codex'
          ? codexLabel(meta, language)
          : t(language, '已跳过', 'Skipped')
  }
  if (tone === 'neutral') return key === 'codex' ? codexLabel(meta, language) : t(language, '未开始', 'Not started')
  if (tone === 'error' || tone === 'warning') {
    if (key === 'codex') return String(meta.codex?.error || meta.codex?.message || codexLabel(meta, language))
    if (key === 'payment' && meta.status === 'waiting_payment') return t(language, '等待支付', 'Waiting payment')
    if (key === 'payment') return paymentLabel(meta, language)
    return meta.errorMessage || t(language, ...STATUS_LABELS[meta.status])
  }
  if (key === 'preflight') {
    if (tone === 'active') return t(language, '正在准备提链', 'Preparing link extraction')
    const preflightPlan = normalized(result.preflight_plan || state.preflight_plan || state.precheck?.plan)
    if (preflightPlan === 'free') return t(language, 'Free · 已通过', 'Free · passed')
    if (preflightPlan === 'plus') return t(language, 'Plus · 不符合条件', 'Plus · not eligible')
    return t(language, '准备完成', 'Ready')
  }
  if (key === 'link') {
    if (tone === 'active') {
      const remoteStatus = normalized(result.remote_status || state.remote_status)
      const checkoutReceived = state.bridge_evidence?.checkout_received === true
      if (!checkoutReceived && ['queued', 'awaiting_checkout', 'pending', 'assigned'].includes(remoteStatus)) {
        return t(language, '等待 Foarge 支付空位，随后生成链接', 'Waiting for a Foarge payment slot before generating the link')
      }
      return t(language, '正在生成链接', 'Generating link')
    }
    return meta.url ? t(language, '链接已生成', 'Link generated') : t(language, '已完成', 'Completed')
  }
  if (key === 'payment') return paymentLabel(meta, language)
  if (key === 'plus') {
    if (tone === 'active') return t(language, '正在确认 Plus', 'Verifying Plus')
    return meta.plan === 'Plus' || meta.status === 'completed' ? t(language, 'Plus 已确认', 'Plus confirmed') : t(language, '复检完成', 'Recheck completed')
  }
  if (key === 'codex') return codexLabel(meta, language)
  if (meta.progressModel.linkOnlyComplete) return t(language, '链接已就绪', 'Link ready')
  return meta.status === 'completed' ? t(language, '全流程完成', 'Workflow complete') : t(language, '正在收尾', 'Finalizing')
}

function buildStageDetails(meta: AccountMeta, now: number, language: string): StageDetail[] {
  const boundaries = stageBoundaries(meta)
  return UPI_STAGE_DEFINITIONS.map((definition, index) => {
    const state = meta.progressModel.stageStates[UPI_PROGRESS_STAGES[index]]
    const tone: StageTone = state === 'waiting' ? 'neutral' : state
    const start = boundaries[index]
    const nextBoundary = boundaries.slice(index + 1).find((value) => value > start) || 0
    const terminalEnd = Math.max(parseDateMs(meta.finishedAt), parseDateMs(meta.codex?.finished_at))
    const end = nextBoundary || (tone === 'active' || tone === 'warning' ? now : terminalEnd)
    return {
      ...definition,
      tone,
      value: stageValue(meta, definition.key, tone, language),
      elapsed: !['neutral', 'skipped'].includes(tone) && start > 0 && end >= start ? formatStageElapsed(end - start) : '—',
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

function getPrimaryToken(account: any) {
  if (account?.primary_token) return String(account.primary_token)
  const credentials = Array.isArray(account?.credentials) ? account.credentials : []
  const primary = credentials.find((entry: any) => entry?.scope === 'platform' && entry?.is_primary && entry?.value)
    || credentials.find((entry: any) => entry?.scope === 'platform' && entry?.credential_type === 'token' && entry?.value)
  return String(primary?.value || '')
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
      workflow_status: 'extracting_link',
      started_at: timestamp(-49_000),
      result: {
        preflight_plan: 'free',
        payment_task_id: 'upi-slot-demo-10241',
        remote_status: 'awaiting_checkout',
        upi_state: {
          current_stage: 'api_payment',
          preflight_plan: 'free',
          bridge_evidence: {
            checkout_received: false,
            payment_task_id: 'upi-slot-demo-10241',
            remote_status: 'awaiting_checkout',
          },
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
      workflow_status: 'waiting_payment',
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
      workflow_status: 'paying',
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
      workflow_status: 'plus_rechecking',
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
      email: 'codex.running@example.com',
      plan_name: 'Plus',
      status: 'succeeded',
      stage: 'completed',
      workflow_status: 'completed',
      started_at: timestamp(-418_000),
      finished_at: timestamp(-72_000),
      result: {
        preflight_plan: 'free',
        postflight_plan: 'plus',
        url: paymentLink('completed'),
        link_expires_at: timestamp(2 * 60_000),
        payment_task_id: 'upi-pay-demo-883106',
        remote_status: 'completed',
        codex_followup: {
          queued: true,
          status: 'running',
          task_id: 'codex-demo-883106',
          queued_at: timestamp(-68_000),
          started_at: timestamp(-62_000),
        },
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
      workflow_status: 'link_expired',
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
      workflow_status: 'plus_recheck_failed',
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
      workflow_status: 'not_eligible',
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
      workflow_status: 'banned',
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
  paymentEnabled = true,
  codexEnabled = false,
  onSelectItem,
  onCodexStatusesChange,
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
  const [verifiedPlans, setVerifiedPlans] = useState<Record<string, string>>({})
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
      const accountId = String(item?.account_id || result.account_id || '')
      const codex = codexByAccount[accountId] || result.codex_followup || {}
      const progressModel = buildUpiProgress(item, {
        now,
        paymentEnabled: demoEnabled || paymentEnabled,
        codexEnabled: view === 'current' ? codexEnabled : undefined,
        codex,
      })
      const status = progressModel.status
      return {
        item,
        id: String(item?.id || item?.run_item_id || `${item?.email || 'account'}-${item?.sequence || 0}`),
        accountId,
        email: String(item?.email || item?.credential?.email || result.email || '—'),
        plan: verifiedPlans[accountId] || planLabel(item),
        status,
        url: progressModel.url,
        progress: progressModel.progress,
        paymentStatus: String(result.remote_status || state.remote_status || item?.remote_status || ''),
        paymentTaskId: String(result.payment_task_id || state.payment_task_id || item?.payment_task_id || ''),
        expiryMs: progressModel.expiryMs,
        startedAt: item?.started_at,
        finishedAt: item?.finished_at || (['succeeded', 'failed', 'cancelled', 'interrupted'].includes(normalized(item?.status)) ? item?.updated_at : ''),
        errorMessage: String(item?.error_message || state.error?.message || result.bridge_error?.message || ''),
        codex,
        progressModel,
      }
    })
  }, [codexByAccount, codexEnabled, currentSourceItems, demoEnabled, historySourceItems, now, paymentEnabled, verifiedPlans, view])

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
        onCodexStatusesChange?.(next)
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
  }, [codexAccountKey, demoEnabled, onCodexStatusesChange])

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

  const copyAccountMaterial = async (meta: AccountMeta, kind: 'email' | 'token' | 'line') => {
    setActionMessage('')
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
      if (!value) return
      await copyText(value)
      const copiedKey = `${meta.id}:${kind}`
      setCopiedId(copiedKey)
      setActionMessage(t(language, `${meta.email} 的${kind === 'email' ? '邮箱' : kind === 'token' ? ' Token' : '账号整行'}已复制`, `${meta.email} copied`))
      window.setTimeout(() => setCopiedId((current) => current === copiedKey ? '' : current), 1600)
    } catch (caught) {
      setActionMessage(caught instanceof Error ? caught.message : String(caught))
    }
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

  const verifySubscription = async (meta: AccountMeta) => {
    if (!meta.accountId) return
    setActionId(`verify:${meta.id}`)
    setActionMessage('')
    try {
      const response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(meta.accountId)}/subscription/verify`, { method: 'POST' })
      const plan = String(response?.plan || 'unknown').toLowerCase()
      setVerifiedPlans((current) => ({ ...current, [meta.accountId]: plan === 'plus' ? 'Plus' : plan === 'free' ? 'Free' : plan }))
      setActionMessage(t(language, `${meta.email} 已验证为 ${plan === 'plus' ? 'Plus' : plan === 'free' ? 'Free' : plan}`, `${meta.email} verified as ${plan}`))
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
    if (nextExpanded) onSelectItem?.(meta.item, meta.id)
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
        <table className="table-fixed w-full min-w-[1320px] text-xs">
          <colgroup>
            <col className="w-[20%]" />
            <col className="w-[6%]" />
            <col className="w-[21%]" />
            <col className="w-[7%]" />
            <col className="w-[9%]" />
            <col className="w-[9%]" />
            <col className="w-[6%]" />
            <col className="w-[22%]" />
          </colgroup>
          <thead>
            <tr className="border-b border-[var(--border)] bg-[var(--bg-pane)] text-left">
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '账号', 'Account')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '套餐', 'Plan')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, 'UPI 进度', 'UPI progress')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '支付', 'Payment')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, 'Codex 补跑', 'Codex follow-up')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '链接有效期', 'Link validity')}</th>
              <th className="px-4 py-2.5 font-medium text-[var(--text-muted)]">{t(language, '耗时', 'Elapsed')}</th>
              <th className="px-4 py-2.5 text-right font-medium text-[var(--text-muted)]">{t(language, '操作', 'Actions')}</th>
            </tr>
          </thead>
          <tbody>
            {visibleMetas.length === 0 ? (
              <tr>
                <td colSpan={8} className="px-4 py-14 text-center text-sm text-[var(--text-muted)]">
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
              const hideLinkValidity = paymentSucceeded(meta)
              const expanded = expandedId === meta.id
              const stages = buildStageDetails(meta, now, language)
              const rawItemStatus = normalized(meta.item?.status)
              const canReconcile = Boolean(meta.accountId) && ['waiting_payment', 'paying', 'payment_failed', 'plus_recheck_failed', 'uncertain', 'cancelled'].includes(meta.status)
              const canRetry = ['failed', 'interrupted', 'cancelled'].includes(rawItemStatus)
              const currentCodexStatus = codexStatus(meta)
              const codexActive = ['queued', 'running'].includes(currentCodexStatus)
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
                          ATTENTION_STATUSES.has(meta.status) ? 'bg-red-500' : meta.progressModel.stageStates.upi_complete === 'success' ? 'bg-emerald-500' : 'bg-[var(--accent)]',
                        )}
                        style={{ width: `${meta.progress}%` }}
                      />
                    </div>
                    {meta.errorMessage ? <div className="mt-1 max-w-56 truncate text-[10px] text-red-400" title={meta.errorMessage}>{meta.errorMessage}</div> : null}
                  </td>
                  <td className="px-4 py-3">
                    <Badge variant={paymentVariant(meta)}>{paymentLabel(meta, language)}</Badge>
                    {meta.progressModel.paymentReached && meta.paymentTaskId ? <div className="mt-1 font-mono text-[10px] text-[var(--text-muted)]" title={meta.paymentTaskId}>#{shortId(meta.paymentTaskId)}</div> : null}
                  </td>
                  <td className="px-4 py-3">
                    <Badge variant={codexVariant(meta)}>{codexLabel(meta, language)}</Badge>
                    {codexTaskId ? <div className="mt-1 font-mono text-[10px] text-[var(--text-muted)]" title={codexTaskId}>#{shortId(codexTaskId)}</div> : null}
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
                      <DropdownMenu.Root>
                        <DropdownMenu.Trigger asChild>
                          <button type="button" className="table-action-btn h-8 w-8" aria-label={t(language, '打开账号操作', 'Open account actions')} title={t(language, '账号操作', 'Account actions')}>
                            {actionId.endsWith(`:${meta.id}`) ? <Loader2 className="h-4 w-4 animate-spin" /> : <Ellipsis className="h-4 w-4" />}
                          </button>
                        </DropdownMenu.Trigger>
                        <DropdownMenu.Portal>
                          <DropdownMenu.Content align="end" sideOffset={6} className="z-50 w-72 rounded-lg border border-[var(--border)] bg-[var(--bg-card)] p-1.5 shadow-2xl">
                            <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{t(language, '账号与订阅', 'Account and subscription')}</DropdownMenu.Label>
                            <ActionMenuItem icon={actionId === `verify:${meta.id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : <ShieldCheck className="h-4 w-4" />} title={t(language, '验证订阅', 'Verify subscription')} description={t(language, '使用账号 AT 实时检测 Free / Plus', 'Check Free / Plus using the account token')} tone="sky" disabled={!meta.accountId || Boolean(actionId)} onSelect={() => { void verifySubscription(meta) }} />
                            <ActionMenuItem icon={actionId === `codex:${meta.id}` || codexActive ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileKey2 className="h-4 w-4" />} title={codexActive ? t(language, 'Codex 补跑中', 'Codex follow-up running') : t(language, '补跑 Codex', 'Run Codex follow-up')} description={codexActive ? t(language, '状态会自动刷新', 'Status refreshes automatically') : t(language, '把该账号加入 Codex OAuth 补跑队列', 'Queue this account for Codex OAuth')} tone="violet" disabled={!canRunCodex || Boolean(actionId)} onSelect={() => { void runCodex(meta) }} />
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
                    <td colSpan={8} className="px-4 py-3">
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
                        <div className="mt-3 grid grid-cols-6 gap-2" aria-label={t(language, 'UPI 处理阶段', 'UPI processing stages')}>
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
                                  stage.tone === 'skipped' && 'border-dashed border-[var(--border)] bg-[var(--bg-input)]/45',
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
                                    stage.tone === 'skipped' && 'text-[var(--text-muted)]',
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
