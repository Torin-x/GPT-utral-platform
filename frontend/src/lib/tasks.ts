import { translate, type Language } from '@/lib/i18n'

export const TASK_STATUS_VARIANTS: Record<string, any> = {
  pending: 'secondary',
  claimed: 'secondary',
  running: 'default',
  succeeded: 'success',
  failed: 'danger',
  interrupted: 'warning',
  cancel_requested: 'warning',
  cancelled: 'warning',
}

export const TERMINAL_TASK_STATUSES = new Set([
  'succeeded',
  'failed',
  'interrupted',
  'cancelled',
])

export const ACTIVE_CANCELLABLE_TASK_STATUSES = new Set([
  'pending',
  'claimed',
  'running',
])

export function isTerminalTaskStatus(status: string) {
  return TERMINAL_TASK_STATUSES.has(status)
}

export function isCancellableTaskStatus(status: string) {
  return ACTIVE_CANCELLABLE_TASK_STATUSES.has(status)
}

export function getTaskCurrentEmails(task: unknown): string[] {
  const record = task && typeof task === 'object' ? task as Record<string, unknown> : {}
  const result = record.result && typeof record.result === 'object'
    ? record.result as Record<string, unknown>
    : {}
  const entries = Array.isArray(record.current_emails)
    ? record.current_emails
    : Array.isArray(result.current_emails)
      ? result.current_emails
      : []
  const emails = entries
    .map(item => item && typeof item === 'object'
      ? String((item as Record<string, unknown>).email || '').trim()
      : '')
    .filter(Boolean)
  const fallback = String(record.current_email || result.current_email || '').trim()
  if (fallback) emails.unshift(fallback)
  return Array.from(new Set(emails))
}

export function getTaskStatusText(status: string, language?: Language) {
  switch (status) {
    case 'succeeded':
      return translate('taskStatus.succeeded', language)
    case 'failed':
      return translate('taskStatus.failed', language)
    case 'interrupted':
      return translate('taskStatus.interrupted', language)
    case 'cancelled':
      return translate('taskStatus.cancelled', language)
    case 'cancel_requested':
      return translate('taskStatus.cancel_requested', language)
    case 'running':
      return translate('taskStatus.running', language)
    case 'claimed':
      return translate('taskStatus.claimed', language)
    case 'pending':
      return translate('taskStatus.pending', language)
    default:
      return status
  }
}
