/* eslint-disable @typescript-eslint/no-explicit-any */

export const GCASH_PROGRESS_STAGES = [
  'gcash_account_setup',
  'gcash_preflight',
  'gcash_browser_login',
  'gcash_checkout',
  'gcash_promotion',
  'gcash_billing',
  'gcash_action',
  'gcash_qr',
  'gcash_saving',
  'gcash_browser_open',
  'gcash_qr_captured',
  'gcash_payment_wait',
  'gcash_session_refresh',
  'gcash_plus_verify',
  'gcash_browser_done',
  'gcash_codex_followup',
  'gcash_complete',
] as const

export type GcashProgressStage = (typeof GCASH_PROGRESS_STAGES)[number]
export type GcashStageState = 'success' | 'active' | 'error' | 'warning' | 'waiting' | 'skipped'
export type GcashProgressTone = 'success' | 'active' | 'error' | 'warning' | 'neutral'
export type GcashCodexStatus = 'not_run' | 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted' | 'skipped' | 'deactivated'

export const GCASH_STAGE_META: Record<string, { zh: string; en: string; timingKeys: string[] }> = {
  gcash_account_setup: { zh: '账号准备', en: 'Account setup', timingKeys: ['preparing', 'registering', 'credential_ready', 'parse_credentials', 'select_accounts'] },
  gcash_preflight: { zh: 'AT、代理与预检', en: 'AT, proxy and preflight', timingKeys: ['gcash_subscription_check', 'gcash_eligibility', 'gcash_eligibility_confirm', 'preflight', 'retrying'] },
  gcash_checkout: { zh: '创建 PH Checkout', en: 'Create PH checkout', timingKeys: ['gcash_checkout'] },
  gcash_promotion: { zh: '提交 Promotion', en: 'Submit promotion', timingKeys: ['gcash_promo'] },
  gcash_billing: { zh: '填写菲律宾资料', en: 'Fill PH billing', timingKeys: ['gcash_billing'] },
  gcash_action: { zh: '提交 GCash', en: 'Submit GCash', timingKeys: ['gcash_action'] },
  gcash_qr: { zh: '提取扫码链接', en: 'Extract QR link', timingKeys: ['gcash_qr'] },
  gcash_saving: { zh: '保存提链结果', en: 'Save link result', timingKeys: ['gcash_done', 'saving'] },
  gcash_browser_login: { zh: 'Roxy 登录账号', en: 'Roxy account login', timingKeys: ['gcash_browser_login', 'gcash_proxy_exit_retry', 'gcash_browser_authenticated', 'gcash_login_ready'] },
  gcash_browser_open: { zh: '登录态打开链接', en: 'Open signed-in link', timingKeys: ['gcash_browser_open'] },
  gcash_qr_captured: { zh: '保存完整二维码', en: 'Save complete QR image', timingKeys: ['gcash_qr_captured'] },
  gcash_payment_wait: { zh: '等待扫码到账', en: 'Wait for QR payment', timingKeys: ['gcash_payment_wait'] },
  gcash_session_refresh: { zh: '读取新会话', en: 'Read refreshed session', timingKeys: ['gcash_session_refresh'] },
  gcash_plus_verify: { zh: '新 AT 验证 Plus', en: 'Verify Plus with new AT', timingKeys: ['gcash_plus_verify'] },
  gcash_browser_done: { zh: '保存新 AT', en: 'Save refreshed AT', timingKeys: ['gcash_browser_done'] },
  gcash_complete: { zh: '完成', en: 'Complete', timingKeys: ['completed'] },
}

GCASH_STAGE_META.gcash_codex_followup = { zh: 'Codex 补跑接码', en: 'Codex OAuth and SMS', timingKeys: ['codex_followup'] }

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
  codexStatus: GcashCodexStatus
  codexEnabled: boolean
}

