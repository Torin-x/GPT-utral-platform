/* eslint-disable @typescript-eslint/no-explicit-any */

export const KAKAO_PROGRESS_STAGES = [
  'kakao_account_setup',
  'kakao_preflight',
  'kakao_generate_link',
  'kakao_api_payment',
  'kakao_plus_recheck',
  'kakao_subscription_cancel',
  'kakao_codex_followup',
  'kakao_complete',
] as const

export type KakaoProgressStage = (typeof KAKAO_PROGRESS_STAGES)[number]
export type KakaoStageState = 'success' | 'active' | 'error' | 'warning' | 'waiting' | 'skipped'
export type KakaoCodexStatus = 'not_run' | 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted' | 'skipped' | 'deactivated'
export type KakaoWorkflowStatus =
  | 'not_run'
  | 'queued'
  | 'registering'
  | 'preflight'
  | 'extracting_link'
  | 'link_ready'
  | 'paying'
  | 'payment_failed'
  | 'plus_rechecking'
  | 'plus_recheck_failed'
  | 'cancelling_renewal'
  | 'cancellation_failed'
  | 'banned'
  | 'blocked'
  | 'not_eligible'
  | 'uncertain'
  | 'completed'
  | 'cancelled'
  | 'link_failed'

export type KakaoProgressModel = {
  status: KakaoWorkflowStatus
  currentStage: KakaoProgressStage
  progress: number
  stageStates: Record<KakaoProgressStage, KakaoStageState>
  result: any
  payment: any
  url: string
  paymentEnabled: boolean
  paymentReached: boolean
  plusRecheckReached: boolean
  cancellationReached: boolean
  linkOnlyComplete: boolean
  codexStatus: KakaoCodexStatus
  codexEnabled: boolean
}

const PROGRESS_BY_STATUS: Record<KakaoWorkflowStatus, number> = {
  not_run: 0,
  queued: 5,
  registering: 12,
  preflight: 22,
  extracting_link: 38,
  link_ready: 55,
  paying: 62,
  payment_failed: 62,
  plus_rechecking: 76,
  plus_recheck_failed: 76,
  cancelling_renewal: 87,
  cancellation_failed: 87,
  banned: 22,
  blocked: 38,
  not_eligible: 22,
  uncertain: 62,
  completed: 100,
  cancelled: 5,
  link_failed: 38,
}

function normalized(value: unknown) {
  return String(value || '').trim().toLowerCase()
}

