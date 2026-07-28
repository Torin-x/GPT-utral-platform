/* eslint-disable @typescript-eslint/no-explicit-any */

export const UPI_PROGRESS_STAGES = [
  'upi_free_preflight',
  'upi_create_task',
  'upi_generate_link',
  'upi_api_payment',
  'upi_plus_recheck',
  'upi_codex_followup',
  'upi_complete',
] as const

export type UpiProgressStage = (typeof UPI_PROGRESS_STAGES)[number]
export type UpiStageState = 'success' | 'active' | 'error' | 'warning' | 'waiting' | 'skipped'
export type UpiCodexStatus = 'not_run' | 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted' | 'skipped' | 'deactivated'
export type UpiWorkflowStatus =
  | 'not_run'
  | 'queued'
  | 'registering'
  | 'free_preflight'
  | 'creating_task'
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

export type UpiProgressModel = {
  status: UpiWorkflowStatus
  currentStage: UpiProgressStage
  progress: number
  stageStates: Record<UpiProgressStage, UpiStageState>
  result: any
  state: any
  url: string
  expiryMs: number
  remainingSeconds: number
  paymentTaskId: string
  remoteStatus: string
  paymentEnabled: boolean
  linkOnlyComplete: boolean
  codexStatus: UpiCodexStatus
  codexEnabled: boolean
}

const DEFAULT_LINK_WINDOW_MS = 5 * 60_000