const STAGE_PROGRESS: Record<GcashProgressStage, number> = {
  gcash_account_setup: 8,
  gcash_preflight: 18,
  gcash_browser_login: 27,
  gcash_checkout: 39,
  gcash_promotion: 49,
  gcash_billing: 59,
  gcash_action: 69,
  gcash_qr: 78,
  gcash_saving: 82,
  gcash_browser_open: 87,
  gcash_qr_captured: 90,
  gcash_payment_wait: 94,
  gcash_session_refresh: 97,
  gcash_plus_verify: 98,
  gcash_browser_done: 99,
  gcash_codex_followup: 99,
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
  if (['gcash_subscription_check', 'subscription_check', 'gcash_eligibility', 'gcash_eligibility_confirm', 'preflight', 'retrying'].includes(raw)) return 'gcash_preflight'
  if (raw === 'gcash_checkout') return 'gcash_checkout'
  if (['gcash_promo', 'gcash_promotion'].includes(raw)) return 'gcash_promotion'
  if (raw === 'gcash_billing') return 'gcash_billing'
  if (raw === 'gcash_action' || (terminal && ['extracting', 'extract'].includes(raw))) return 'gcash_action'
  if (raw === 'gcash_qr') return 'gcash_qr'
  if (['extracting', 'extract'].includes(raw)) return 'gcash_preflight'
  if (['gcash_done', 'saving', 'persisted'].includes(raw)) return 'gcash_saving'
  if (['gcash_browser_login', 'gcash_proxy_exit_retry', 'gcash_browser_authenticated', 'gcash_login_ready'].includes(raw)) return 'gcash_browser_login'
  if (raw === 'gcash_browser_open') return 'gcash_browser_open'
  if (raw === 'gcash_qr_captured') return 'gcash_qr_captured'
  if (raw === 'gcash_payment_wait') return 'gcash_payment_wait'
  if (raw === 'gcash_session_refresh') return 'gcash_session_refresh'
  if (raw === 'gcash_plus_verify') return 'gcash_plus_verify'
  if (raw === 'gcash_browser_done') return 'gcash_browser_done'
  if (raw === 'codex_followup' || raw === 'codex_oauth' || raw === 'gcash_codex_followup') return 'gcash_codex_followup'
  if (['completed', 'complete', 'done'].includes(raw)) return 'gcash_complete'
  return 'gcash_account_setup'
}

function labelFor(stage: GcashProgressStage, state: 'active' | 'failed' | 'cancelled' | 'complete', retrying: boolean, manualLinkComplete = false) {
  if (state === 'complete' && manualLinkComplete) return { zh: 'GCash 链接和二维码已生成', en: 'GCash link and QR code generated' }
  if (state === 'complete') return { zh: 'GCash 到账并确认 Plus', en: 'GCash payment and Plus confirmed' }
  if (state === 'cancelled') return { zh: 'GCash 提链已停止', en: 'GCash link stopped' }
  if (retrying && state === 'active') return { zh: '更换代理重试完整链路', en: 'Retrying full flow with new proxies' }
  const labels: Record<string, [string, string]> = {
    gcash_account_setup: ['账号准备', 'Account setup'],
    gcash_preflight: ['选择代理与运行预检', 'Selecting proxies and running preflight'],
    gcash_checkout: ['创建 PH/PHP Checkout', 'Creating PH/PHP checkout'],
    gcash_promotion: ['提交 Promotion 优惠', 'Submitting promotion'],
    gcash_billing: ['填写菲律宾账单资料', 'Filling Philippines billing details'],
    gcash_action: ['选择并提交 GCash 支付方式', 'Selecting and submitting GCash'],
    gcash_qr: ['提取 GCash 扫码链接', 'Extracting GCash QR link'],
    gcash_saving: ['保存 GCash 扫码链接', 'Saving GCash QR link'],
    gcash_browser_login: ['使用 Roxy 登录当前账号', 'Signing in to the current account with Roxy'],
    gcash_browser_open: ['在登录浏览器打开 GCash 链接', 'Opening the GCash link in the signed-in browser'],
    gcash_qr_captured: ['保存完整 GCash 二维码', 'Saving the complete GCash QR image'],
    gcash_payment_wait: ['每 10 秒检测旧 AT，等待到账', 'Checking the old AT every 10 seconds while waiting for payment'],
    gcash_session_refresh: ['从登录浏览器读取新会话', 'Reading the refreshed session from the signed-in browser'],
    gcash_plus_verify: ['使用新 AT 验证 Plus', 'Verifying Plus with the refreshed AT'],
    gcash_browser_done: ['保存新 AT 和 Session', 'Saving the refreshed AT and session'],
    gcash_complete: ['GCash 到账并确认 Plus', 'GCash payment and Plus confirmed'],
  }
  if (stage === 'gcash_codex_followup') return { zh: 'Codex 补跑接码', en: 'Running Codex OAuth and receiving the SMS code' }
  const pair = labels[stage]
  return state === 'failed'
    ? { zh: `${pair[0]}失败`, en: `${pair[1]} failed` }
    : { zh: pair[0], en: pair[1] }
}