function resultOf(item: any) {
  if (item?.result && typeof item.result === 'object') return item.result
  if (item?.result_summary_json && typeof item.result_summary_json === 'object') return item.result_summary_json
  return {}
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

function linkOf(item: any, result: any) {
  return safeUrl(
    item?.url
      || item?.link
      || item?.long_link
      || result.url
      || result.link
      || result.long_link,
  )
}

function fallbackWorkflowStatus(item: any, result: any): KakaoWorkflowStatus {
  const rawStatus = normalized(item?.status)
  const rawStage = normalized(item?.stage || result.failed_stage || result.last_stage)
  const payment = result.payment && typeof result.payment === 'object' ? result.payment : {}
  const link = linkOf(item, result)
  if (rawStatus === 'cancelled') return 'cancelled'
  if (rawStatus === 'failed' || rawStatus === 'interrupted') {
    if (payment.plus_confirmed) return 'cancellation_failed'
    if (Object.keys(payment).length > 0) return 'uncertain'
    return link ? 'uncertain' : 'link_failed'
  }
  if (payment.cancellation_confirmed) return 'completed'
  if (rawStage === 'subscription_cancel') return 'cancelling_renewal'
  if (rawStage === 'plus_recheck') return 'plus_rechecking'
  if (rawStage === 'api_payment') return 'paying'
  if (['extracting', 'saving'].includes(rawStage)) return 'extracting_link'
  if (rawStage === 'preflight') return 'preflight'
  if (['preparing', 'registering', 'credential_ready', 'parse_credentials', 'select_accounts'].includes(rawStage)) return 'registering'
  if (link) return 'link_ready'
  if (['pending', 'queued', 'claimed', 'running'].includes(rawStatus)) return 'queued'
  return 'not_run'
}

function workflowStatus(item: any, result: any): KakaoWorkflowStatus {
  const payment = result.payment && typeof result.payment === 'object' ? result.payment : {}
  const readyLinkComplete = Boolean(payment.plus_confirmed) && (
    normalized(payment.provider) === 'i7wap_customer_api'
    || normalized(payment.mode) === 'ready_link'
  )
  if (readyLinkComplete) return 'completed'
  const status = normalized(item?.workflow_status || result.workflow_status)
  return Object.prototype.hasOwnProperty.call(PROGRESS_BY_STATUS, status)
    ? status as KakaoWorkflowStatus
    : fallbackWorkflowStatus(item, result)
}

function codexStatusOf(result: any, codex: any): KakaoCodexStatus {
  const followup = result.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
  const normalizeStatus = (value: unknown) => {
    const status = normalized(value)
    if (status === 'success') return 'succeeded'
    if (status === 'retrying') return 'running'
    if (['pending', 'claimed'].includes(status)) return 'queued'
    return status
  }
  const actionable = ['queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted', 'deactivated']
  const live = normalizeStatus(codex?.status)
  const persisted = normalizeStatus(followup.status)
  if (actionable.includes(live)) return live as KakaoCodexStatus
  if (actionable.includes(persisted)) return persisted as KakaoCodexStatus
  if (followup.queued) return 'queued'
  if (normalized(followup.reason) === 'source_completed') return 'succeeded'
  if (normalized(followup.reason) === 'queue_failed') return 'failed'
  if (['disabled', 'account_missing'].includes(normalized(followup.reason))) return 'skipped'
  return 'not_run'
}

function currentStageIndex(status: KakaoWorkflowStatus, item: any, result: any) {
  const rawStage = normalized(item?.stage || result.failed_stage || result.last_stage)
  if (status === 'uncertain') {
    if (rawStage === 'subscription_cancel') return 5
    if (rawStage === 'plus_recheck') return 4
    if (rawStage === 'api_payment' || Object.keys(result.payment || {}).length > 0) return 3
    if (linkOf(item, result)) return 2
  }
  const indexes: Record<KakaoWorkflowStatus, number> = {
    not_run: 0,
    queued: 0,
    registering: 0,
    preflight: 1,
    extracting_link: 2,
    link_ready: 7,
    paying: 3,
    payment_failed: 3,
    plus_rechecking: 4,
    plus_recheck_failed: 4,
    cancelling_renewal: 5,
    cancellation_failed: 5,
    banned: 1,
    blocked: 2,
    not_eligible: 1,
    uncertain: 3,
    completed: 7,
    cancelled: 0,
    link_failed: 2,
  }
  return indexes[status]
}

export function buildKakaoProgress(
  item: any,
  options: { paymentEnabled?: boolean; codexEnabled?: boolean; codex?: any } = {},
): KakaoProgressModel {
  const result = resultOf(item)
  const payment = result.payment && typeof result.payment === 'object' ? result.payment : {}
  const url = linkOf(item, result)
  const status = workflowStatus(item, result)
  const paymentEvidence = Object.keys(payment).length > 0
  const paymentEnabled = Boolean(options.paymentEnabled || paymentEvidence)
  const paymentReached = paymentEnabled && (
    paymentEvidence
    || ['paying', 'payment_failed', 'plus_rechecking', 'plus_recheck_failed', 'cancelling_renewal', 'cancellation_failed', 'completed', 'uncertain'].includes(status)
  )
  const plusRecheckReached = paymentReached && (
    payment.plus_confirmed
    || payment.payment_callback_received
    || ['plus_rechecking', 'plus_recheck_failed', 'cancelling_renewal', 'cancellation_failed', 'completed'].includes(status)
  )
  const cancellationReached = plusRecheckReached && (
    payment.cancellation_confirmed
    || ['cancelling_renewal', 'cancellation_failed', 'completed'].includes(status)
  )
  const linkOnlyComplete = status === 'link_ready' && !paymentEnabled
  const primaryCurrentIndex = linkOnlyComplete ? 7 : currentStageIndex(status, item, result)
  const itemStatus = normalized(item?.status)
  const attention = ['payment_failed', 'plus_recheck_failed', 'cancellation_failed', 'banned', 'blocked', 'not_eligible', 'uncertain', 'cancelled', 'link_failed'].includes(status)
  const warning = ['uncertain', 'cancelled', 'not_eligible'].includes(status)
  const terminalAttention = attention && ['failed', 'cancelled', 'interrupted'].includes(itemStatus)
  const stageStates = {} as Record<KakaoProgressStage, KakaoStageState>

  KAKAO_PROGRESS_STAGES.forEach((stage, index) => {
    if (!paymentEnabled && index >= 3 && index <= 5) {
      stageStates[stage] = 'skipped'
    } else if (terminalAttention && index > primaryCurrentIndex) {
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
  const followup = result.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
  const codexStatus = codexStatusOf(result, options.codex)
  const codexHasActivity = !['not_run', 'skipped'].includes(codexStatus)
  const codexEnabled = codexHasActivity
    || codexStatus === 'succeeded'
    || Boolean(options.codexEnabled)
    || Boolean(followup.queued || followup.task_id)
  let codexState: KakaoStageState = 'waiting'
  if (terminalAttention && !codexHasActivity) codexState = 'skipped'
  else if ((linkOnlyComplete || !codexEnabled) && !codexHasActivity) codexState = 'skipped'
  else if (!primaryCompleted && !codexHasActivity) codexState = 'waiting'
  else if (['queued', 'running'].includes(codexStatus)) codexState = 'active'
  else if (codexStatus === 'succeeded') codexState = 'success'
  else if (['failed', 'deactivated'].includes(codexStatus)) codexState = 'error'
  else if (['cancelled', 'interrupted'].includes(codexStatus)) codexState = 'warning'
  else if (codexStatus === 'skipped') codexState = 'skipped'
  stageStates.kakao_codex_followup = codexState

  if (primaryCompleted) {
    stageStates.kakao_complete = ['success', 'skipped'].includes(codexState) ? 'success' : 'waiting'
  }
  const codexPending = primaryCompleted && !['success', 'skipped'].includes(codexState)
  const currentStage = codexPending
    ? 'kakao_codex_followup'
    : KAKAO_PROGRESS_STAGES[primaryCurrentIndex] || KAKAO_PROGRESS_STAGES[0]

  return {
    status,
    currentStage,
    progress: codexPending ? 94 : linkOnlyComplete ? 100 : PROGRESS_BY_STATUS[status],
    stageStates,
    result,
    payment,
    url,
    paymentEnabled,
    paymentReached,
    plusRecheckReached,
    cancellationReached,
    linkOnlyComplete,
    codexStatus,
    codexEnabled,
  }
}
