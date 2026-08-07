/* eslint-disable @typescript-eslint/no-explicit-any */

export const GCASH_PROGRESS_STAGES = [
  'gcash_account_setup',
  'gcash_preflight',
  'gcash_checkout',
  'gcash_promotion',
  'gcash_billing',
  'gcash_action',
  'gcash_qr',
  'gcash_saving',
  'gcash_complete',
] as const

export type GcashProgressStage = (typeof GCASH_PROGRESS_STAGES)[number]
export type GcashStageState = 'success' | 'active' | 'error' | 'warning' | 'waiting' | 'skipped'
export type GcashProgressTone = 'success' | 'active' | 'error' | 'warning' | 'neutral'

export const GCASH_STAGE_META: Record<GcashProgressStage, { zh: string; en: string; timingKeys: string[] }> = {
  gcash_account_setup: { zh: '账号准备', en: 'Account setup', timingKeys: ['preparing', 'registering', 'credential_ready', 'parse_credentials', 'select_accounts'] },
  gcash_preflight: { zh: '代理与预检', en: 'Proxy and preflight', timingKeys: ['gcash_eligibility', 'gcash_eligibility_confirm', 'preflight', 'retrying'] },
  gcash_checkout: { zh: '创建 PH Checkout', en: 'Create PH checkout', timingKeys: ['gcash_checkout'] },
  gcash_promotion: { zh: '提交 Promotion', en: 'Submit promotion', timingKeys: ['gcash_promo'] },
  gcash_billing: { zh: '填写菲律宾资料', en: 'Fill PH billing', timingKeys: ['gcash_billing'] },
  gcash_action: { zh: '提交 GCash', en: 'Submit GCash', timingKeys: ['gcash_action'] },
  gcash_qr: { zh: '提取扫码链接', en: 'Extract QR link', timingKeys: ['gcash_qr'] },
  gcash_saving: { zh: '保存提链结果', en: 'Save link result', timingKeys: ['gcash_done', 'saving'] },
  gcash_complete: { zh: '完成', en: 'Complete', timingKeys: ['completed'] },
}

export type GcashProgressModel = {
  currentStage: GcashProgressStage
  progress: number
  tone: GcashProgressTone
  labelZh: string
  labelEn: string
  stageStates: Record<GcashProgressStage, GcashStageState>
  stageResults: Record<GcashProgressStage, { state: string }>
  attempt: number
  maxAttempts: number
  url: string
}

const STAGE_PROGRESS: Record<GcashProgressStage, number> = {
  gcash_account_setup: 8,
  gcash_preflight: 18,
  gcash_checkout: 35,
  gcash_promotion: 48,
  gcash_billing: 60,
  gcash_action: 74,
  gcash_qr: 88,
  gcash_saving: 96,
  gcash_complete: 100,
}

function normalized(value: unknown) {
  return String(value || '').trim().toLowerCase()
}

function resultOf(item: any) {
  if (item?.result && typeof item.result === 'object') return item.result
  if (item?.result_summary_json && typeof item.result_summary_json === 'object') return item.result_summary_json
  return {}
}

function linkOf(item: any, result: any) {
  return String(item?.url || item?.link || item?.long_link || result.url || result.link || result.long_link || '').trim()
}

function normalizeGcashStage(value: unknown, terminal = false): GcashProgressStage {
  const raw = normalized(value)
  if (['preparing', 'registering', 'credential_ready', 'parse_credentials', 'select_accounts', 'pending', 'queued', 'claimed'].includes(raw)) return 'gcash_account_setup'
  if (['gcash_eligibility', 'gcash_eligibility_confirm', 'preflight', 'retrying'].includes(raw)) return 'gcash_preflight'
  if (raw === 'gcash_checkout') return 'gcash_checkout'
  if (['gcash_promo', 'gcash_promotion'].includes(raw)) return 'gcash_promotion'
  if (raw === 'gcash_billing') return 'gcash_billing'
  if (raw === 'gcash_action' || (terminal && ['extracting', 'extract'].includes(raw))) return 'gcash_action'
  if (raw === 'gcash_qr') return 'gcash_qr'
  if (['extracting', 'extract'].includes(raw)) return 'gcash_preflight'
  if (['gcash_done', 'saving', 'persisted'].includes(raw)) return 'gcash_saving'
  if (['completed', 'complete', 'done'].includes(raw)) return 'gcash_complete'
  return 'gcash_account_setup'
}