function codexStatusOf(result: any, codex: any): GcashCodexStatus {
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
  const actionable = ['queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted', 'deactivated']
  if (actionable.includes(live)) return live as GcashCodexStatus
  if (actionable.includes(persisted)) return persisted as GcashCodexStatus
  if (followup.queued) return 'queued'
  if (normalized(followup.reason) === 'source_completed') return 'succeeded'
  if (normalized(followup.reason) === 'queue_failed') return 'failed'
  if (['disabled', 'account_missing'].includes(normalized(followup.reason))) return 'skipped'
  return 'not_run'
}

export function buildGcashProgress(item: any, options: { codexEnabled?: boolean; codex?: any } = {}): GcashProgressModel {
  const result = resultOf(item)
  const evidence = result.gcash_progress && typeof result.gcash_progress === 'object' ? result.gcash_progress : {}
  const rawStatus = normalized(item?.status || item?.result_status)
  const url = linkOf(item, result)
  const payment = result.payment && typeof result.payment === 'object' ? result.payment : {}
  const qrImage = result.gcash_qr_image && typeof result.gcash_qr_image === 'object' ? result.gcash_qr_image : {}
  const browserDone = ['gcash_browser_done', 'codex_followup'].includes(normalized(result.last_stage || item?.stage))
  const manualLinkComplete = rawStatus === 'succeeded'
    && normalized(result.last_stage) === 'gcash_done'
    && normalized(qrImage.source) === 'link'
    && Boolean(qrImage.available && url)
  const primarySucceeded = manualLinkComplete || (rawStatus === 'succeeded' && browserDone && payment.plus_confirmed === true)
  const codexStatus = codexStatusOf(result, options.codex)
  const followup = result.codex_followup && typeof result.codex_followup === 'object' ? result.codex_followup : {}
  const codexHasActivity = !['not_run', 'skipped'].includes(codexStatus)
  const codexEnabled = !manualLinkComplete && (codexHasActivity || codexStatus === 'succeeded' || Boolean(options.codexEnabled) || Boolean(followup.queued || followup.task_id))
  const codexComplete = ['succeeded', 'skipped'].includes(codexStatus)
  const succeeded = primarySucceeded && (!codexEnabled || codexComplete)
  const failed = ['failed', 'interrupted', 'banned'].includes(rawStatus) && !primarySucceeded
  const cancelled = rawStatus === 'cancelled' && !primarySucceeded
  const codexFailed = primarySucceeded && ['failed', 'interrupted', 'deactivated'].includes(codexStatus)
  const codexCancelled = primarySucceeded && ['cancelled'].includes(codexStatus)
  const ineligible = normalized(item?.error_code) === 'gcash_ineligible'
  const bridgeTask = result.bridge_error?.task && typeof result.bridge_error.task === 'object' ? result.bridge_error.task : {}
  const subscriptionCheck = result.gcash_subscription_check && typeof result.gcash_subscription_check === 'object' ? result.gcash_subscription_check : {}
  const terminalStage = result.failed_stage || evidence.stage || result.last_stage
  const rawStage = normalized(item?.stage) === 'completed' ? terminalStage || item?.stage : evidence.stage || item?.stage || terminalStage
  const retrying = normalized(rawStage) === 'retrying'
  const confirmingEligibility = normalized(rawStage) === 'gcash_eligibility_confirm'
  const primaryStage = normalizeGcashStage(rawStage, failed || cancelled)
  const codexPending = primarySucceeded && codexEnabled && !codexComplete
  const currentStage = succeeded ? 'gcash_complete' : codexPending ? 'gcash_codex_followup' : primaryStage
  const maxAttempts = Math.max(0, Number(evidence.max_attempts || subscriptionCheck.max_attempts || result.max_attempts || bridgeTask.attempts || 0))
  const attempt = Math.max(0, Number(evidence.attempt || subscriptionCheck.attempt_count || result.attempt || (failed ? maxAttempts : 0)))
  const hasStarted = Boolean(item?.started_at) || !['', 'pending'].includes(rawStatus)
  const queued = !hasStarted || ['pending', 'queued', 'claimed'].includes(rawStatus)
  const currentIndex = GCASH_PROGRESS_STAGES.indexOf(currentStage)
  const stageStates = {} as Record<GcashProgressStage, GcashStageState>

  GCASH_PROGRESS_STAGES.forEach((stage, index) => {
    if (succeeded) stageStates[stage] = 'success'
    else if (failed || cancelled || codexFailed || codexCancelled) {
      if (index < currentIndex) stageStates[stage] = 'success'
      else if (index === currentIndex) stageStates[stage] = (failed || codexFailed) ? 'error' : 'warning'
      else stageStates[stage] = 'skipped'
    } else if (queued && !hasStarted) stageStates[stage] = 'waiting'
    else if (index < currentIndex) stageStates[stage] = 'success'
    else if (index === currentIndex) stageStates[stage] = 'active'
    else stageStates[stage] = 'waiting'
  })
  if (manualLinkComplete) {
    const completedStages = new Set<GcashProgressStage>([
      'gcash_account_setup',
      'gcash_preflight',
      'gcash_checkout',
      'gcash_promotion',
      'gcash_billing',
      'gcash_action',
      'gcash_qr',
      'gcash_saving',
      'gcash_complete',
    ])
    GCASH_PROGRESS_STAGES.forEach((stage) => {
      stageStates[stage] = completedStages.has(stage) ? 'success' : 'skipped'
    })
  }

  const codexStageState: GcashStageState = !codexEnabled || (primarySucceeded && codexStatus === 'skipped')
    ? 'skipped'
    : codexStatus === 'succeeded' ? 'success'
      : ['failed', 'deactivated'].includes(codexStatus) ? 'error'
        : ['cancelled', 'interrupted'].includes(codexStatus) ? 'warning'
          : primarySucceeded ? 'active' : 'waiting'
  stageStates.gcash_codex_followup = codexStageState
  if (primarySucceeded && !succeeded) stageStates.gcash_complete = 'waiting'
  if (succeeded) stageStates.gcash_complete = 'success'

  const terminalState = succeeded ? 'complete' : (failed || codexFailed) ? 'failed' : (cancelled || codexCancelled) ? 'cancelled' : 'active'
  const label = ineligible
    ? { zh: 'GCash 无资格，已跳过提链', en: 'GCash ineligible, link extraction skipped' }
    : confirmingEligibility
      ? { zh: '首次无资格，正在二次确认', en: 'First check was ineligible, confirming again' }
    : queued && !hasStarted
    ? { zh: '等待运行', en: 'Waiting to run' }
    : labelFor(currentStage, terminalState, retrying, manualLinkComplete)
  const attemptSuffixZh = attempt > 0 && maxAttempts > 0 && !succeeded ? ` · 第 ${attempt}/${maxAttempts} 次` : ''
  const attemptSuffixEn = attempt > 0 && maxAttempts > 0 && !succeeded ? ` · attempt ${attempt}/${maxAttempts}` : ''
  const tone: GcashProgressTone = succeeded ? 'success' : codexFailed ? 'error' : codexCancelled ? 'warning' : failed ? 'error' : cancelled ? 'warning' : queued && !hasStarted ? 'neutral' : 'active'
  const stageResults = {} as Record<GcashProgressStage, { state: string }>
  GCASH_PROGRESS_STAGES.forEach((stage) => {
    const state = stageStates[stage]
    stageResults[stage] = { state: state === 'success' ? 'completed' : state }
  })

  return {
    currentStage,
    progress: succeeded || failed || cancelled || codexFailed || codexCancelled ? 100 : queued && !hasStarted ? 0 : STAGE_PROGRESS[currentStage],
    tone,
    labelZh: `${label.zh}${attemptSuffixZh}`,
    labelEn: `${label.en}${attemptSuffixEn}`,
    stageStates,
    stageResults,
    attempt,
    maxAttempts,
    url,
    codexStatus,
    codexEnabled,
  }
}