const PROGRESS_BY_STATUS: Record<UpiWorkflowStatus, number> = {
  not_run: 0,
  queued: 5,
  registering: 15,
  free_preflight: 28,
  creating_task: 36,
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

function resultOf(item: any) {
  if (item?.result && typeof item.result === 'object') return item.result
  if (item?.result_summary_json && typeof item.result_summary_json === 'object') return item.result_summary_json
  return {}
}

function stateOf(result: any) {
  return result.upi_state && typeof result.upi_state === 'object' ? result.upi_state : {}
}

function linkUrl(item: any, result: any, state: any) {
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

function linkExpiryMs(item: any, result: any, state: any, url: string) {
  const linkWindow = state.link_window && typeof state.link_window === 'object' ? state.link_window : {}
  const explicitExpiry = parseDateMs(
    result.link_expires_at
      || state.link_expires_at
      || linkWindow.link_expires_at
      || linkWindow.deadline_at
      || item?.link_expires_at,
  )
  if (explicitExpiry > 0) return explicitExpiry
  if (!url) return 0
  const history = Array.isArray(state.history) ? state.history : []
  const linkReadyAt = history.find((entry: any) => normalized(entry?.stage) === 'link_ready')?.at
  const extractedAt = parseDateMs(linkWindow.extracted_at || result.extracted_at || linkReadyAt)
  if (!extractedAt) return 0
  const configuredWindowSeconds = Number(linkWindow.max_window_seconds)
  const windowMs = Number.isFinite(configuredWindowSeconds) && configuredWindowSeconds > 0
    ? configuredWindowSeconds * 1000
    : DEFAULT_LINK_WINDOW_MS
  return extractedAt + windowMs
}

function workflowStatus(item: any, result: any, state: any, url: string, expiryMs: number, now: number): UpiWorkflowStatus {
  const itemStatus = normalized(item?.status)
  const stage = normalized(state.current_stage || item?.stage)
  const terminal = normalized(state.terminal)
  const errorCode = normalized(item?.error_code || state.error?.code || result.bridge_error?.error_code)
  const errorStage = normalized(state.error?.stage || result.failed_stage)
  const errorMessage = normalized(item?.error_message || state.error?.message || result.bridge_error?.message)
  const remoteStatus = normalized(result.remote_status || state.remote_status || item?.remote_status)
  const paymentTaskId = normalized(result.payment_task_id || state.payment_task_id || item?.payment_task_id)
  const postflightPlan = normalized(result.postflight_plan || state.postflight_plan || state.postcheck?.plan)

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
  if (
    stage.includes('upi_create_task')
    || stage.includes('create_payment_task')
    || stage.includes('payment_task_queued')
    || (!url && paymentTaskId && ['queued', 'awaiting_checkout', 'pending', 'assigned', 'processing'].includes(remoteStatus))
  ) return 'creating_task'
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

export function upiStageIndexFromRaw(value: unknown) {
  const stage = normalized(value)
  if (!stage) return -1
  if (stage.includes('codex')) return 5
  if (stage.startsWith('terminal_') || ['completed', 'done', 'persisted', 'saving'].includes(stage)) return 6
  if (stage.includes('postflight') || stage.includes('postcheck') || stage.includes('plus_')) return 4
  if (stage.includes('payment') || stage === 'paid_remote' || stage.includes('api_task')) return 3
  if (stage.includes('link') || stage.includes('bridge') || stage.includes('extract') || stage.includes('checkout') || stage.includes('promotion')) return 2
  if (stage.includes('upi_create_task') || stage.includes('create_payment_task') || stage.includes('payment_task_queued')) return 1
  if (stage.includes('preflight') || stage.includes('free_check') || stage.includes('register')) return 0
  return -1
}

function currentStageIndex(status: UpiWorkflowStatus, item: any, result: any, state: any) {
  const errorIndex = upiStageIndexFromRaw(state.error?.stage || result.failed_stage)
  if (errorIndex >= 0 && ['link_expired', 'link_failed', 'payment_failed', 'plus_recheck_failed', 'banned', 'not_eligible', 'uncertain', 'cancelled'].includes(status)) return errorIndex
  const indexes: Record<UpiWorkflowStatus, number> = {
    not_run: 0,
    queued: 0,
    registering: 0,
    free_preflight: 0,
    banned: 0,
    not_eligible: 0,
    creating_task: 1,
    extracting_link: 2,
    link_failed: 2,
    waiting_payment: 3,
    paying: 3,
    link_expired: 3,
    payment_failed: 3,
    uncertain: 3,
    plus_rechecking: 4,
    plus_recheck_failed: 4,
    completed: 6,
    cancelled: 6,
  }
  const rawIndex = upiStageIndexFromRaw(state.current_stage || item?.stage)
  return Math.max(indexes[status], rawIndex >= 0 && rawIndex < 6 ? rawIndex : 0)
}

function codexStatusOf(result: any, codex: any): UpiCodexStatus {
  const followup = result.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
  const normalizeStatus = (value: unknown) => {
    const status = normalized(value)
    if (status === 'success') return 'succeeded'
    if (status === 'retrying') return 'running'
    if (['pending', 'claimed'].includes(status)) return 'queued'
    return status
  }
  const live = normalizeStatus(codex?.status)
  const persisted = normalizeStatus(followup.status)
  const reason = normalized(followup.reason)
  const actionable = ['queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted', 'deactivated']
  if (actionable.includes(live)) return live as UpiCodexStatus
  if (actionable.includes(persisted)) return persisted as UpiCodexStatus
  if (followup.queued) return 'queued'
  if (reason === 'source_completed') return 'succeeded'
  if (reason === 'queue_failed') return 'failed'
  if (['disabled', 'account_missing'].includes(reason)) return 'skipped'
  const status = live || persisted || 'not_run'
  return ['not_run', 'queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted', 'skipped', 'deactivated'].includes(status)
    ? status as UpiCodexStatus
    : 'not_run'
}

export function buildUpiProgress(item: any, options: { now?: number; paymentEnabled?: boolean; codexEnabled?: boolean; codex?: any } = {}): UpiProgressModel {
  const now = options.now ?? Date.now()
  const result = resultOf(item)
  const state = stateOf(result)
  const url = linkUrl(item, result, state)
  const expiryMs = linkExpiryMs(item, result, state, url)
  const status = workflowStatus(item, result, state, url, expiryMs, now)
  const paymentTaskId = String(result.payment_task_id || state.payment_task_id || item?.payment_task_id || '')
  const remoteStatus = String(result.remote_status || state.remote_status || item?.remote_status || '')
  const paymentEvidence = Boolean(paymentTaskId || normalized(remoteStatus))
  const paymentEnabled = Boolean(options.paymentEnabled || paymentEvidence)
  const terminal = normalized(state.terminal)
  const itemStatus = normalized(item?.status)
  const linkOnlyComplete = !paymentEnabled && Boolean(url) && (terminal === 'link_ready' || itemStatus === 'succeeded')
  const primaryCurrentIndex = linkOnlyComplete ? 6 : currentStageIndex(status, item, result, state)
  const attention = ['link_expired', 'link_failed', 'payment_failed', 'plus_recheck_failed', 'banned', 'not_eligible', 'uncertain', 'cancelled'].includes(status)
  const warning = ['waiting_payment', 'link_expired', 'uncertain', 'not_eligible', 'cancelled'].includes(status)
  const stageStates = {} as Record<UpiProgressStage, UpiStageState>
  const followup = result.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
  const codexStatus = codexStatusOf(result, options.codex)
  const codexHasActivity = !['not_run', 'skipped'].includes(codexStatus)
  const codexEnabled = codexHasActivity
    || codexStatus === 'succeeded'
    || Boolean(options.codexEnabled)
    || Boolean(followup.queued || followup.task_id || normalized(followup.reason) === 'source_completed')

  UPI_PROGRESS_STAGES.forEach((stage, index) => {
    if (!paymentEnabled && (stage === 'upi_api_payment' || stage === 'upi_plus_recheck')) {
      stageStates[stage] = 'skipped'
    } else if (linkOnlyComplete || status === 'completed' || index < primaryCurrentIndex) {
      stageStates[stage] = 'success'
    } else if (index > primaryCurrentIndex || status === 'not_run') {
      stageStates[stage] = 'waiting'
    } else if (attention) {
      stageStates[stage] = warning ? 'warning' : 'error'
    } else {
      stageStates[stage] = 'active'
    }
  })

  const primaryCompleted = linkOnlyComplete || status === 'completed'
  let codexState: UpiStageState = 'waiting'
  if ((linkOnlyComplete || !codexEnabled) && !codexHasActivity) codexState = 'skipped'
  else if (!primaryCompleted && !codexHasActivity) codexState = 'waiting'
  else if (['queued', 'running'].includes(codexStatus)) codexState = 'active'
  else if (codexStatus === 'succeeded') codexState = 'success'
  else if (['failed', 'deactivated'].includes(codexStatus)) codexState = 'error'
  else if (['cancelled', 'interrupted'].includes(codexStatus)) codexState = 'warning'
  else if (codexStatus === 'skipped') codexState = 'skipped'
  stageStates.upi_codex_followup = codexState

  if (primaryCompleted) {
    stageStates.upi_complete = ['success', 'skipped'].includes(codexState) ? 'success' : 'waiting'
  }
  const codexPending = primaryCompleted && !['success', 'skipped'].includes(codexState)
  const currentStage = codexPending ? 'upi_codex_followup' : UPI_PROGRESS_STAGES[primaryCurrentIndex] || UPI_PROGRESS_STAGES[0]

  return {
    status,
    currentStage,
    progress: codexPending ? 92 : linkOnlyComplete ? 100 : PROGRESS_BY_STATUS[status],
    stageStates,
    result,
    state,
    url,
    expiryMs,
    remainingSeconds: expiryMs > 0 ? Math.max(0, Math.floor((expiryMs - now) / 1000)) : 0,
    paymentTaskId,
    remoteStatus,
    paymentEnabled,
    linkOnlyComplete,
    codexStatus,
    codexEnabled,
  }
}