function labelFor(stage: GcashProgressStage, state: 'active' | 'failed' | 'cancelled' | 'complete', retrying: boolean) {
  if (state === 'complete') return { zh: 'GCash 扫码链接提取完成', en: 'GCash QR link complete' }
  if (state === 'cancelled') return { zh: 'GCash 提链已停止', en: 'GCash link stopped' }
  if (retrying && state === 'active') return { zh: '更换代理重试完整链路', en: 'Retrying full flow with new proxies' }
  const labels: Record<GcashProgressStage, [string, string]> = {
    gcash_account_setup: ['账号准备', 'Account setup'],
    gcash_preflight: ['选择代理与运行预检', 'Selecting proxies and running preflight'],
    gcash_checkout: ['创建 PH/PHP Checkout', 'Creating PH/PHP checkout'],
    gcash_promotion: ['提交 Promotion 优惠', 'Submitting promotion'],
    gcash_billing: ['填写菲律宾账单资料', 'Filling Philippines billing details'],
    gcash_action: ['选择并提交 GCash 支付方式', 'Selecting and submitting GCash'],
    gcash_qr: ['提取 GCash 扫码链接', 'Extracting GCash QR link'],
    gcash_saving: ['保存 GCash 扫码链接', 'Saving GCash QR link'],
    gcash_complete: ['GCash 扫码链接提取完成', 'GCash QR link complete'],
  }
  const pair = labels[stage]
  return state === 'failed'
    ? { zh: `${pair[0]}失败`, en: `${pair[1]} failed` }
    : { zh: pair[0], en: pair[1] }
}

export function buildGcashProgress(item: any): GcashProgressModel {
  const result = resultOf(item)
  const evidence = result.gcash_progress && typeof result.gcash_progress === 'object' ? result.gcash_progress : {}
  const rawStatus = normalized(item?.status || item?.result_status)
  const url = linkOf(item, result)
  const succeeded = rawStatus === 'succeeded' || Boolean(url)
  const failed = ['failed', 'interrupted', 'banned'].includes(rawStatus) && !succeeded
  const cancelled = rawStatus === 'cancelled' && !succeeded
  const ineligible = normalized(item?.error_code) === 'gcash_ineligible'
  const bridgeTask = result.bridge_error?.task && typeof result.bridge_error.task === 'object' ? result.bridge_error.task : {}
  const terminalStage = result.failed_stage || evidence.stage || result.last_stage
  const rawStage = normalized(item?.stage) === 'completed' ? terminalStage || item?.stage : evidence.stage || item?.stage || terminalStage
  const retrying = normalized(rawStage) === 'retrying'
  const confirmingEligibility = normalized(rawStage) === 'gcash_eligibility_confirm'
  const currentStage = succeeded ? 'gcash_complete' : normalizeGcashStage(rawStage, failed || cancelled)
  const maxAttempts = Math.max(0, Number(evidence.max_attempts || result.max_attempts || bridgeTask.attempts || 0))
  const attempt = Math.max(0, Number(evidence.attempt || result.attempt || (failed ? maxAttempts : 0)))
  const hasStarted = Boolean(item?.started_at) || !['', 'pending'].includes(rawStatus)
  const queued = !hasStarted || ['pending', 'queued', 'claimed'].includes(rawStatus)
  const currentIndex = GCASH_PROGRESS_STAGES.indexOf(currentStage)
  const stageStates = {} as Record<GcashProgressStage, GcashStageState>

  GCASH_PROGRESS_STAGES.forEach((stage, index) => {
    if (succeeded) stageStates[stage] = 'success'
    else if (failed || cancelled) {
      if (index < currentIndex) stageStates[stage] = 'success'
      else if (index === currentIndex) stageStates[stage] = failed ? 'error' : 'warning'
      else stageStates[stage] = 'skipped'
    } else if (queued && !hasStarted) stageStates[stage] = 'waiting'
    else if (index < currentIndex) stageStates[stage] = 'success'
    else if (index === currentIndex) stageStates[stage] = 'active'
    else stageStates[stage] = 'waiting'
  })

  const terminalState = succeeded ? 'complete' : failed ? 'failed' : cancelled ? 'cancelled' : 'active'
  const label = ineligible
    ? { zh: 'GCash 无资格，已跳过提链', en: 'GCash ineligible, link extraction skipped' }
    : confirmingEligibility
      ? { zh: '首次无资格，正在二次确认', en: 'First check was ineligible, confirming again' }
    : queued && !hasStarted
    ? { zh: '等待运行', en: 'Waiting to run' }
    : labelFor(currentStage, terminalState, retrying)
  const attemptSuffixZh = attempt > 0 && maxAttempts > 0 && !succeeded ? ` · 第 ${attempt}/${maxAttempts} 次` : ''
  const attemptSuffixEn = attempt > 0 && maxAttempts > 0 && !succeeded ? ` · attempt ${attempt}/${maxAttempts}` : ''
  const tone: GcashProgressTone = succeeded ? 'success' : failed ? 'error' : cancelled ? 'warning' : queued && !hasStarted ? 'neutral' : 'active'
  const stageResults = {} as Record<GcashProgressStage, { state: string }>
  GCASH_PROGRESS_STAGES.forEach((stage) => {
    const state = stageStates[stage]
    stageResults[stage] = { state: state === 'success' ? 'completed' : state }
  })

  return {
    currentStage,
    progress: succeeded || failed || cancelled ? 100 : queued && !hasStarted ? 0 : STAGE_PROGRESS[currentStage],
    tone,
    labelZh: `${label.zh}${attemptSuffixZh}`,
    labelEn: `${label.en}${attemptSuffixEn}`,
    stageStates,
    stageResults,
    attempt,
    maxAttempts,
    url,
  }
}
