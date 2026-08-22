/* eslint-disable @typescript-eslint/no-explicit-any */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import {
  AlertCircle,
  ArrowDown,
  ArrowUp,
  Archive,
  CheckCircle2,
  ChevronsUpDown,
  ChevronLeft,
  ChevronRight,
  Clipboard,
  Clock3,
  Copy,
  Download,
  Ellipsis,
  FileJson2,
  FileKey2,
  FileUp,
  Filter,
  Inbox,
  ListFilter,
  Loader2,
  Mail,
  MailPlus,
  RefreshCw,
  RotateCcw,
  ScanSearch,
  Search,
  Settings2,
  ShieldCheck,
  Trash2,
  Upload,
  Users,
  X,
  XCircle,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import {
  EMPTY_ACCOUNT_FILTER_OPTIONS,
  accountFilterLabel,
  normalizeAccountFilterOptions,
  type AccountFilterOptions,
} from '@/lib/account-filter-options'
import { useI18n } from '@/lib/i18n-context'
import { MAX_CODEX_OAUTH_CONCURRENCY } from '@/lib/task-limits'
import { apiDownload, apiFetch, cn, triggerBrowserDownload } from '@/lib/utils'

export type AccountToolMode = 'filter' | 'import' | 'codex'

type BadgeVariant = 'default' | 'success' | 'warning' | 'danger' | 'secondary'
type AccountSortBy =
  | 'id'
  | 'created_at'
  | 'recent_plus'
  | 'plan'
  | 'validity_status'
  | 'subscription_checked_at'
  | 'codex_exported_at'
  | 'updated_at'
type AccountSortOrder = 'asc' | 'desc'
type AccountFilters = {
  search: string
  plan: string
  validity: string
  subscriptionStatus: string
  oaiChainStatus: string
  codexStatus: string
  sortBy: AccountSortBy
  sortOrder: AccountSortOrder
}
type ActivityItem = {
  id: number
  level: BadgeVariant
  message: string
  time: string
  details?: string[]
}
type SubscriptionScanState = {
  running: boolean
  completed: number
  total: number
  success: number
  failed: number
  unauthorized: number
  plans: { free: number; plus: number; team: number }
  currentEmail: string
  bannedEmails: string[]
}
type SessionRefreshScanState = {
  running: boolean
  completed: number
  total: number
  succeeded: number
  failed: number
  subscriptionSucceeded: number
  subscriptionFailed: number
  plans: { free: number; plus: number; team: number }
  currentEmail: string
}
type MailStatus = 'all' | 'available' | 'used' | 'failed' | 'disabled'
type MailPoolSource = 'all' | 'outlook' | 'generic_api' | 'icloud'
type CodexExportStatus = 'all' | 'exported' | 'unexported'

const PAGE_SIZE = 100
const ACCOUNT_SORT_STORAGE_KEY = 'account-tools-sort'
const LEGACY_ACCOUNT_SORT_STORAGE_KEY = 'account-tools-sort-by'
const SESSION_REFRESH_STORAGE_KEY = 'account-tools-session-refresh-tasks'

function mailboxItemKey(item: any): string {
  return `${String(item?.source || '')}:${String(item?.id || '')}:${String(item?.email || '').toLowerCase()}`
}

const EMPTY_FILTERS: AccountFilters = {
  search: '',
  plan: '',
  validity: '',
  subscriptionStatus: '',
  oaiChainStatus: '',
  codexStatus: '',
  sortBy: 'id',
  sortOrder: 'desc',
}

function savedAccountSort(): Pick<AccountFilters, 'sortBy' | 'sortOrder'> {
  const knownSorts = new Set<AccountSortBy>([
    'id',
    'created_at',
    'recent_plus',
    'plan',
    'validity_status',
    'subscription_checked_at',
    'codex_exported_at',
    'updated_at',
  ])
  try {
    const stored = JSON.parse(localStorage.getItem(ACCOUNT_SORT_STORAGE_KEY) || '')
    if (stored && knownSorts.has(stored.sortBy) && (stored.sortOrder === 'asc' || stored.sortOrder === 'desc')) {
      return { sortBy: stored.sortBy, sortOrder: stored.sortOrder }
    }
  } catch {
    // Fall through to the legacy value/default below.
  }
  const legacy = localStorage.getItem(LEGACY_ACCOUNT_SORT_STORAGE_KEY)
  if (legacy === 'created_at') return { sortBy: 'id', sortOrder: 'desc' }
  return { sortBy: 'id', sortOrder: 'desc' }
}

const CODEX_STATUS_OPTIONS = [
  { value: 'succeeded', zh: '补跑成功', en: 'Succeeded', variant: 'success' as const, summaryKey: 'codex_succeeded' },
  { value: 'failed', zh: '补跑失败', en: 'Failed', variant: 'danger' as const, summaryKey: 'codex_failed' },
  { value: 'running', zh: '补跑中', en: 'Running', variant: 'default' as const, summaryKey: 'codex_running' },
  { value: 'queued', zh: '等待补跑', en: 'Queued', variant: 'warning' as const, summaryKey: 'codex_queued' },
  { value: 'not_run', zh: '未补跑', en: 'Not run', variant: 'secondary' as const, summaryKey: 'codex_not_run' },
  { value: 'cancelled', zh: '已取消', en: 'Cancelled', variant: 'secondary' as const, summaryKey: 'codex_cancelled' },
  { value: 'interrupted', zh: '已中断', en: 'Interrupted', variant: 'warning' as const, summaryKey: 'codex_interrupted' },
  { value: 'skipped', zh: '已跳过', en: 'Skipped', variant: 'secondary' as const, summaryKey: 'codex_skipped' },
  { value: 'deactivated', zh: '账号已废', en: 'Deactivated', variant: 'danger' as const, summaryKey: 'codex_deactivated' },
]

const OAI_CHAIN_STATUS_OPTIONS = [
  { value: 'oaics', zh: 'OAI 链', en: 'OAI chain', variant: 'success' as const, summaryKey: 'oai_oaics' },
  { value: 'cs', zh: 'CS 链', en: 'CS chain', variant: 'default' as const, summaryKey: 'oai_cs' },
  { value: 'error', zh: '检测异常', en: 'Audit error', variant: 'danger' as const, summaryKey: 'oai_error' },
  { value: 'unverified', zh: '未检测', en: 'Not audited', variant: 'secondary' as const, summaryKey: 'oai_unverified' },
]

const MODE_META = {
  filter: {
    icon: ListFilter,
    titleZh: '账号筛选',
    titleEn: 'Account filters',
    descriptionZh: '独立查看套餐、AT 有效性、订阅验证和 Codex 补跑状态。',
    descriptionEn: 'Review plan, AT validity, subscription verification, and Codex follow-up state in one directory.',
  },
  import: {
    icon: MailPlus,
    titleZh: '邮箱导入',
    titleEn: 'Mailbox import',
    descriptionZh: '按原项目格式导入 Outlook 或通用 API 邮箱，可进入未使用邮箱池或直接标记为已注册账号。',
    descriptionEn: 'Import Outlook or generic API mailboxes into the unused pool or directly as registered accounts.',
  },
  codex: {
    icon: Archive,
    titleZh: 'Codex 补跑完成库',
    titleEn: 'Codex completed library',
    descriptionZh: '集中管理补跑成功账号，区分凭证完整度并批量导出 CPA、Sub2API 或 JSON。',
    descriptionEn: 'Manage successful follow-ups, credential completeness, and bulk exports.',
  },
} as const

function text(language: string, zh: string, en: string) {
  return language === 'zh-CN' ? zh : en
}

function normalizeCodexStatus(value: unknown) {
  const raw = String(value || 'not_run').trim().toLowerCase()
  if (raw === 'success') return 'succeeded'
  if (raw === 'retrying') return 'running'
  return raw || 'not_run'
}

function codexMeta(value: unknown) {
  const normalized = normalizeCodexStatus(value)
  return CODEX_STATUS_OPTIONS.find((item) => item.value === normalized) || {
    value: normalized,
    zh: normalized,
    en: normalized,
    variant: 'secondary' as const,
    summaryKey: '',
  }
}

function oaiChainMeta(value: unknown) {
  const normalized = String(value || 'unverified').trim().toLowerCase() || 'unverified'
  return OAI_CHAIN_STATUS_OPTIONS.find((item) => item.value === normalized) || {
    value: normalized,
    zh: normalized,
    en: normalized,
    variant: 'secondary' as const,
    summaryKey: '',
  }
}

function formatTime(value: unknown) {
  if (!value) return '-'
  const date = new Date(String(value))
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString(undefined, {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

function shortId(value: unknown) {
  const normalized = String(value || '')
  if (!normalized) return '-'
  return normalized.length > 18 ? `${normalized.slice(0, 7)}…${normalized.slice(-7)}` : normalized
}

function countValue(value: unknown) {
  const parsed = Number(value || 0)
  return Number.isFinite(parsed) ? parsed : 0
}

function errorMessage(error: unknown) {
  if (!(error instanceof Error)) return String(error)
  try {
    const parsed = JSON.parse(error.message)
    const detail = parsed?.detail
    if (Array.isArray(detail)) {
      const messages = detail
        .map((item: unknown) => {
          if (!item || typeof item !== 'object') return String(item || '')
          const entry = item as { msg?: unknown; message?: unknown }
          return String(entry.msg || entry.message || '')
        })
        .filter(Boolean)
      if (messages.length > 0) return messages.join('; ')
    }
    if (typeof detail === 'string') return detail
    if (typeof parsed?.message === 'string') return parsed.message
    return error.message
  } catch {
    return error.message
  }
}

function sanitizeActivityDetail(value: unknown) {
  return String(value || '')
    .replace(/(https?:\/\/)[^/@\s]+@/gi, '$1***@')
    .replace(/\bBearer\s+[^\s,;]+/gi, 'Bearer ***')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 800)
}

function failedTaskDetails(items: any[], language: string, extraErrors: unknown[] = []) {
  const seen = new Set<string>()
  const details = items
    .filter((item) => item?.ok === false || item?.subscription_verified === false || String(item?.status || '').toLowerCase() === 'failed')
    .map((item) => {
      const account = String(item?.email || (item?.account_id ? `#${item.account_id}` : '') || text(language, '未知账号', 'Unknown account'))
      const subscriptionFailure = item?.subscription_verified === false && item?.ok !== false
      const reason = sanitizeActivityDetail(item?.subscription_error || item?.error || item?.message || item?.subscription_error_code || item?.error_code || item?.error_type || text(language, '未返回失败原因', 'No failure reason returned'))
      const prefix = subscriptionFailure ? text(language, '订阅验证失败：', 'Subscription verification failed: ') : ''
      return `${account}：${prefix}${reason}`
    })
    .filter((detail) => {
      if (seen.has(detail)) return false
      seen.add(detail)
      return true
    })
  if (details.length > 0) return details
  extraErrors.forEach((value) => {
    const reason = sanitizeActivityDetail(value)
    if (!reason || seen.has(reason) || details.some((detail) => detail.includes(reason))) return
    seen.add(reason)
    details.push(`${text(language, '任务', 'Task')}：${reason}`)
  })
  return details
}

function ActionLog({ items, language }: { items: ActivityItem[]; language: string }) {
  return (
    <Card className="p-0">
      <div className="flex items-center justify-between border-b border-[var(--border)] px-5 py-4">
        <div>
          <div className="text-base font-semibold text-[var(--text-primary)]">{text(language, '运行状态与操作记录', 'Status and activity')}</div>
          <div className="mt-1 text-sm text-[var(--text-muted)]">{text(language, '任务提交、导入和导出结果都在这里显示。', 'Task, import, and export results appear here.')}</div>
        </div>
        <Badge variant={items.length ? 'default' : 'secondary'}>{items.length ? text(language, `${items.length} 条记录`, `${items.length} events`) : text(language, '等待操作', 'Idle')}</Badge>
      </div>
      <div className="min-h-24 divide-y divide-[var(--border)]/60">
        {items.length === 0 ? (
          <div className="flex min-h-24 items-center justify-center gap-2 px-5 text-sm text-[var(--text-muted)]">
            <Clock3 className="h-4 w-4" />
            {text(language, '暂无操作记录', 'No activity yet')}
          </div>
        ) : items.slice(0, 6).map((item) => (
          <div key={item.id} className="flex items-start gap-3 px-5 py-3 text-sm">
            {item.level === 'success' ? <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" /> : item.level === 'danger' ? <XCircle className="mt-0.5 h-4 w-4 shrink-0 text-red-500" /> : item.level === 'warning' ? <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" /> : <Clock3 className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent)]" />}
            <div className="min-w-0 flex-1 text-[var(--text-secondary)]">
              <div>{item.message}</div>
              {item.details?.length ? (
                <details className="mt-2 rounded-lg border border-amber-500/20 bg-amber-500/10 px-3 py-2 text-xs text-amber-600 dark:text-amber-400">
                  <summary className="cursor-pointer select-none font-medium">
                    {text(language, `失败明细（${item.details.length}）`, `Failure details (${item.details.length})`)}
                  </summary>
                  <div className="mt-2 max-h-40 space-y-1.5 overflow-auto pr-1 font-mono">
                    {item.details.map((detail, index) => <div key={`${index}-${detail}`} className="break-words">{index + 1}. {detail}</div>)}
                  </div>
                </details>
              ) : null}
            </div>
            <div className="shrink-0 font-mono text-xs text-[var(--text-muted)]">{item.time}</div>
          </div>
        ))}
      </div>
    </Card>
  )
}

function AccountActionMenuItem({ icon, title, description, tone, disabled = false, onSelect }: {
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

function getAccountPrimaryToken(account: any) {
  if (account?.primary_token) return String(account.primary_token)
  const credentials = Array.isArray(account?.credentials) ? account.credentials : []
  const primary = credentials.find((item: any) => item?.scope === 'platform' && item?.is_primary && item?.value)
    || credentials.find((item: any) => item?.scope === 'platform' && item?.credential_type === 'token' && item?.value)
  return String(primary?.value || '')
}

function CodexSettingsDialog({
  value,
  language,
  onClose,
  onSave,
}: {
  value: Record<string, any>
  language: string
  onClose: () => void
  onSave: (value: Record<string, any>) => void
}) {
  const [draft, setDraft] = useState(value)
  return (
    <div className="dialog-backdrop" role="dialog" aria-modal="true" aria-label={text(language, 'Codex 补跑参数', 'Codex follow-up settings')}>
      <div className="dialog-panel dialog-panel-sm">
        <div className="flex items-start justify-between border-b border-[var(--border)] px-5 py-4">
          <div>
            <h2 className="text-lg font-semibold text-[var(--text-primary)]">{text(language, 'Codex 补跑参数', 'Codex follow-up settings')}</h2>
            <p className="mt-1 text-sm text-[var(--text-muted)]">{text(language, '保存后用于账号筛选页和完成库的手动补跑。', 'Saved locally for manual follow-up actions on account tool pages.')}</p>
          </div>
          <button type="button" onClick={onClose} className="rounded-lg p-2 text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"><X className="h-4 w-4" /></button>
        </div>
        <div className="space-y-4 px-5 py-5">
          <label className="block">
            <span className="mb-1.5 block text-sm font-medium text-[var(--text-secondary)]">{text(language, '浏览器模式', 'Browser mode')}</span>
            <select value={String(draft.browser_mode || 'legacy_cloak')} onChange={(event) => setDraft((current) => ({ ...current, browser_mode: event.target.value }))} className="control-surface">
              <option value="legacy_cloak">{text(language, '旧项目原流程（Cloak）', 'Legacy source flow (Cloak)')}</option>
              <option value="camoufox_headed">Camoufox Headed</option>
              <option value="camoufox_headless">Camoufox Headless</option>
              <option value="bitbrowser">BitBrowser</option>
            </select>
          </label>
          {String(draft.browser_mode || 'legacy_cloak') === 'legacy_cloak' && (
            <label className="flex cursor-pointer items-center justify-between gap-4 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-4 py-3">
              <span>
                <span className="block text-sm font-medium text-[var(--text-secondary)]">{text(language, '开启有头模式', 'Enable headed mode')}</span>
                <span className="mt-1 block text-xs leading-5 text-[var(--text-muted)]">{text(language, '显示 Cloak 浏览器窗口，便于观察补跑停留的页面。', 'Show the Cloak browser window so the follow-up flow can be observed.')}</span>
              </span>
              <input
                type="checkbox"
                checked={Boolean(draft.cloak_headed)}
                onChange={(event) => setDraft((current) => ({ ...current, cloak_headed: event.target.checked }))}
                className="checkbox-accent h-4 w-4 shrink-0"
              />
            </label>
          )}
          <label className="block">
            <span className="mb-1.5 block text-sm font-medium text-[var(--text-secondary)]">BitBrowser Profile ID</span>
            <input value={String(draft.bit_profile_id || '')} onChange={(event) => setDraft((current) => ({ ...current, bit_profile_id: event.target.value }))} className="control-surface" placeholder={text(language, '可选，使用 BitBrowser 时填写', 'Optional; used with BitBrowser')} />
          </label>
          <label className="block">
            <span className="mb-1.5 block text-sm font-medium text-[var(--text-secondary)]">{text(language, '补跑并发', 'Follow-up concurrency')}</span>
            <input type="number" min={1} max={MAX_CODEX_OAUTH_CONCURRENCY} value={Math.max(1, Math.min(MAX_CODEX_OAUTH_CONCURRENCY, Number(draft.concurrency || 1)))} onChange={(event) => setDraft((current) => ({ ...current, concurrency: Math.max(1, Math.min(MAX_CODEX_OAUTH_CONCURRENCY, Number(event.target.value || 1))) }))} className="control-surface" />
          </label>
          <div className="rounded-lg border border-[var(--border)] bg-[var(--bg-input)] p-3 text-sm leading-5 text-[var(--text-muted)]">
            {text(language, '接码参数留空时使用全局设置；只有需要为本次补跑覆盖全局值时才填写。', 'Blank SMS fields use global settings. Fill them only to override global values for this follow-up.')}
          </div>
          <div className="grid gap-3 sm:grid-cols-3">
            <label className="block">
              <span className="mb-1.5 block text-sm font-medium text-[var(--text-secondary)]">SMS Provider</span>
              <select value={String(draft.sms_provider || '')} onChange={(event) => setDraft((current) => ({ ...current, sms_provider: event.target.value }))} className="control-surface">
                <option value="">{text(language, '使用全局设置', 'Use global')}</option>
                <option value="herosms">HeroSMS</option>
                <option value="smspool">SMSPool</option>
                <option value="smsbower">SMSBower</option>
              </select>
            </label>
            <label className="block">
              <span className="mb-1.5 block text-sm font-medium text-[var(--text-secondary)]">SMS Service</span>
              <input value={String(draft.sms_service || '')} onChange={(event) => setDraft((current) => ({ ...current, sms_service: event.target.value }))} className="control-surface" placeholder={text(language, '留空跟随全局', 'Use global')} />
            </label>
            <label className="block">
              <span className="mb-1.5 block text-sm font-medium text-[var(--text-secondary)]">SMS Country</span>
              <input value={String(draft.sms_country || '')} onChange={(event) => setDraft((current) => ({ ...current, sms_country: event.target.value }))} className="control-surface" placeholder={text(language, '留空跟随全局', 'Use global')} />
            </label>
          </div>
        </div>
        <div className="flex justify-end gap-2 border-t border-[var(--border)] px-5 py-4">
          <Button type="button" variant="outline" onClick={onClose}>{text(language, '取消', 'Cancel')}</Button>
          <Button type="button" onClick={() => onSave(draft)}>{text(language, '保存并关闭', 'Save and close')}</Button>
        </div>
      </div>
    </div>
  )
}

export default function AccountTools({ mode }: { mode: AccountToolMode }) {
  const { language } = useI18n()
  const meta = MODE_META[mode]
  const HeaderIcon = meta.icon
  const [filters, setFilters] = useState<AccountFilters>(() => {
    const savedSort = savedAccountSort()
    return mode === 'codex'
      ? { ...EMPTY_FILTERS, codexStatus: 'succeeded', ...savedSort }
      : { ...EMPTY_FILTERS, ...savedSort }
  })
  const [page, setPage] = useState(1)
  const [items, setItems] = useState<any[]>([])
  const [total, setTotal] = useState(0)
  const [summary, setSummary] = useState<Record<string, number>>({})
  const [filterOptions, setFilterOptions] = useState<AccountFilterOptions>(EMPTY_ACCOUNT_FILTER_OPTIONS)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [readiness, setReadiness] = useState<'all' | 'exportable' | 'incomplete'>('all')
  const [codexExportStatus, setCodexExportStatus] = useState<CodexExportStatus>('all')
  const [activity, setActivity] = useState<ActivityItem[]>([])
  const [busyAction, setBusyAction] = useState('')
  const [subscriptionCheckCount, setSubscriptionCheckCount] = useState(50)
  const [subscriptionScan, setSubscriptionScan] = useState<SubscriptionScanState | null>(null)
  const [sessionRefreshScan, setSessionRefreshScan] = useState<SessionRefreshScanState | null>(null)
  const [refreshingSessionIds, setRefreshingSessionIds] = useState<Set<string>>(() => new Set())
  const [subscriptionResults, setSubscriptionResults] = useState<Record<string, Record<string, any>>>({})
  const [exportFormat, setExportFormat] = useState<'cpa' | 'sub2api' | 'json'>('cpa')
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [codexSettings, setCodexSettings] = useState<Record<string, any>>(() => {
    try {
      return JSON.parse(localStorage.getItem('account-tools-codex-settings') || '')
    } catch {
      return { browser_mode: 'legacy_cloak', cloak_headed: false, bit_profile_id: '', concurrency: 1 }
    }
  })

  useEffect(() => {
    if (mode === 'import') return
    apiFetch('/config')
      .then((response) => {
        setCodexSettings((current) => ({
          ...current,
          concurrency: Math.max(1, Math.min(MAX_CODEX_OAUTH_CONCURRENCY, Number(response?.codex_oauth_concurrency || current.concurrency || 1))),
        }))
      })
      .catch(() => {})
  }, [mode])

  const [mailSource, setMailSource] = useState<'outlook' | 'generic_api' | 'icloud'>(() => {
    const saved = localStorage.getItem('account-tools-mail-source')
    return saved === 'generic_api' || saved === 'icloud' ? saved : 'outlook'
  })
  const [mailStatus, setMailStatus] = useState<MailStatus>('available')
  const [mailPoolSource, setMailPoolSource] = useState<MailPoolSource>('all')
  const [bulkMailStatus, setBulkMailStatus] = useState<Exclude<MailStatus, 'all'>>('available')
  const [asRegistered, setAsRegistered] = useState(false)
  const [importText, setImportText] = useState('')
  const [icloudBaseUrl, setIcloudBaseUrl] = useState('http://47.77.231.76')
  const [importResult, setImportResult] = useState<Record<string, any> | null>(null)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const loadRequestRef = useRef(0)
  const codexStatusById = useRef(new Map<string, string>())
  const exportableById = useRef(new Map<string, boolean>())
  const subscriptionMonitorTaskRef = useRef('')
  const sessionMonitorTaskIdsRef = useRef<Set<string>>(new Set())
  const sessionMonitorRunningRef = useRef(false)
  const requestPage = mode === 'codex' ? 1 : page

  useEffect(() => {
    setFilters((current) => mode === 'codex'
      ? { ...EMPTY_FILTERS, codexStatus: 'succeeded', sortBy: current.sortBy, sortOrder: current.sortOrder }
      : { ...EMPTY_FILTERS, sortBy: current.sortBy, sortOrder: current.sortOrder })
    setReadiness('all')
    setCodexExportStatus('all')
    setMailStatus('available')
    setMailPoolSource('all')
    setPage(1)
    setSelected(new Set())
    setSessionRefreshScan(null)
    setSubscriptionResults({})
    setLoadError('')
  }, [mode])

  const addActivity = useCallback((message: string, level: BadgeVariant = 'default', details: string[] = []) => {
    const id = Date.now() + Math.random()
    setActivity((current) => [{
      id,
      level,
      message,
      time: new Date().toLocaleTimeString(undefined, { hour12: false }),
      details,
    }, ...current].slice(0, 20))
    return id
  }, [])

  const updateActivity = useCallback((id: number, message: string, level: BadgeVariant = 'default', details: string[] = []) => {
    setActivity((current) => current.map((item) => item.id === id ? {
      ...item,
      level,
      message,
      time: new Date().toLocaleTimeString(undefined, { hour12: false }),
      details,
    } : item))
  }, [])

  const loadAccounts = useCallback(async (options?: { quiet?: boolean }) => {
    const requestId = ++loadRequestRef.current
    if (!options?.quiet) setLoading(true)
    setLoadError('')
    try {
      if (mode === 'import') {
        const params = new URLSearchParams({
          source: mailPoolSource,
          status_filter: mailStatus === 'all' ? '' : mailStatus,
          limit: '5000',
        })
        const response = await apiFetch(`/account-tools/email-pool?${params}`)
        const nextItems = Array.isArray(response?.items) ? response.items : []
        if (requestId !== loadRequestRef.current) return
        setItems(nextItems)
        setTotal(countValue(response?.total ?? nextItems.length))
        setSummary(response?.summary && typeof response.summary === 'object' ? response.summary : {})
        return
      }
      const params = new URLSearchParams({
        page: String(requestPage),
        page_size: String(mode === 'codex' ? 200 : PAGE_SIZE),
        platform: 'chatgpt',
      })
      if (!options?.quiet) params.set('include_filter_options', 'true')
      if (filters.search.trim()) params.set('search', filters.search.trim())
      if (filters.plan) params.set('plan', filters.plan)
      if (filters.validity) params.set('validity_status', filters.validity)
      if (filters.subscriptionStatus) params.set('subscription_status', filters.subscriptionStatus)
      if (filters.oaiChainStatus) params.set('oai_chain_status', filters.oaiChainStatus)
      if (filters.codexStatus) params.set('codex_status', filters.codexStatus)
      params.set('sort_by', filters.sortBy)
      params.set('sort_order', filters.sortOrder)
      if (codexExportStatus !== 'all') params.set('codex_export_status', codexExportStatus)
      const response = await apiFetch(`/workbenches/accounts?${params}`)
      params.delete('include_filter_options')
      let nextItems = Array.isArray(response?.items) ? response.items : Array.isArray(response) ? response : []
      const responseTotal = countValue(response?.total ?? nextItems.length)
      if (mode === 'codex' && nextItems.length < responseTotal) {
        const collected = [...nextItems]
        let sourcePage = 2
        while (collected.length < responseTotal) {
          params.set('page', String(sourcePage))
          const nextPage = await apiFetch(`/workbenches/accounts?${params}`)
          const pageItems = Array.isArray(nextPage?.items) ? nextPage.items : []
          if (pageItems.length === 0) break
          collected.push(...pageItems)
          sourcePage += 1
        }
        nextItems = collected
      }
      if (requestId !== loadRequestRef.current) return
      nextItems.forEach((item: any) => {
        const id = String(item?.id || '')
        if (!id) return
        codexStatusById.current.set(id, normalizeCodexStatus(item?.latest_codex?.status))
        exportableById.current.set(id, Boolean(item?.latest_codex?.exportable))
      })
      setItems(nextItems)
      setTotal(responseTotal)
      setSummary(response?.summary && typeof response.summary === 'object' ? response.summary : {})
      if (response?.filter_options) {
        setFilterOptions(normalizeAccountFilterOptions(response.filter_options))
      }
    } catch (error) {
      if (requestId !== loadRequestRef.current) return
      const message = errorMessage(error)
      setLoadError(message)
      setItems([])
    } finally {
      if (requestId === loadRequestRef.current) setLoading(false)
    }
  }, [codexExportStatus, filters, mailPoolSource, mailStatus, mode, requestPage])

  useEffect(() => {
    const timer = window.setTimeout(() => loadAccounts(), 220)
    return () => {
      window.clearTimeout(timer)
      loadRequestRef.current += 1
    }
  }, [loadAccounts])

  const hasActiveCodex = items.some((item) => ['queued', 'running'].includes(normalizeCodexStatus(item?.latest_codex?.status)))

  useEffect(() => {
    if (mode === 'import' || !hasActiveCodex) return undefined
    const timer = window.setInterval(() => {
      void loadAccounts({ quiet: true })
    }, 2500)
    return () => window.clearInterval(timer)
  }, [hasActiveCodex, loadAccounts, mode])

  const updateFilter = <K extends keyof AccountFilters>(key: K, value: AccountFilters[K]) => {
    setPage(1)
    setFilters((current) => {
      const next = { ...current, [key]: value }
      if (key === 'sortBy' || key === 'sortOrder') {
        localStorage.setItem(ACCOUNT_SORT_STORAGE_KEY, JSON.stringify({
          sortBy: next.sortBy,
          sortOrder: next.sortOrder,
        }))
      }
      return next
    })
  }

  const toggleAccountSort = (sortBy: AccountSortBy) => {
    setPage(1)
    setFilters((current) => {
      const sortOrder: AccountSortOrder = current.sortBy === sortBy
        ? current.sortOrder === 'desc' ? 'asc' : 'desc'
        : 'desc'
      const next = { ...current, sortBy, sortOrder }
      localStorage.setItem(ACCOUNT_SORT_STORAGE_KEY, JSON.stringify({ sortBy, sortOrder }))
      return next
    })
  }

  const setSortPreset = (sortBy: AccountSortBy) => {
    const normalizedSortBy = (sortBy || 'id') as AccountSortBy
    setPage(1)
    setFilters((current) => {
      const next = { ...current, sortBy: normalizedSortBy, sortOrder: 'desc' as AccountSortOrder }
      localStorage.setItem(ACCOUNT_SORT_STORAGE_KEY, JSON.stringify({ sortBy: normalizedSortBy, sortOrder: next.sortOrder }))
      return next
    })
  }

  const displayItems = useMemo(() => items.filter((item) => {
    if (mode === 'import') {
      const query = filters.search.trim().toLowerCase()
      return !query || String(item?.email || '').toLowerCase().includes(query)
    }
    if (readiness === 'all') return true
    const ready = Boolean(item?.latest_codex?.exportable)
    return readiness === 'exportable' ? ready : normalizeCodexStatus(item?.latest_codex?.status) === 'succeeded' && !ready
  }), [filters.search, items, mode, readiness])

  const directoryItems = useMemo(() => mode === 'codex' || mode === 'import'
    ? displayItems.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE)
    : displayItems, [displayItems, mode, page])

  const visibleIds = useMemo(
    () => directoryItems.map((item) => mode === 'import' ? mailboxItemKey(item) : String(item.id)),
    [directoryItems, mode],
  )
  const allVisibleSelected = visibleIds.length > 0 && visibleIds.every((id) => selected.has(id))
  const visibleSelectedCount = visibleIds.filter((id) => selected.has(id)).length
  const selectedFailedIds = Array.from(selected).filter((id) => ['failed', 'cancelled', 'interrupted'].includes(codexStatusById.current.get(id) || '')).map(Number).filter(Number.isFinite)
  const selectedExportableCount = Array.from(selected).filter((id) => codexStatusById.current.get(id) === 'succeeded' && exportableById.current.get(id)).length
  const directoryTotal = mode === 'codex' || mode === 'import' ? displayItems.length : total
  const totalPages = Math.max(1, Math.ceil(directoryTotal / PAGE_SIZE))

  const toggleOne = (id: string) => {
    setSelected((current) => {
      const next = new Set(current)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const toggleVisible = () => {
    setSelected((current) => {
      const next = new Set(current)
      if (allVisibleSelected) visibleIds.forEach((id) => next.delete(id))
      else visibleIds.forEach((id) => next.add(id))
      return next
    })
  }

  const accountIdsForScope = (scope: 'selection' | 'page_prefix' = 'selection') => {
    const requestedCount = Math.max(1, Math.min(Math.trunc(subscriptionCheckCount || 50), 500))
    const visibleAccountIds = visibleIds.map(Number).filter(Number.isFinite)
    return scope === 'page_prefix'
      ? visibleAccountIds.slice(0, requestedCount)
      : (selected.size ? Array.from(selected) : visibleIds).map(Number).filter(Number.isFinite)
  }

  const persistSessionRefreshTasks = (taskIds: string[], total: number, accountIds: Array<string | number>) => {
    let stored: any = {}
    try {
      const parsed = JSON.parse(localStorage.getItem(SESSION_REFRESH_STORAGE_KEY) || '{}')
      stored = Array.isArray(parsed) ? { taskIds: parsed, total: 0, accountIds: [] } : parsed || {}
    } catch {
      stored = {}
    }
    const storedTaskIds = Array.isArray(stored.taskIds) ? stored.taskIds.map(String).filter(Boolean) : []
    const storedAccountIds = Array.isArray(stored.accountIds) ? stored.accountIds.map(String).filter(Boolean) : []
    const nextTaskIds = Array.from(new Set([...storedTaskIds, ...taskIds.map(String).filter(Boolean)]))
    const nextAccountIds = Array.from(new Set([...storedAccountIds, ...accountIds.map(String).filter(Boolean)]))
    const unknownStoredAccounts = Math.max(0, countValue(stored.total) - storedAccountIds.length)
    const nextTotal = Math.max(countValue(total), unknownStoredAccounts + nextAccountIds.length)
    localStorage.setItem(SESSION_REFRESH_STORAGE_KEY, JSON.stringify({ taskIds: nextTaskIds, total: nextTotal, accountIds: nextAccountIds }))
    return { taskIds: nextTaskIds, total: nextTotal }
  }

  const monitorSessionRefreshTasks = async (taskIds: string[], activityId: number, expectedTotal: number, initialResults: any[] = []) => {
    const normalizedTaskIds = Array.from(new Set(taskIds.filter(Boolean)))
    if (!normalizedTaskIds.length) return
    normalizedTaskIds.forEach((taskId) => sessionMonitorTaskIdsRef.current.add(taskId))
    if (sessionMonitorRunningRef.current) return
    sessionMonitorRunningRef.current = true
    try {
      const resultsById = new Map<string, any>()
      initialResults.forEach((item: any, index: number) => {
        const accountId = String(item?.account_id || `initial-${index}`)
        resultsById.set(accountId, item)
      })
      while (true) {
        const polledTaskIds = Array.from(sessionMonitorTaskIdsRef.current)
        const tasks = await Promise.all(polledTaskIds.map(async (taskId) => {
          try { return await apiFetch(`/tasks/${encodeURIComponent(taskId)}`) }
          catch (error) { return { task_id: taskId, terminal: true, status: 'failed', error: errorMessage(error), data: { items: [] } } }
        }))
        tasks.forEach((task: any) => {
          const data = task?.data && typeof task.data === 'object' ? task.data : task?.result?.data && typeof task.result.data === 'object' ? task.result.data : {}
          for (const item of Array.isArray(data.items) ? data.items : []) {
            const accountId = String(item?.account_id || '')
            if (accountId) resultsById.set(accountId, item)
          }
        })
        const resultCount = resultsById.size
        const succeeded = Array.from(resultsById.values()).filter((item) => item?.ok).length
        const failedItems = Array.from(resultsById.values()).filter((item) => item?.ok === false)
        const subscriptionSucceeded = Array.from(resultsById.values()).filter((item) => item?.subscription_verified === true).length
        const subscriptionFailedItems = Array.from(resultsById.values()).filter((item) => item?.subscription_verified === false)
        const subscriptionFailed = subscriptionFailedItems.length
        const plans = {
          free: Array.from(resultsById.values()).filter((item) => item?.subscription_verified === true && String(item?.plan || '').toLowerCase() === 'free').length,
          plus: Array.from(resultsById.values()).filter((item) => item?.subscription_verified === true && String(item?.plan || '').toLowerCase() === 'plus').length,
          team: Array.from(resultsById.values()).filter((item) => item?.subscription_verified === true && String(item?.plan || '').toLowerCase() === 'team').length,
        }
        const taskTotal = tasks.reduce((sum: number, task: any) => sum + countValue(task?.progress_detail?.total), 0)
        const total = Math.max(expectedTotal, taskTotal, resultCount)
        const allPolledTerminal = tasks.every((task: any) => task?.terminal || ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(String(task?.status || '').toLowerCase()))
        const completed = allPolledTerminal ? Math.max(resultCount, total) : resultCount
        const failed = allPolledTerminal ? Math.max(failedItems.length, total - succeeded) : failedItems.length
        const taskErrors = tasks.flatMap((task: any) => [
          ...(Array.isArray(task?.errors) ? task.errors : []),
          ...(task?.error ? [task.error] : []),
        ])
        const failureDetails = failedTaskDetails([...failedItems, ...subscriptionFailedItems], language, taskErrors)
        const currentEmail = String(tasks.find((task: any) => task?.current_email)?.current_email || '')
        setSessionRefreshScan({ running: tasks.some((task: any) => !task?.terminal && !['succeeded', 'failed', 'cancelled', 'interrupted'].includes(String(task?.status || '').toLowerCase())), completed, total, succeeded, failed, subscriptionSucceeded, subscriptionFailed, plans, currentEmail })
        if (resultsById.size > 0) {
          setRefreshingSessionIds((current) => {
            const next = new Set(current)
            resultsById.forEach((_item, accountId) => next.delete(accountId))
            return next
          })
        }
        setItems((current) => Array.from(resultsById.values()).reduce((accounts: any[], item: any) => {
          const accountId = String(item?.account_id || '')
          return accounts.map((account) => String(account?.id || '') === accountId ? { ...account, checked_at: item.checked_at ?? account.checked_at, validity_status: item.validity_status ?? account.validity_status, plan_state: item.plan_state ?? account.plan_state, plan_name: item.plan_name ?? account.plan_name } : account)
        }, current))
        updateActivity(activityId, text(language, `重新获取 AT：${completed}/${total}，AT 成功 ${succeeded}，AT 失败 ${failed}，订阅验证失败 ${subscriptionFailed}`, `Refreshing AT: ${completed}/${total}, ${succeeded} AT succeeded, ${failed} AT failed, ${subscriptionFailed} subscription checks failed`), 'default', failureDetails)
        const allTrackedPolled = Array.from(sessionMonitorTaskIdsRef.current).every((taskId) => polledTaskIds.includes(taskId))
        if (allPolledTerminal && allTrackedPolled) {
          localStorage.removeItem(SESSION_REFRESH_STORAGE_KEY)
          sessionMonitorTaskIdsRef.current.clear()
          setRefreshingSessionIds(new Set())
          updateActivity(activityId, text(language, `重新获取 AT 完成：AT 成功 ${succeeded}/${total}${failed ? `，AT 失败 ${failed}` : ''}；套餐 Free ${plans.free}、Plus ${plans.plus}、Team ${plans.team}${subscriptionFailed ? `，验证失败 ${subscriptionFailed}` : ''}`, `AT refresh finished: ${succeeded}/${total} AT succeeded${failed ? `, ${failed} AT failed` : ''}; plans Free ${plans.free}, Plus ${plans.plus}, Team ${plans.team}${subscriptionFailed ? `, ${subscriptionFailed} checks failed` : ''}`), failed || subscriptionFailed ? 'warning' : 'success', failureDetails)
          await loadAccounts({ quiet: true })
          return
        }
        await new Promise((resolve) => window.setTimeout(resolve, 1000))
      }
    } catch (error) {
      updateActivity(activityId, errorMessage(error), 'danger')
    } finally {
      sessionMonitorRunningRef.current = false
    }
  }

  const refreshSessions = async (scope: 'selection' | 'page_prefix' = 'selection') => {
    const ids = Array.from(new Set(accountIdsForScope(scope).filter((id) => id > 0)))
    if (ids.length === 0) {
      addActivity(text(language, '当前没有可重新获取 AT 的账号。', 'No accounts are available for an AT refresh.'), 'warning')
      return
    }
    const activityId = addActivity(text(language, `重新获取 AT：0/${ids.length}`, `Refreshing AT: 0/${ids.length}`), 'default')
    setRefreshingSessionIds((current) => new Set([...current, ...ids.map(String)]))
    setSessionRefreshScan({ running: true, completed: 0, total: ids.length, succeeded: 0, failed: 0, subscriptionSucceeded: 0, subscriptionFailed: 0, plans: { free: 0, plus: 0, team: 0 }, currentEmail: '' })
    try {
      const response = await apiFetch('/workbenches/accounts/session/refresh-batch', { method: 'POST', body: JSON.stringify({ ids }) })
      const entries = Array.isArray(response?.items) ? response.items : []
      const taskIds = entries.map((item: any) => String(item?.task_id || '')).filter(Boolean)
      const immediateFailed = entries.filter((item: any) => item?.status === 'failed')
      if (immediateFailed.length) setSessionRefreshScan((current) => current ? { ...current, completed: immediateFailed.length, failed: immediateFailed.length } : current)
      if (!taskIds.length) {
        setRefreshingSessionIds((current) => {
          const next = new Set(current)
          ids.forEach((id) => next.delete(String(id)))
          return next
        })
        updateActivity(activityId, text(language, `重新获取 AT 完成：失败 ${immediateFailed.length}`, `AT refresh finished: ${immediateFailed.length} failed`), immediateFailed.length ? 'warning' : 'success', failedTaskDetails(immediateFailed, language))
        return
      }
      persistSessionRefreshTasks(taskIds, ids.length, ids)
      await monitorSessionRefreshTasks(taskIds, activityId, ids.length, immediateFailed)
    } catch (error) {
      setRefreshingSessionIds((current) => {
        const next = new Set(current)
        ids.forEach((id) => next.delete(String(id)))
        return next
      })
      updateActivity(activityId, errorMessage(error), 'danger')
      setSessionRefreshScan((current) => current ? { ...current, running: false } : current)
    }
  }

  const applySubscriptionTask = (task: any, activityId: number, expectedTotal: number) => {
    const data = task?.data && typeof task.data === 'object'
      ? task.data
      : task?.result?.data && typeof task.result.data === 'object'
        ? task.result.data
        : {}
    const taskItems = Array.isArray(data.items) ? data.items : []
    const progress = task?.progress_detail && typeof task.progress_detail === 'object' ? task.progress_detail : {}
    const total = countValue(data.total || progress.total || expectedTotal) || expectedTotal
    const completed = countValue(progress.current || taskItems.length)
    const success = countValue(data.success)
    const failed = countValue(data.failed || task?.error_count)
    const unauthorized = countValue(data.unauthorized)
    const plans = {
      free: countValue(data.plans?.free),
      plus: countValue(data.plans?.plus),
      team: countValue(data.plans?.team),
    }
    const failureDetails = failedTaskDetails(taskItems, language, [
      ...(Array.isArray(task?.errors) ? task.errors : []),
      ...(task?.error ? [task.error] : []),
    ])
    const taskTerminal = Boolean(task?.terminal) || ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(String(task?.status || '').toLowerCase())
    const progressComplete = total > 0 && completed >= total
    if (taskItems.length > 0) {
      setSubscriptionResults((current) => {
        const next = { ...current }
        taskItems.forEach((item: any) => {
          const accountId = String(item?.account_id || '')
          if (accountId) next[accountId] = item
        })
        return next
      })
      setItems((current) => taskItems.reduce((accounts: any[], item: any) => {
        const accountId = String(item?.account_id || '')
        if (item?.deleted) return accounts.filter((account) => String(account?.id || '') !== accountId)
        return accounts.map((account) => String(account?.id || '') === accountId
          ? { ...account, lifecycle_status: item.lifecycle_status ?? account.lifecycle_status, validity_status: item.validity_status ?? account.validity_status, plan_state: item.plan_state ?? account.plan_state, plan_name: item.plan_name ?? account.plan_name, checked_at: item.checked_at ?? account.checked_at, subscription_check: item.subscription_check ?? account.subscription_check }
          : account)
      }, current))
    }
    if (mode === 'filter') {
      const bannedEmails = taskItems.filter((item: any) => item?.error_code === 'unauthorized' && item?.email).map((item: any) => String(item.email))
      setSubscriptionScan({ running: !(taskTerminal || progressComplete), completed, total, success, failed, unauthorized, plans, currentEmail: taskTerminal || progressComplete ? '' : String(task?.current_email || ''), bannedEmails })
    }
    updateActivity(activityId, text(language, `套餐刷新中：${completed}/${total}，成功 ${success}，失败 ${failed}`, `Plan refresh in progress: ${completed}/${total}, ${success} succeeded, ${failed} failed`), 'default', failureDetails)
    return { total, completed, success, failed, unauthorized, plans, items: taskItems, failureDetails, terminal: taskTerminal || progressComplete }
  }

  const monitorSubscriptionTask = async (taskId: string, activityId: number, expectedTotal: number) => {
    if (subscriptionMonitorTaskRef.current === taskId) return
    subscriptionMonitorTaskRef.current = taskId
    setBusyAction('refresh-plan')
    try {
      while (true) {
        const task = await apiFetch(`/tasks/${encodeURIComponent(taskId)}`)
        const summary = applySubscriptionTask(task, activityId, expectedTotal)
        if (summary.terminal) {
          localStorage.removeItem('account-tools-subscription-task')
          const failed = summary.failed || Math.max(0, summary.total - summary.success)
          updateActivity(activityId, text(language, `套餐刷新完成：Free ${summary.plans.free}，Plus ${summary.plans.plus}，Team ${summary.plans.team}${summary.unauthorized ? `，AT 失效 ${summary.unauthorized}` : ''}${failed && failed !== summary.unauthorized ? `，其他失败 ${Math.max(0, failed - summary.unauthorized)}` : ''}`, `Plan refresh finished: Free ${summary.plans.free}, Plus ${summary.plans.plus}, Team ${summary.plans.team}${summary.unauthorized ? `, ${summary.unauthorized} AT invalid` : ''}${failed && failed !== summary.unauthorized ? `, ${Math.max(0, failed - summary.unauthorized)} other failures` : ''}`), failed ? 'warning' : 'success', summary.failureDetails)
          await loadAccounts({ quiet: true })
          return
        }
        await new Promise((resolve) => window.setTimeout(resolve, 1000))
      }
    } catch (error) {
      localStorage.removeItem('account-tools-subscription-task')
      updateActivity(activityId, errorMessage(error), 'danger')
      setSubscriptionScan((current) => current ? { ...current, running: false } : current)
    } finally {
      subscriptionMonitorTaskRef.current = ''
      setBusyAction('')
    }
  }

  const refreshPlans = async (scope: 'selection' | 'page_prefix' = 'selection') => {
    const ids = accountIdsForScope(scope)
    if (ids.length === 0) {
      addActivity(text(language, '当前没有可刷新的账号。', 'No accounts are available to refresh.'), 'warning')
      return
    }
    const expectedTotal = ids.length
    const activityId = addActivity(text(language, `套餐刷新中：0/${expectedTotal}`, `Plan refresh in progress: 0/${expectedTotal}`), 'default')
    setSubscriptionResults((current) => {
      const next = { ...current }
      ids.forEach((id) => { next[String(id)] = { checking: true } })
      return next
    })
    setSubscriptionScan({ running: true, completed: 0, total: expectedTotal, success: 0, failed: 0, unauthorized: 0, plans: { free: 0, plus: 0, team: 0 }, currentEmail: '', bannedEmails: [] })
    try {
      const task = await apiFetch('/accounts/refresh-plan/task?platform=chatgpt', { method: 'POST', body: JSON.stringify({ ids }) })
      const taskId = String(task?.task_id || task?.id || '')
      if (!taskId) throw new Error(text(language, '订阅验证任务未返回任务编号。', 'The subscription task did not return an ID.'))
      localStorage.setItem('account-tools-subscription-task', taskId)
      await monitorSubscriptionTask(taskId, activityId, expectedTotal)
    } catch (error) {
      updateActivity(activityId, errorMessage(error), 'danger')
      setSubscriptionScan((current) => current ? { ...current, running: false } : current)
    }
  }

  useEffect(() => {
    if (mode !== 'filter') return
    const taskId = String(localStorage.getItem('account-tools-subscription-task') || '')
    if (!taskId) return
    const activityId = addActivity(text(language, '恢复后台套餐刷新进度…', 'Resuming background plan refresh…'), 'default')
    void monitorSubscriptionTask(taskId, activityId, 0)
  }, [mode])

  useEffect(() => {
    if (mode !== 'filter') return
    let taskIds: string[] = []
    try {
      const parsed = JSON.parse(localStorage.getItem(SESSION_REFRESH_STORAGE_KEY) || '[]')
      taskIds = (Array.isArray(parsed) ? parsed : parsed?.taskIds || []).map((value: unknown) => String(value || '')).filter(Boolean)
      const expectedTotal = countValue(Array.isArray(parsed) ? 0 : parsed?.total)
      const restoredAccountIds = Array.isArray(parsed) ? [] : parsed?.accountIds || []
      if (restoredAccountIds.length) setRefreshingSessionIds(new Set(restoredAccountIds.map((value: unknown) => String(value || '')).filter(Boolean)))
      if (!taskIds.length) return
      const activityId = addActivity(text(language, '恢复后台 AT 刷新进度…', 'Resuming background AT refresh…'), 'default')
      void monitorSessionRefreshTasks(taskIds, activityId, expectedTotal)
      return
    } catch {
      taskIds = []
    }
  }, [mode])

  const copySelectedAccessTokens = async () => {
    const ids = Array.from(selected).map(Number).filter(Number.isFinite)
    if (ids.length === 0) return
    setBusyAction('copy-selected-at')
    try {
      const { blob } = await apiDownload('/accounts/export/tokens', {
        method: 'POST',
        body: JSON.stringify({ platform: 'chatgpt', ids, select_all: false }),
      })
      const tokens = (await blob.text()).split(/\r?\n/).map((token) => token.trim()).filter(Boolean)
      if (tokens.length === 0) throw new Error(text(language, '选中账号没有可复制的 Access Token。', 'No Access Token is available for the selected accounts.'))
      await writeClipboard(tokens.join('\n'))
      addActivity(text(language, `已复制 ${tokens.length} 个账号的 AT。`, `Copied AT for ${tokens.length} accounts.`), 'success')
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const verifySubscription = async (item: any) => {
    const id = Number(item?.id || 0)
    if (!id) return
    setBusyAction(`verify-${id}`)
    setSubscriptionResults((current) => ({ ...current, [String(id)]: { checking: true } }))
    try {
      const response = await apiFetch(`/workbenches/accounts/${id}/subscription/verify`, { method: 'POST' })
      setSubscriptionResults((current) => ({ ...current, [String(id)]: { ...response, account_id: id, ok: true, plan: response?.plan || response?.plan_name } }))
      addActivity(text(language, `${item?.email || id} 订阅验证完成：${response?.plan_name || response?.plan || '-'}`, `${item?.email || id} subscription verified: ${response?.plan_name || response?.plan || '-'}`), 'success')
      await loadAccounts({ quiet: true })
    } catch (error) {
      const message = errorMessage(error)
      const checkedAt = new Date().toISOString()
      const failedCheck = { account_id: id, ok: false, error: message, checked_at: checkedAt }
      setSubscriptionResults((current) => ({ ...current, [String(id)]: failedCheck }))
      setItems((current) => current.map((account) => Number(account?.id || 0) === id
        ? { ...account, checked_at: checkedAt, subscription_check: { ...failedCheck, status: 'failed' } }
        : account))
      addActivity(message, 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const monitorOaiChainAudit = async (taskId: string, activityId: number, expectedTotal: number) => {
    for (let attempt = 0; attempt < 600; attempt += 1) {
      const task = await apiFetch(`/tasks/${encodeURIComponent(taskId)}`)
      const terminal = Boolean(task?.terminal) || ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(String(task?.status || '').toLowerCase())
      const progress = task?.progress_detail || {}
      const completed = countValue(progress.current)
      const totalCount = countValue(progress.total) || expectedTotal
      if (!terminal) {
        updateActivity(
          activityId,
          text(language, `试用 / 链接检测中：${completed}/${totalCount}`, `Auditing trial / link format: ${completed}/${totalCount}`),
          'default',
        )
        await new Promise((resolve) => window.setTimeout(resolve, 1000))
        continue
      }

      const result = task?.data || task?.result?.data || {}
      const resultItems = Array.isArray(result?.items) ? result.items : []
      const counts = resultItems.reduce((current: Record<string, number>, item: any) => {
        const status = oaiChainMeta(item?.status).value
        current[status] = countValue(current[status]) + 1
        return current
      }, {})
      const failedTask = String(task?.status || '').toLowerCase() !== 'succeeded'
      const errorCount = countValue(counts.error)
      updateActivity(
        activityId,
        failedTask
          ? text(language, `试用 / 链接检测任务结束：${task?.error || task?.status || 'failed'}`, `Trial / link audit ended: ${task?.error || task?.status || 'failed'}`)
          : text(language, `试用 / 链接检测完成：OAI 链 ${countValue(counts.oaics)}，CS 链 ${countValue(counts.cs)}，异常 ${errorCount}`, `Trial / link audit finished: ${countValue(counts.oaics)} OAI, ${countValue(counts.cs)} CS, ${errorCount} errors`),
        failedTask ? 'danger' : errorCount ? 'warning' : 'success',
      )
      await loadAccounts({ quiet: true })
      return
    }
    throw new Error(text(language, 'OAI 链检测等待超时，请稍后刷新查看结果。', 'OAI chain audit timed out; refresh later to view the result.'))
  }

  const auditOaiChain = async (accountIds: number[], actionKey = 'audit-oai-selected') => {
    const ids = Array.from(new Set(accountIds.filter((id) => Number.isFinite(id) && id > 0)))
    if (ids.length === 0) {
      addActivity(text(language, '请先选择要检测的账号。', 'Select accounts to audit first.'), 'warning')
      return
    }
    setBusyAction(actionKey)
    const activityId = addActivity(
      text(language, `正在提交 ${ids.length} 个账号的 OAI 链检测…`, `Submitting OAI chain audits for ${ids.length} account(s)…`),
      'default',
    )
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
      if (!taskId) {
        updateActivity(
          activityId,
          text(language, `OAI 链检测未新增任务：${skippedCount} 个账号被跳过。`, `No OAI chain audit was queued; ${skippedCount} account(s) were skipped.`),
          'warning',
        )
        await loadAccounts({ quiet: true })
        return
      }
      updateActivity(
        activityId,
        text(language, `OAI 链检测已提交：${queuedCount || ids.length} 个账号 · Task ${shortId(taskId)}`, `OAI chain audit submitted for ${queuedCount || ids.length} account(s) · Task ${shortId(taskId)}`),
        'default',
      )
      await monitorOaiChainAudit(taskId, activityId, Math.max(queuedCount, ids.length - skippedCount, 1))
    } catch (error) {
      updateActivity(activityId, errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const refreshAccountSession = async (item: any) => {
    const id = Number(item?.id || 0)
    if (!id) return
    const accountKey = String(id)
    setRefreshingSessionIds((current) => new Set(current).add(accountKey))
    let persistentTask = false
    try {
      let response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(id)}/session/refresh`, { method: 'POST' })
      const actionId = String(response?.action_id || '')
      if (!actionId) throw new Error(text(language, '重新获取 AT 未返回任务编号。', 'The AT refresh did not return an action ID.'))
      const taskId = String(response?.task_id || '')
      if (taskId) {
        persistentTask = true
        const activityId = addActivity(text(language, `${item?.email || id} 正在重新获取 AT…`, `${item?.email || id} is refreshing its AT…`), 'default')
        persistSessionRefreshTasks([taskId], 1, [id])
        await monitorSessionRefreshTasks([taskId], activityId, 1)
        return
      }
      while (!['succeeded', 'failed'].includes(String(response?.status || '').toLowerCase())) {
        await new Promise((resolve) => window.setTimeout(resolve, 1000))
        response = await apiFetch(`/workbenches/accounts/${encodeURIComponent(id)}/session/refresh/${encodeURIComponent(actionId)}`)
      }
      if (String(response?.status || '').toLowerCase() === 'failed') {
        throw new Error(String(response?.message || text(language, '重新获取 AT 失败。', 'AT refresh failed.')))
      }
      addActivity(text(language, `${item?.email || id} 已重新获取 AT（无头登录）。`, `${item?.email || id} refreshed its AT through headless login.`), 'success')
      await loadAccounts({ quiet: true })
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      if (!persistentTask) {
        setRefreshingSessionIds((current) => {
          const next = new Set(current)
          next.delete(accountKey)
          return next
        })
      }
    }
  }

  const copyAccountMaterial = async (item: any, kind: 'email' | 'token' | 'line') => {
    const id = Number(item?.id || 0)
    const email = String(item?.email || '')
    if (!id || (kind === 'email' && !email)) return
    setBusyAction(`copy-${kind}-${id}`)
    try {
      let value = email
      if (kind === 'token') {
        const account = await apiFetch(`/accounts/${id}`)
        value = getAccountPrimaryToken(account)
      } else if (kind === 'line') {
        const response = await apiFetch(`/workbenches/accounts/${id}/export-line`)
        value = String(response?.line || '')
      }
      if (!value) throw new Error(text(language, '当前账号没有可复制的数据。', 'This account has no data to copy.'))
      await writeClipboard(value)
      addActivity(text(language, `${item?.email || id} 的${kind === 'email' ? '邮箱' : kind === 'token' ? ' Token' : '整行凭证'}已复制。`, `${kind === 'email' ? 'Email' : kind === 'token' ? 'Token' : 'Full credential row'} copied for ${item?.email || id}.`), 'success')
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const confirmAccountExported = async (item: any) => {
    const id = Number(item?.id || 0)
    if (!id) return
    const accountLabel = String(item?.email || id)
    if (!window.confirm(text(language, `确认已复制 ${accountLabel} 的完整邮箱凭证，并标记为已导出？标记后将不再进入未导出列表。`, `Confirm that the full mailbox credential for ${accountLabel} has been copied and mark it exported? It will no longer appear in the unexported list.`))) return
    setBusyAction(`confirm-export-${id}`)
    try {
      const response = await apiFetch(`/workbenches/accounts/${id}/export-confirmation`, { method: 'POST' })
      addActivity(response?.already_exported
        ? text(language, `${accountLabel} 已经是已导出状态。`, `${accountLabel} was already marked exported.`)
        : text(language, `${accountLabel} 已确认导出，后续不会重复进入未导出列表。`, `${accountLabel} marked exported and removed from future unexported results.`), 'success')
      await loadAccounts({ quiet: true })
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const submitCodex = async (ids: number[], retryOnly = false, actionKey = '') => {
    const normalizedIds = Array.from(new Set(ids.filter((id) => Number.isFinite(id) && id > 0)))
    if (normalizedIds.length === 0) {
      addActivity(retryOnly
        ? text(language, '已选账号中没有失败、取消或中断的记录。', 'No selected failures, cancellations, or interruptions were found.')
        : text(language, '请先选择需要补跑的账号。', 'Select accounts to run first.'), 'warning')
      return
    }
    const previousById = new Map<string, any>(
      items
        .filter((item) => normalizedIds.includes(Number(item?.id)))
        .map((item) => [String(item?.id || ''), item?.latest_codex]),
    )
    setItems((current) => current.map((item) => {
      const id = String(item?.id || '')
      if (!normalizedIds.includes(Number(id))) return item
      codexStatusById.current.set(id, 'queued')
      return {
        ...item,
        latest_codex: {
          ...(item?.latest_codex || {}),
          status: 'queued',
          label: text(language, '等待补跑', 'Queued'),
          message: text(language, '正在提交补跑任务…', 'Submitting follow-up task…'),
          error: '',
          queued_at: new Date().toISOString(),
          optimistic: true,
        },
      }
    }))
    setBusyAction(actionKey || (retryOnly ? 'retry-codex' : 'run-codex'))
    try {
      const response = await apiFetch('/tasks/codex-oauth', {
        method: 'POST',
        body: JSON.stringify({
          platform: 'chatgpt',
          ids: normalizedIds,
          browser_mode: String(codexSettings.browser_mode || 'legacy_cloak'),
          cloak_headed: Boolean(codexSettings.cloak_headed),
          bit_profile_id: String(codexSettings.bit_profile_id || ''),
          concurrency: Math.max(1, Math.min(MAX_CODEX_OAUTH_CONCURRENCY, Number(codexSettings.concurrency || 1))),
          sms_provider: String(codexSettings.sms_provider || ''),
          sms_service: String(codexSettings.sms_service || ''),
          sms_country: String(codexSettings.sms_country || ''),
        }),
      })
      const taskId = String(response?.task_id || response?.id || '')
      setItems((current) => current.map((item) => normalizedIds.includes(Number(item?.id)) ? {
        ...item,
        latest_codex: {
          ...(item?.latest_codex || {}),
          status: 'queued',
          label: text(language, '等待补跑', 'Queued'),
          message: text(language, '等待任务运行槽', 'Waiting for a task slot'),
          error: '',
          task_id: taskId,
          queued_at: item?.latest_codex?.queued_at || new Date().toISOString(),
          optimistic: false,
        },
      } : item))
      const skipped = Array.isArray(response?.skipped_ids) ? response.skipped_ids.length : 0
      addActivity(text(language, `${retryOnly ? '失败账号重跑' : 'Codex 补跑'}已提交 · Task ${shortId(taskId)}${skipped ? ` · ${skipped} 个账号已有任务，继续跟踪原任务` : ''}`, `${retryOnly ? 'Failure retry' : 'Codex follow-up'} submitted · Task ${shortId(taskId)}${skipped ? ` · ${skipped} account(s) already active; tracking the existing task` : ''}`), 'success')
      void loadAccounts({ quiet: true })
    } catch (error) {
      setItems((current) => current.map((item) => {
        const id = String(item?.id || '')
        if (!normalizedIds.includes(Number(id)) || !item?.latest_codex?.optimistic) return item
        const previous = previousById.get(id)
        codexStatusById.current.set(id, normalizeCodexStatus(previous?.status))
        return { ...item, latest_codex: previous }
      }))
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const exportCodex = async (scope: 'selected' | 'filtered' | 'unexported') => {
    if (scope === 'selected' && selectedExportableCount === 0) {
      addActivity(text(language, '已选账号中没有补跑成功且凭证完整的账号。', 'No selected account is successful with complete credentials.'), 'warning')
      return
    }
    if (scope === 'filtered' && readiness === 'incomplete') {
      addActivity(text(language, '凭证不完整的账号用于排查，导出时请切换到“可导出”。', 'Incomplete accounts are for review; switch to Exportable before exporting.'), 'warning')
      return
    }
    setBusyAction(scope === 'selected' ? 'export-selected' : scope === 'unexported' ? 'export-unexported' : 'export-filtered')
    try {
      const { blob, filename } = await apiDownload('/workbenches/accounts/codex-export', {
        method: 'POST',
        body: JSON.stringify({
          format: exportFormat,
          ids: scope === 'selected' ? Array.from(selected).map(Number).filter(Number.isFinite) : [],
          select_all_filtered: scope !== 'selected',
          search: filters.search.trim(),
          plan: filters.plan,
          validity_status: filters.validity,
          subscription_status: filters.subscriptionStatus,
          codex_status: 'succeeded',
          codex_export_status: scope === 'unexported' ? 'unexported' : codexExportStatus,
        }),
      })
      triggerBrowserDownload(blob, filename)
      addActivity(text(language, `${exportFormat.toUpperCase()} 导出完成：${filename}`, `${exportFormat.toUpperCase()} export finished: ${filename}`), 'success')
      await loadAccounts({ quiet: true })
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const exportSelectedIcloud = async () => {
    const ids = Array.from(selected).map(Number).filter((id) => Number.isFinite(id) && id > 0)
    if (ids.length === 0) {
      addActivity(text(language, '请先选择要导出的 iCloud 账号。', 'Select iCloud accounts to export first.'), 'warning')
      return
    }
    setBusyAction('export-icloud')
    try {
      const { blob, filename } = await apiDownload('/workbenches/accounts/icloud-export', {
        method: 'POST',
        body: JSON.stringify({ ids }),
      })
      triggerBrowserDownload(blob, filename)
      addActivity(text(language, `iCloud 邮箱导出完成：${filename}`, `iCloud mailbox export finished: ${filename}`), 'success')
      await loadAccounts({ quiet: true })
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const previewLines = useMemo(() => importText.split(/\r?\n/).map((line, index) => {
    const value = line.trim()
    if (!value) return null
    const icloud = value.match(/^([^\s@]+@icloud\.com)\s*-\s*(\S+)$/i)
    if (icloud) return { line: index + 1, email: icloud[1], fields: 2, valid: Boolean(icloud[2]) }
    const parts = value.split(/----|====/).map((part) => part.trim())
    const minimum = mailSource === 'outlook' ? 4 : 2
    return { line: index + 1, email: parts[0] || '-', fields: parts.length, valid: parts.length >= minimum && parts[0]?.includes('@') }
  }).filter(Boolean) as Array<{ line: number; email: string; fields: number; valid: boolean }>, [importText, mailSource])

  const containsIcloudImport = useMemo(
    () => mailSource === 'icloud' || importText.split(/\r?\n/).some((line) => (
      /^([^\s@]+@icloud\.com)\s*-\s*(\S+)$/i.test(line.trim())
    )),
    [importText, mailSource],
  )

  const handleFile = async (file: File | undefined) => {
    if (!file) return
    try {
      const content = await file.text()
      setImportText(content)
      addActivity(text(language, `已读取文件 ${file.name}，共 ${content.split(/\r?\n/).filter((line) => line.trim()).length} 行。`, `Loaded ${file.name} with ${content.split(/\r?\n/).filter((line) => line.trim()).length} lines.`), 'success')
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      if (fileInputRef.current) fileInputRef.current.value = ''
    }
  }

  const monitorImportVerification = async (taskId: string) => {
    for (let attempt = 0; attempt < 600; attempt += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, 1000))
      try {
        const task = await apiFetch(`/tasks/${encodeURIComponent(taskId)}`)
        const terminal = Boolean(task?.terminal) || ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(String(task?.status || ''))
        const progress = task?.progress_detail || {}
        const finalResult = terminal ? (task?.data || task?.result?.data || {}) : {}
        setImportResult((current) => {
          if (!current || current?.verification?.task_id !== taskId) return current
          return {
            ...current,
            verification: {
              ...current.verification,
              ...finalResult,
              status: String(task?.status || current.verification.status || 'queued'),
              completed: countValue(progress.current),
              total: countValue(progress.total) || countValue(current.verification.total),
            },
          }
        })
        if (!terminal) continue

        const success = countValue(finalResult?.success)
        const failed = countValue(finalResult?.failed)
        addActivity(
          text(language, `后台订阅验证完成：成功 ${success}，失败 ${failed}。`, `Background subscription verification finished: ${success} succeeded, ${failed} failed.`),
          failed ? 'warning' : 'success',
        )
        await loadAccounts({ quiet: true })
        return
      } catch {
        // The task may briefly be unavailable while the runtime is persisting it.
      }
    }
  }

  const importMailboxes = async () => {
    if (!importText.trim()) {
      addActivity(text(language, '请粘贴邮箱素材或先选择文件。', 'Paste mailbox material or choose a file first.'), 'warning')
      return
    }
    if (containsIcloudImport && !icloudBaseUrl.trim()) {
      addActivity(text(language, '导入 iCloud 邮箱必须填写 Base URL。', 'Base URL is required for iCloud imports.'), 'warning')
      return
    }
    setBusyAction('import')
    setImportResult(null)
    try {
      const response = await apiFetch('/account-tools/email-import', {
        method: 'POST',
        body: JSON.stringify({
          source: mailSource,
          text: importText,
          as_registered: asRegistered,
          icloud_base_url: containsIcloudImport ? icloudBaseUrl.trim() : '',
        }),
      })
      setImportResult(response || {})
      const parsed = countValue(response?.parsed)
      const inserted = countValue(response?.inserted ?? response?.created)
      const updated = countValue(response?.updated)
      const skipped = countValue(response?.skipped)
      const errors = Array.isArray(response?.errors) ? response.errors.length : countValue(response?.errors)
      const verificationTotal = countValue(response?.verification?.total)
      const verificationSuccess = countValue(response?.verification?.success)
      const verificationFailed = countValue(response?.verification?.failed)
      const verificationQueued = response?.verification?.status === 'queued' && response?.verification?.task_id
      const verificationSummary = verificationQueued
        ? text(language, `；已提交 ${verificationTotal} 个账号后台验证（最多 10 路并发）`, `; queued background verification for ${verificationTotal} accounts (up to 10 concurrent)`)
        : verificationTotal
        ? text(language, `；订阅验证 ${verificationSuccess} 成功、${verificationFailed} 失败`, `; subscription verification: ${verificationSuccess} succeeded, ${verificationFailed} failed`)
        : ''
      addActivity(text(language, `邮箱导入完成：解析 ${parsed}，新增 ${inserted}，更新 ${updated}，跳过 ${skipped}，异常 ${errors}${verificationSummary}。`, `Mailbox import finished: ${parsed} parsed, ${inserted} inserted, ${updated} updated, ${skipped} skipped, ${errors} errors${verificationSummary}.`), errors || verificationFailed ? 'warning' : 'success')
      await loadAccounts({ quiet: true })
      if (verificationQueued) void monitorImportVerification(String(response.verification.task_id))
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const updateMailboxStatus = async (item: any, status: Exclude<MailStatus, 'all'>) => {
    const email = String(item?.email || '')
    if (!email || status === item?.status) return
    setBusyAction(`mail-status-${email}`)
    try {
      await apiFetch('/account-tools/email-pool/status', {
        method: 'POST',
        body: JSON.stringify({ email, source: item?.source || 'outlook', status }),
      })
      addActivity(text(language, `${email} 已更新为${status === 'available' ? '未使用' : status === 'used' ? '已使用' : status === 'failed' ? '待复核' : '已停用'}`, `${email} updated to ${status}`), 'success')
      await loadAccounts({ quiet: true })
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const deleteMailboxes = async (targets: any[]) => {
    const normalized = targets.filter((item) => item?.id && item?.email && item?.source)
    if (normalized.length === 0) return
    const subject = normalized.length === 1
      ? String(normalized[0].email)
      : text(language, `${normalized.length} 个邮箱`, `${normalized.length} mailboxes`)
    const confirmed = window.confirm(text(
      language,
      `确定永久删除 ${subject} 吗？\n\n此操作会删除邮箱池素材，但不会删除已生成的 ChatGPT 注册账号。`,
      `Permanently delete ${subject}?\n\nThis removes the mailbox-pool material, but does not delete any generated ChatGPT account.`,
    ))
    if (!confirmed) return

    const action = normalized.length === 1 ? `mail-delete-${mailboxItemKey(normalized[0])}` : 'mail-delete-selected'
    setBusyAction(action)
    try {
      const response = await apiFetch('/account-tools/email-pool/delete', {
        method: 'POST',
        body: JSON.stringify({
          items: normalized.map((item) => ({
            id: Number(item.id),
            email: String(item.email),
            source: String(item.source),
          })),
        }),
      })
      const deletedCount = countValue(response?.deleted_count)
      const deletedKeys = new Set(normalized.map(mailboxItemKey))
      setSelected((current) => new Set(Array.from(current).filter((key) => !deletedKeys.has(key))))
      setPage((current) => Math.min(current, Math.max(1, Math.ceil(Math.max(0, directoryTotal - deletedCount) / PAGE_SIZE))))
      addActivity(text(language, `已删除 ${deletedCount} 个邮箱库存素材。`, `Deleted ${deletedCount} mailbox inventory item(s).`), 'success')
      await loadAccounts({ quiet: true })
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const deleteSelectedAccounts = async () => {
    if (mode === 'import') return
    const ids = Array.from(new Set(Array.from(selected).map(Number).filter((id) => Number.isFinite(id) && id > 0)))
    if (ids.length === 0) return
    const confirmed = window.confirm(text(
      language,
      `确定永久删除选中的 ${ids.length} 个账号吗？\n\n此操作不可撤销，请确认这些账号及其凭证不再需要。`,
      `Permanently delete ${ids.length} selected account(s)?\n\nThis cannot be undone. Confirm that these accounts and their credentials are no longer needed.`,
    ))
    if (!confirmed) return

    setBusyAction('account-delete-selected')
    try {
      const results = await Promise.allSettled(ids.map((id) => apiFetch(`/accounts/${encodeURIComponent(id)}`, { method: 'DELETE' })))
      const deletedIds = ids.filter((_id, index) => results[index]?.status === 'fulfilled')
      const failedCount = ids.length - deletedIds.length
      const deletedSet = new Set(deletedIds)
      setSelected((current) => new Set(Array.from(current).filter((id) => !deletedSet.has(Number(id)))))
      setItems((current) => current.filter((item) => !deletedSet.has(Number(item?.id))))
      setTotal((current) => Math.max(0, current - deletedIds.length))
      setPage((current) => Math.min(current, Math.max(1, Math.ceil(Math.max(0, directoryTotal - deletedIds.length) / PAGE_SIZE))))
      addActivity(
        text(language, `已删除 ${deletedIds.length} 个账号${failedCount ? `，${failedCount} 个删除失败。` : '。'}`, `Deleted ${deletedIds.length} account(s)${failedCount ? `; ${failedCount} failed.` : '.'}`),
        failedCount ? 'warning' : 'success',
      )
      await loadAccounts({ quiet: true })
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const selectedMailboxItems = mode === 'import'
    ? items.filter((item) => selected.has(mailboxItemKey(item)))
    : []

  const updateSelectedMailboxStatus = async () => {
    if (selectedMailboxItems.length === 0) return
    const statusLabel = bulkMailStatus === 'available'
      ? text(language, '未使用', 'Available')
      : bulkMailStatus === 'used'
        ? text(language, '已使用', 'Used')
        : bulkMailStatus === 'failed'
          ? text(language, '待复核', 'Needs review')
          : text(language, '已停用', 'Disabled')
    const confirmed = window.confirm(text(
      language,
      `确定将选中的 ${selectedMailboxItems.length} 个邮箱状态修改为“${statusLabel}”吗？`,
      `Change the status of ${selectedMailboxItems.length} selected mailboxes to "${statusLabel}"?`,
    ))
    if (!confirmed) return

    setBusyAction('mail-status-selected')
    try {
      const response = await apiFetch('/account-tools/email-pool/status', {
        method: 'POST',
        body: JSON.stringify({
          status: bulkMailStatus,
          items: selectedMailboxItems.map((item) => ({
            id: Number(item.id),
            email: String(item.email),
            source: String(item.source),
          })),
        }),
      })
      const updatedCount = countValue(response?.updated_count)
      setSelected(new Set())
      addActivity(text(language, `已将 ${updatedCount} 个邮箱修改为“${statusLabel}”。`, `Updated ${updatedCount} mailboxes to "${statusLabel}".`), 'success')
      await loadAccounts({ quiet: true })
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    } finally {
      setBusyAction('')
    }
  }

  const saveCodexSettings = async (value: Record<string, any>) => {
    const normalized = {
      browser_mode: String(value.browser_mode || 'legacy_cloak'),
      cloak_headed: Boolean(value.cloak_headed),
      bit_profile_id: String(value.bit_profile_id || ''),
      concurrency: Math.max(1, Math.min(MAX_CODEX_OAUTH_CONCURRENCY, Number(value.concurrency || 1))),
      sms_provider: String(value.sms_provider || ''),
      sms_service: String(value.sms_service || ''),
      sms_country: String(value.sms_country || ''),
    }
    try {
      await apiFetch('/config', {
        method: 'PUT',
        body: JSON.stringify({ data: { codex_oauth_concurrency: String(normalized.concurrency) } }),
      })
      setCodexSettings(normalized)
      localStorage.setItem('account-tools-codex-settings', JSON.stringify(normalized))
      setSettingsOpen(false)
      addActivity(text(language, `Codex 补跑参数已保存，总并发 ${normalized.concurrency}。`, `Codex follow-up settings saved with total concurrency ${normalized.concurrency}.`), 'success')
    } catch (error) {
      addActivity(errorMessage(error), 'danger')
    }
  }

  const renderSortableHeader = (
    sortBy: AccountSortBy,
    label: string,
    className = '',
  ) => {
    const active = filters.sortBy === sortBy
    const SortIcon = active
      ? filters.sortOrder === 'asc' ? ArrowUp : ArrowDown
      : ChevronsUpDown
    return (
      <th className={cn('px-4 py-3', className)} aria-sort={active ? filters.sortOrder === 'asc' ? 'ascending' : 'descending' : 'none'}>
        <button
          type="button"
          onClick={() => toggleAccountSort(sortBy)}
          className="inline-flex cursor-pointer items-center gap-1.5 text-left font-semibold text-[var(--text-secondary)] transition-colors hover:text-[var(--text-primary)]"
          aria-label={text(language, `${label}排序`, `Sort by ${label}`)}
        >
          <span>{label}</span>
          <SortIcon className={cn('h-3.5 w-3.5', active ? 'text-[var(--accent)]' : 'text-[var(--text-muted)]')} aria-hidden="true" />
        </button>
      </th>
    )
  }

  const renderFilterControls = (compact = false) => (
    <div className={cn('grid gap-3', compact ? 'md:grid-cols-2 xl:grid-cols-4' : 'md:grid-cols-2 xl:grid-cols-7')}>
      <label className={cn('relative', compact ? 'xl:col-span-2' : 'xl:col-span-2')}>
        <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--text-muted)]" />
        <input value={filters.search} onChange={(event) => updateFilter('search', event.target.value)} className="control-surface h-11 pl-10 text-[15px]" placeholder={text(language, '搜索邮箱或账号 ID', 'Search email or account ID')} />
      </label>
      <select value={filters.plan} onChange={(event) => updateFilter('plan', event.target.value)} className="control-surface h-11 text-[15px]">
        <option value="">{text(language, '全部套餐 / 资格', 'All plans / eligibility')}</option>
        {filterOptions.plan.map((option) => <option key={option.value} value={option.value}>{accountFilterLabel('plan', option, language)} ({option.count})</option>)}
      </select>
      <select value={filters.validity} onChange={(event) => updateFilter('validity', event.target.value)} className="control-surface h-11 text-[15px]">
        <option value="">{text(language, '全部 AT 有效性', 'All AT validity')}</option>
        {filterOptions.validity_status.map((option) => <option key={option.value} value={option.value}>{accountFilterLabel('validity_status', option, language)} ({option.count})</option>)}
      </select>
      {!compact ? <select value={filters.subscriptionStatus} onChange={(event) => updateFilter('subscriptionStatus', event.target.value)} className="control-surface h-11 text-[15px]">
        <option value="">{text(language, '全部订阅验证', 'All subscription checks')}</option>
        {filterOptions.subscription_status.map((option) => <option key={option.value} value={option.value}>{accountFilterLabel('subscription_status', option, language)} ({option.count})</option>)}
      </select> : null}
      {!compact ? <select value={filters.oaiChainStatus} onChange={(event) => updateFilter('oaiChainStatus', event.target.value)} className="control-surface h-11 text-[15px]">
        <option value="">{text(language, '全部链接检测状态', 'All link audit states')}</option>
        {filterOptions.oai_chain_status.map((option) => <option key={option.value} value={option.value}>{accountFilterLabel('oai_chain_status', option, language)} ({option.count})</option>)}
      </select> : null}
      {!compact ? <select value={filters.sortBy === 'recent_plus' ? 'recent_plus' : filters.sortBy === 'created_at' ? 'created_at' : ''} onChange={(event) => setSortPreset(event.target.value as AccountSortBy)} className="control-surface h-11 text-[15px]" aria-label={text(language, '账号排序', 'Account sorting')}>
        <option value="">{text(language, '默认排序', 'Default sorting')}</option>
        <option value="created_at">{text(language, '最近注册优先', 'Newest registration first')}</option>
        <option value="recent_plus">{text(language, '最近生成 Plus 优先', 'Recently generated Plus first')}</option>
      </select> : null}
    </div>
  )

  const renderLegacyDirectory = () => mode === 'import' ? (
    <Card className="overflow-hidden p-0">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border)] px-5 py-4">
        <div>
          <div className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]"><Inbox className="h-5 w-5 text-[var(--accent)]" />{text(language, '未使用邮箱', 'Unused mailboxes')}</div>
          <div className="mt-1 text-sm text-[var(--text-muted)]">{text(language, `当前剩余 ${summary.available ?? total} 个，只展示可被注册任务领取的邮箱。`, `${summary.available ?? total} remaining; only mailboxes available for registration are shown.`)}</div>
        </div>
        <Button type="button" variant="outline" size="sm" onClick={() => loadAccounts()} disabled={loading}><RefreshCw className={cn('mr-1.5 h-4 w-4', loading && 'animate-spin')} />{text(language, '刷新库存', 'Refresh inventory')}</Button>
      </div>
      <div className="max-h-[420px] overflow-auto">
        {loadError ? <div className="flex min-h-32 items-center justify-center gap-2 p-6 text-sm text-red-500"><AlertCircle className="h-4 w-4" />{loadError}</div> : loading && items.length === 0 ? <div className="flex min-h-32 items-center justify-center gap-2 p-6 text-sm text-[var(--text-muted)]"><Loader2 className="h-4 w-4 animate-spin" />{text(language, '正在读取邮箱库存…', 'Loading mailbox inventory…')}</div> : directoryItems.length === 0 ? <div className="flex min-h-32 items-center justify-center gap-2 p-6 text-sm text-[var(--text-muted)]"><Inbox className="h-4 w-4" />{text(language, '没有未使用邮箱。', 'No unused mailboxes.')}</div> : (
          <table className="w-full min-w-[720px] text-sm">
            <thead className="sticky top-0 z-10 bg-[var(--bg-pane)]"><tr className="border-b border-[var(--border)] text-left"><th className="px-5 py-3">{text(language, '邮箱', 'Mailbox')}</th><th className="px-5 py-3">{text(language, '来源', 'Source')}</th><th className="px-5 py-3">{text(language, '状态', 'Status')}</th><th className="px-5 py-3">{text(language, '导入时间', 'Imported')}</th></tr></thead>
            <tbody>{directoryItems.map((item) => <tr key={`${item.source}-${item.id}-${item.email}`} className="border-b border-[var(--border)]/60 hover:bg-[var(--bg-hover)]"><td className="px-5 py-3.5 font-medium text-[var(--text-primary)]">{item.email}</td><td className="px-5 py-3.5"><Badge variant="secondary">{item.source === 'icloud' ? 'iCloud' : item.source === 'generic_api' ? text(language, '通用 API', 'Generic API') : 'Outlook'}</Badge></td><td className="px-5 py-3.5"><Badge variant="success">{text(language, '未使用', 'Available')}</Badge></td><td className="px-5 py-3.5 font-mono text-xs text-[var(--text-muted)]">{formatTime(item.imported_at)}</td></tr>)}</tbody>
          </table>
        )}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--border)] px-5 py-3"><div className="text-sm text-[var(--text-muted)]">{text(language, `第 ${page}/${totalPages} 页 · 未使用 ${directoryTotal} 个`, `Page ${page}/${totalPages} · ${directoryTotal} unused`)}</div><div className="flex items-center gap-2"><Button type="button" variant="outline" size="sm" onClick={() => setPage((current) => Math.max(1, current - 1))} disabled={page <= 1 || loading}><ChevronLeft className="mr-1 h-4 w-4" />{text(language, '上一页', 'Previous')}</Button><Button type="button" variant="outline" size="sm" onClick={() => setPage((current) => Math.min(totalPages, current + 1))} disabled={page >= totalPages || loading}>{text(language, '下一页', 'Next')}<ChevronRight className="ml-1 h-4 w-4" /></Button></div></div>
    </Card>
  ) : (
    <Card className="overflow-hidden p-0">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border)] px-5 py-4">
        <div>
          <div className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]"><Users className="h-5 w-5 text-[var(--accent)]" />{text(language, '账号目录', 'Account directory')}</div>
          <div className="mt-1 text-sm text-[var(--text-muted)]">{text(language, `当前目录 ${directoryTotal} 个 · 已选 ${selected.size} · 当前页已选 ${visibleSelectedCount}/${directoryItems.length}`, `${directoryTotal} in this directory · ${selected.size} selected · ${visibleSelectedCount}/${directoryItems.length} selected on this page`)}</div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" variant="outline" size="sm" onClick={toggleVisible} disabled={directoryItems.length === 0}>{allVisibleSelected ? text(language, '取消当前页', 'Clear page') : text(language, '选择当前页', 'Select page')}</Button>
          {selected.size > 0 ? <Button type="button" variant="ghost" size="sm" onClick={() => setSelected(new Set())}><X className="mr-1.5 h-4 w-4" />{text(language, '清空全部已选', 'Clear selection')}</Button> : null}
          {selected.size > 0 ? <Button type="button" variant="destructive" size="sm" onClick={() => { void deleteSelectedAccounts() }} disabled={Boolean(busyAction)}>{busyAction === 'account-delete-selected' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Trash2 className="mr-1.5 h-4 w-4" />}{text(language, `删除选中 (${selected.size})`, `Delete selected (${selected.size})`)}</Button> : null}
          <Button type="button" variant="outline" size="sm" onClick={() => loadAccounts()} disabled={loading}><RefreshCw className={cn('mr-1.5 h-4 w-4', loading && 'animate-spin')} />{text(language, '刷新', 'Refresh')}</Button>
        </div>
      </div>
      <div className="max-h-[620px] overflow-auto">
        {loadError ? <div className="flex min-h-40 items-center justify-center gap-2 p-6 text-sm text-red-500"><AlertCircle className="h-4 w-4" />{loadError}</div> : loading && items.length === 0 ? <div className="flex min-h-40 items-center justify-center gap-2 p-6 text-sm text-[var(--text-muted)]"><Loader2 className="h-4 w-4 animate-spin" />{text(language, '正在读取账号库…', 'Loading account library…')}</div> : directoryItems.length === 0 ? <div className="flex min-h-40 items-center justify-center gap-2 p-6 text-sm text-[var(--text-muted)]"><Inbox className="h-4 w-4" />{text(language, '没有符合当前筛选的账号。', 'No accounts match the current filters.')}</div> : (
          <table className="w-full min-w-[1520px] text-sm">
            <thead className="sticky top-0 z-10 bg-[var(--bg-pane)]">
              <tr className="border-b border-[var(--border)] text-left">
                <th className="w-12 px-4 py-3"><input type="checkbox" checked={allVisibleSelected} onChange={toggleVisible} className="checkbox-accent h-4 w-4" aria-label={text(language, '选择当前页', 'Select current page')} /></th>
                {renderSortableHeader('id', text(language, '账号', 'Account'))}
                {renderSortableHeader('plan', text(language, '套餐', 'Plan'), 'min-w-28')}
                {renderSortableHeader('validity_status', text(language, 'AT 有效性', 'AT validity'), 'min-w-28')}
                {renderSortableHeader('subscription_checked_at', text(language, '订阅验证', 'Subscription check'), 'min-w-52')}
                <th className="min-w-48 px-4 py-3">{text(language, '试用 / 链接检测', 'Trial / link audit')}</th>
                {renderSortableHeader('codex_exported_at', 'Codex', 'min-w-64')}
                <th className="min-w-48 px-4 py-3">{text(language, '凭证 / 导出', 'Credentials / export')}</th>
                {renderSortableHeader('updated_at', text(language, '更新时间', 'Updated'))}
                <th className="sticky right-0 bg-[var(--bg-pane)] px-4 py-3 text-right">{text(language, '操作', 'Action')}</th>
              </tr>
            </thead>
            <tbody>
              {directoryItems.map((item) => {
                const id = String(item.id)
                const persistedSubscriptionResult = item.subscription_check && typeof item.subscription_check === 'object'
                  ? { ...item.subscription_check, ok: item.subscription_check.ok ?? item.subscription_check.status === 'succeeded' }
                  : {}
                const subscriptionResult = subscriptionResults[id] || persistedSubscriptionResult
                const persistedTrialEligibility = item.trial_eligibility && typeof item.trial_eligibility === 'object'
                  ? item.trial_eligibility
                  : {}
                const trialEligible = subscriptionResult.trial_eligible === true || persistedTrialEligibility.eligible === true
                const subscriptionErrorCode = String(subscriptionResult.error_code || subscriptionResult.subscription_check?.error_code || '').trim().toLowerCase()
                const subscriptionAtInvalid = subscriptionErrorCode === 'unauthorized' || item.validity_status === 'invalid'
                const subscriptionSucceeded = subscriptionResult.ok === true || subscriptionResult.status === 'succeeded'
                const subscriptionPlanRaw = String(subscriptionResult.plan || item.plan_name || item.plan_state || '').trim().toLowerCase()
                const subscriptionPlanLabel = subscriptionPlanRaw === 'plus' || subscriptionPlanRaw === 'subscribed'
                  ? 'Plus'
                  : ['team', 'business', 'enterprise'].includes(subscriptionPlanRaw)
                    ? 'Team'
                    : subscriptionPlanRaw === 'free' || subscriptionPlanRaw === 'trial'
                      ? trialEligible
                        ? text(language, 'Free（有试用）', 'Free (trial)')
                        : subscriptionSucceeded
                          ? text(language, 'Free（无试用）', 'Free (not trial eligible)')
                          : 'Free'
                      : String(subscriptionResult.plan || item.plan_name || item.plan_state || 'unknown')
                const oaiAudit = item.oai_chain_audit && typeof item.oai_chain_audit === 'object' ? item.oai_chain_audit : {}
                const oaiState = oaiChainMeta(oaiAudit.status)
                const oaiTaskStatus = String(oaiAudit.task_status || '').trim().toLowerCase()
                const oaiActive = ['queued', 'claimed', 'running'].includes(oaiTaskStatus)
                const oaiCompleted = Boolean(oaiAudit.checked_at)
                  && ['oaics', 'cs'].includes(oaiState.value)
                  && !oaiActive
                const oaiTrialChecked = oaiCompleted
                  && Number(oaiAudit.trial_http || 0) === 200
                  && typeof oaiAudit.trial_eligible === 'boolean'
                const subscriptionTrialChecked = subscriptionSucceeded
                  && typeof subscriptionResult.trial_eligible === 'boolean'
                const persistedTrialChecked = Boolean(persistedTrialEligibility.checked_at)
                  && typeof persistedTrialEligibility.eligible === 'boolean'
                const displayedTrialChecked = subscriptionTrialChecked || persistedTrialChecked || oaiTrialChecked
                const displayedTrialEligible = subscriptionTrialChecked
                  ? subscriptionResult.trial_eligible
                  : persistedTrialChecked
                    ? persistedTrialEligibility.eligible
                    : oaiAudit.trial_eligible
                const oaiPaymentMethods = Array.isArray(oaiAudit.payment_methods)
                  ? oaiAudit.payment_methods.map((method: unknown) => String(method || '').trim()).filter(Boolean)
                  : []
                const codex = item.latest_codex && typeof item.latest_codex === 'object' ? item.latest_codex : {}
                const codexState = codexMeta(codex.status)
                const planName = String(item.plan_name || '').trim()
                const normalizedPlanName = planName.toLowerCase()
                const normalizedPlanState = String(item.plan_state || '').trim().toLowerCase()
                const planIsTeam = ['team', 'business', 'enterprise'].some((value) => normalizedPlanName.includes(value) || normalizedPlanState === value)
                const planIsPlus = !planIsTeam && (['subscribed', 'plus'].includes(normalizedPlanState) || normalizedPlanName.includes('plus'))
                const planIsFree = !planIsTeam && !planIsPlus && (normalizedPlanState === 'free' || normalizedPlanName === 'free')
                const planLabel = planIsTeam
                  ? 'Team'
                  : planIsPlus
                    ? 'Plus'
                    : planIsFree && trialEligible
                      ? text(language, 'Free（有试用）', 'Free (trial)')
                      : planIsFree && subscriptionSucceeded
                        ? text(language, 'Free（无试用）', 'Free (not trial eligible)')
                        : planName || normalizedPlanState || 'unknown'
                const codexTime = codex.finished_at || codex.updated_at || codex.started_at || codex.queued_at
                const codexActive = ['queued', 'running'].includes(codexState.value)
                const sessionBusy = refreshingSessionIds.has(id)
                const rowBusy = busyAction.endsWith(`-${id}`) || sessionBusy
                const retryLabel = ['failed', 'cancelled', 'interrupted'].includes(codexState.value)
                const accountExported = codex.export_status === 'exported' || countValue(codex.exported_count) > 0
                const mailboxSource = String(item.mailbox_source || '').toLowerCase()
                const canCopyFullRow = item.mailbox_exportable === undefined ? Boolean(item.has_token) : Boolean(item.mailbox_exportable)
                return (
                  <tr key={id} className="border-b border-[var(--border)]/60 align-top hover:bg-[var(--bg-hover)]">
                    <td className="px-4 py-3.5"><input type="checkbox" checked={selected.has(id)} onChange={() => toggleOne(id)} className="checkbox-accent h-4 w-4" aria-label={text(language, `选择 ${item.email || id}`, `Select ${item.email || id}`)} /></td>
                    <td className="px-4 py-3.5">
                      <div className="max-w-72 truncate text-[15px] font-medium text-[var(--text-primary)]" title={String(item.email || '')}>{item.email || id}</div>
                      <div className="mt-1 font-mono text-xs text-[var(--text-muted)]">ID {id}</div>
                    </td>
                    <td className="px-4 py-3.5">
                      <Badge variant={planIsPlus || planIsTeam ? 'success' : trialEligible ? 'default' : 'secondary'}>{planLabel}</Badge>
                      <div className="mt-1.5 text-xs text-[var(--text-muted)]">{planLabel}</div>
                    </td>
                    <td className="px-4 py-3.5">
                      <Badge variant={item.validity_status === 'valid' ? 'success' : item.validity_status === 'invalid' ? 'danger' : 'secondary'}>{item.validity_status || 'unknown'}</Badge>
                    </td>
                    <td className="px-4 py-3.5">
                      <div className="flex items-center gap-1.5">{subscriptionResult.checking ? <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" /> : null}<Badge variant={subscriptionResult.checking ? 'warning' : subscriptionAtInvalid ? 'danger' : subscriptionSucceeded ? subscriptionPlanLabel === 'Plus' || subscriptionPlanLabel === 'Team' ? 'success' : 'default' : subscriptionResult.error ? 'danger' : 'secondary'}>{subscriptionResult.checking ? text(language, '验证中', 'Checking') : subscriptionAtInvalid ? text(language, 'AT 失效', 'AT invalid') : subscriptionSucceeded ? subscriptionPlanLabel : subscriptionResult.error ? text(language, '验证失败', 'Failed') : text(language, '未验证', 'Not checked')}</Badge></div>
                      <div className="mt-1.5 flex items-center gap-1.5">
                        <ShieldCheck className={cn('h-3.5 w-3.5', item.two_factor_enabled ? 'text-emerald-500' : 'text-[var(--text-muted)]')} aria-hidden="true" />
                        <span className={cn('text-xs', item.two_factor_enabled ? 'text-emerald-500' : 'text-[var(--text-muted)]')}>
                          {item.two_factor_enabled ? text(language, '2FA 已开启', '2FA enabled') : text(language, '2FA 未开启', '2FA disabled')}
                        </span>
                      </div>
                      {subscriptionResult.checked_at ? <div className="mt-1.5 font-mono text-[11px] text-[var(--text-muted)]">{formatTime(subscriptionResult.checked_at)}</div> : null}
                      {subscriptionResult.error ? <div className="mt-1.5 max-w-64 whitespace-normal text-xs leading-5 text-red-500" title={String(subscriptionResult.error)}>{String(subscriptionResult.error)}</div> : null}
                    </td>
                    <td className="px-4 py-3.5">
                      <div className="flex items-center gap-1.5">{oaiActive ? <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" aria-label={text(language, '检测中', 'Auditing')} /> : null}<Badge variant={oaiActive ? 'warning' : oaiCompleted || oaiState.value === 'error' ? oaiState.variant : 'secondary'}>{oaiActive ? text(language, '检测中', 'Auditing') : oaiCompleted || oaiState.value === 'error' ? text(language, oaiState.zh, oaiState.en) : text(language, '未检测', 'Not audited')}</Badge></div>
                      {oaiCompleted ? <div className="mt-1.5 space-y-0.5 text-xs text-[var(--text-secondary)]">
                        <div>{text(language, '试用', 'Trial')} · {displayedTrialChecked ? displayedTrialEligible ? text(language, '可试用', 'Eligible') : text(language, '不可试用', 'Not eligible') : text(language, '未检测', 'Not audited')}</div>
                        <div>{text(language, '链接格式', 'Link format')} · {text(language, oaiState.zh, oaiState.en)}</div>
                        {oaiPaymentMethods.length ? <div>{oaiPaymentMethods.map((method: string) => method.toLowerCase() === 'paypal' ? 'PayPal' : method).join(' · ')}</div> : null}
                      </div> : null}
                      {oaiAudit.checked_at ? <div className="mt-1 font-mono text-[11px] text-[var(--text-muted)]">{formatTime(oaiAudit.checked_at)}</div> : null}
                    </td>
                    <td className="px-4 py-3.5">
                      <div className="flex flex-wrap items-center gap-1.5"><Badge variant={codexState.variant}>{text(language, codexState.zh, codexState.en)}</Badge>{codex.exportable ? <Badge variant="success">{text(language, '凭证完整', 'Complete')}</Badge> : codexState.value === 'succeeded' ? <Badge variant="warning">{text(language, '凭证不完整', 'Incomplete')}</Badge> : null}</div>
                      <div className={cn('mt-1.5 max-w-80 whitespace-normal text-xs leading-5', codexState.value === 'failed' ? 'text-red-500' : 'text-[var(--text-secondary)]')}>{codex.error || codex.message || '-'}</div>
                      <div className="mt-1 flex flex-wrap gap-x-2 font-mono text-[11px] text-[var(--text-muted)]"><span>{formatTime(codexTime)}</span>{codex.attempt_count ? <span>{text(language, `尝试 ${codex.attempt_count}`, `Attempt ${codex.attempt_count}`)}</span> : null}{codex.task_id ? <span title={String(codex.task_id)}>Task {shortId(codex.task_id)}</span> : null}</div>
                    </td>
                    <td className="px-4 py-3.5">
                      <div className="flex flex-wrap gap-1.5"><Badge variant={item.has_token ? 'success' : mailboxSource === 'icloud' ? 'secondary' : 'danger'}>{item.has_token ? 'Token OK' : 'No token'}</Badge>{mailboxSource === 'icloud' && canCopyFullRow ? <Badge variant="success">iCloud Key OK</Badge> : null}{codex.export_status === 'exported' ? <Badge variant="success">{text(language, '已导出', 'Exported')}</Badge> : codex.export_status === 'unexported' ? <Badge variant="warning">{text(language, '未导出', 'Unexported')}</Badge> : codex.export_status === 'incomplete' ? <Badge variant="warning">{text(language, '凭证不完整', 'Incomplete')}</Badge> : <Badge variant="secondary">{text(language, '未就绪', 'Not ready')}</Badge>}</div>
                      {countValue(codex.exported_count) > 0 ? <div className="mt-1.5 text-xs text-[var(--text-muted)]">{text(language, `累计导出 ${countValue(codex.exported_count)} 次`, `Exported ${countValue(codex.exported_count)} times`)}</div> : null}
                      {codex.exported_at ? <div className="mt-1 font-mono text-[11px] text-[var(--text-muted)]">{formatTime(codex.exported_at)}</div> : null}
                    </td>
                    <td className="px-4 py-3.5 font-mono text-xs text-[var(--text-muted)]">{formatTime(item.updated_at || item.checked_at)}</td>
                    <td className="sticky right-0 bg-[var(--bg-card)] px-4 py-3.5 text-right">
                      <DropdownMenu.Root>
                        <DropdownMenu.Trigger asChild>
                          <button type="button" className="table-action-btn h-8 w-8" aria-label={text(language, '打开账号操作', 'Open account actions')} title={text(language, '账号操作', 'Account actions')}>
                            {rowBusy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Ellipsis className="h-4 w-4" />}
                          </button>
                        </DropdownMenu.Trigger>
                        <DropdownMenu.Portal>
                          <DropdownMenu.Content align="end" sideOffset={6} className="z-50 w-72 rounded-lg border border-[var(--border)] bg-[var(--bg-card)] p-1.5 shadow-2xl">
                            <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{text(language, '账号与订阅', 'Account and subscription')}</DropdownMenu.Label>
                            <AccountActionMenuItem icon={busyAction === `verify-${id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : <ShieldCheck className="h-4 w-4" />} title={text(language, '验证订阅', 'Verify subscription')} description={text(language, '使用账号 AT 实时检测 Free / Plus', 'Check Free / Plus using the account token')} tone="sky" disabled={!item.has_token || Boolean(busyAction)} onSelect={() => { void verifySubscription(item) }} />
                            <AccountActionMenuItem icon={oaiActive || busyAction === `audit-oai-${id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : <ScanSearch className="h-4 w-4" />} title={oaiActive ? text(language, '试用 / 链接检测中', 'Trial / link audit running') : text(language, '检测链接格式', 'Audit link format')} description={text(language, '按当前 AT 检测试用资格及 OAI / CS 链接格式', 'Audit trial eligibility and the OAI / CS link format using the current token')} tone="emerald" disabled={!item.has_token || oaiActive || Boolean(busyAction)} onSelect={() => { void auditOaiChain([Number(id)], `audit-oai-${id}`) }} />
                            <AccountActionMenuItem icon={sessionBusy ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />} title={text(language, '重新获取 AT（无头登录）', 'Refresh AT (headless login)')} description={text(language, '无头登录并更新 AT、Session 与 Cookie', 'Headless sign-in updates the AT, session, and cookies')} tone="emerald" disabled={sessionBusy || Boolean(busyAction)} onSelect={() => { void refreshAccountSession(item) }} />
                            <AccountActionMenuItem icon={codexActive || busyAction === `codex-${id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : retryLabel ? <RotateCcw className="h-4 w-4" /> : <FileKey2 className="h-4 w-4" />} title={codexActive ? text(language, 'Codex 补跑中', 'Codex follow-up running') : retryLabel ? text(language, '重新补跑 Codex', 'Retry Codex follow-up') : text(language, '补跑 Codex', 'Run Codex follow-up')} description={codexActive ? text(language, '页面会自动刷新成功或失败结果', 'The page will refresh the result automatically') : text(language, '把该账号加入 Codex OAuth 补跑队列', 'Queue this account for Codex OAuth')} tone="violet" disabled={codexActive || Boolean(busyAction)} onSelect={() => { void submitCodex([Number(id)], retryLabel, `codex-${id}`) }} />
                            <DropdownMenu.Separator className="my-1 h-px bg-[var(--border)]" />
                            <DropdownMenu.Label className="px-2.5 py-1.5 text-[10px] font-semibold uppercase text-[var(--text-muted)]">{text(language, '复制与导出', 'Copy and export')}</DropdownMenu.Label>
                            <AccountActionMenuItem icon={<Mail className="h-4 w-4" />} title={text(language, '复制邮箱', 'Copy email')} description={text(language, '只复制账号邮箱地址', 'Copy only the account email')} tone="neutral" disabled={!item.email || Boolean(busyAction)} onSelect={() => { void copyAccountMaterial(item, 'email') }} />
                            <AccountActionMenuItem icon={<FileKey2 className="h-4 w-4" />} title={text(language, '复制 Token', 'Copy token')} description={text(language, '复制 ChatGPT Access Token', 'Copy the ChatGPT access token')} tone="amber" disabled={!item.has_token || Boolean(busyAction)} onSelect={() => { void copyAccountMaterial(item, 'token') }} />
                            <AccountActionMenuItem icon={<Clipboard className="h-4 w-4" />} title={mailboxSource === 'icloud' ? text(language, '复制 iCloud 导出行', 'Copy iCloud export row') : text(language, '复制整行', 'Copy full row')} description={mailboxSource === 'icloud' ? text(language, '复制邮箱、取件密钥和接码地址', 'Copy the email, pickup key, and pickup URL') : text(language, '复制邮箱管理器格式的完整凭证', 'Copy the mailbox-manager credential row')} tone="emerald" disabled={!canCopyFullRow || Boolean(busyAction)} onSelect={() => { void copyAccountMaterial(item, 'line') }} />
                            <AccountActionMenuItem icon={busyAction === `confirm-export-${id}` ? <Loader2 className="h-4 w-4 animate-spin" /> : <CheckCircle2 className="h-4 w-4" />} title={accountExported ? text(language, '已确认导出', 'Export confirmed') : text(language, '确认已导出', 'Confirm exported')} description={accountExported ? text(language, '该账号不会再次进入未导出列表', 'This account will not appear in the unexported list again') : text(language, '确认整行凭证已复制，并排除后续重复导出', 'Confirm the full row was copied and prevent duplicate export')} tone="emerald" disabled={accountExported || Boolean(busyAction)} onSelect={() => { void confirmAccountExported(item) }} />
                          </DropdownMenu.Content>
                        </DropdownMenu.Portal>
                      </DropdownMenu.Root>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--border)] px-5 py-3">
          <div className="text-sm text-[var(--text-muted)]">{text(language, `第 ${page}/${totalPages} 页 · 目录共 ${directoryTotal} 个`, `Page ${page}/${totalPages} · ${directoryTotal} in directory`)}</div>
        <div className="flex items-center gap-2"><Button type="button" variant="outline" size="sm" onClick={() => setPage((current) => Math.max(1, current - 1))} disabled={page <= 1 || loading}><ChevronLeft className="mr-1 h-4 w-4" />{text(language, '上一页', 'Previous')}</Button><Button type="button" variant="outline" size="sm" onClick={() => setPage((current) => Math.min(totalPages, current + 1))} disabled={page >= totalPages || loading}>{text(language, '下一页', 'Next')}<ChevronRight className="ml-1 h-4 w-4" /></Button></div>
      </div>
    </Card>
  )

  const renderMailboxDirectory = () => (
    <Card className="overflow-hidden p-0">
      <div className="space-y-3 border-b border-[var(--border)] px-5 py-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]"><Inbox className="h-5 w-5 text-[var(--accent)]" />{text(language, '邮箱库存', 'Mailbox inventory')}</div>
            <div className="mt-1 text-sm text-[var(--text-muted)]">{text(language, `匹配 ${directoryTotal} 个 · 已选择 ${selectedMailboxItems.length} 个`, `${directoryTotal} matches · ${selectedMailboxItems.length} selected`)}</div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" variant="outline" size="sm" onClick={toggleVisible} disabled={directoryItems.length === 0 || Boolean(busyAction)}>{allVisibleSelected ? text(language, '取消当前页', 'Clear page') : text(language, '选择当前页', 'Select page')}</Button>
            <select value={bulkMailStatus} onChange={(event) => setBulkMailStatus(event.target.value as Exclude<MailStatus, 'all'>)} disabled={Boolean(busyAction)} className="control-surface h-8 min-w-28 text-xs" aria-label={text(language, '选中邮箱的目标状态', 'Target status for selected mailboxes')}><option value="available">{text(language, '未使用', 'Available')}</option><option value="used">{text(language, '已使用', 'Used')}</option><option value="failed">{text(language, '待复核', 'Needs review')}</option><option value="disabled">{text(language, '已停用', 'Disabled')}</option></select>
            <Button type="button" size="sm" onClick={updateSelectedMailboxStatus} disabled={selectedMailboxItems.length === 0 || Boolean(busyAction)}>{busyAction === 'mail-status-selected' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <CheckCircle2 className="mr-1.5 h-4 w-4" />}{text(language, `修改状态 (${selectedMailboxItems.length})`, `Update status (${selectedMailboxItems.length})`)}</Button>
            <Button type="button" variant="destructive" size="sm" onClick={() => deleteMailboxes(selectedMailboxItems)} disabled={selectedMailboxItems.length === 0 || Boolean(busyAction)}>{busyAction === 'mail-delete-selected' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Trash2 className="mr-1.5 h-4 w-4" />}{text(language, `删除选中 (${selectedMailboxItems.length})`, `Delete selected (${selectedMailboxItems.length})`)}</Button>
            <Button type="button" variant="outline" size="sm" onClick={() => loadAccounts()} disabled={loading || Boolean(busyAction)}><RefreshCw className={cn('mr-1.5 h-4 w-4', loading && 'animate-spin')} />{text(language, '刷新库存', 'Refresh inventory')}</Button>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          {([
            ['all', text(language, '全部', 'All'), summary.total ?? 0],
            ['available', text(language, '未使用', 'Available'), summary.available ?? 0],
            ['used', text(language, '已使用', 'Used'), summary.used ?? 0],
            ['failed', text(language, '待复核', 'Needs review'), summary.failed ?? 0],
            ['disabled', text(language, '已停用', 'Disabled'), summary.disabled ?? 0],
          ] as const).map(([value, label, count]) => <button key={value} type="button" onClick={() => { setPage(1); setSelected(new Set()); setMailStatus(value) }} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', mailStatus === value ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{label} {count}</button>)}
        </div>
        <div className="grid gap-3 md:grid-cols-[220px_minmax(0,1fr)]">
          <select value={mailPoolSource} onChange={(event) => { setPage(1); setSelected(new Set()); setMailPoolSource(event.target.value as MailPoolSource) }} className="control-surface h-10 text-sm" aria-label={text(language, '筛选邮箱来源', 'Filter mailbox source')}><option value="all">{text(language, '全部来源', 'All sources')}</option><option value="outlook">Outlook</option><option value="generic_api">{text(language, '通用 API', 'Generic API')}</option><option value="icloud">iCloud</option></select>
          <label className="relative block"><Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--text-muted)]" /><input value={filters.search} onChange={(event) => { setSelected(new Set()); updateFilter('search', event.target.value) }} className="control-surface h-10 pl-10 text-sm" placeholder={text(language, '搜索邮箱', 'Search mailboxes')} /></label>
        </div>
      </div>
      <div className="max-h-[460px] overflow-auto">
        {loadError ? <div className="flex min-h-32 items-center justify-center gap-2 p-6 text-sm text-red-500"><AlertCircle className="h-4 w-4" />{loadError}</div> : loading && items.length === 0 ? <div className="flex min-h-32 items-center justify-center gap-2 p-6 text-sm text-[var(--text-muted)]"><Loader2 className="h-4 w-4 animate-spin" />{text(language, '正在读取邮箱库存…', 'Loading mailbox inventory…')}</div> : directoryItems.length === 0 ? <div className="flex min-h-32 items-center justify-center gap-2 p-6 text-sm text-[var(--text-muted)]"><Inbox className="h-4 w-4" />{text(language, '没有符合当前筛选的邮箱。', 'No mailboxes match the current filters.')}</div> : (
          <table className="w-full min-w-[900px] text-sm">
            <thead className="sticky top-0 z-10 bg-[var(--bg-pane)]"><tr className="border-b border-[var(--border)] text-left"><th className="w-12 px-5 py-3"><input type="checkbox" checked={allVisibleSelected} onChange={toggleVisible} aria-label={text(language, '选择当前页', 'Select current page')} /></th><th className="px-5 py-3">{text(language, '邮箱', 'Mailbox')}</th><th className="px-5 py-3">{text(language, '来源', 'Source')}</th><th className="px-5 py-3">{text(language, '状态', 'Status')}</th><th className="px-5 py-3">{text(language, '导入时间', 'Imported')}</th><th className="px-5 py-3 text-right">{text(language, '操作', 'Action')}</th></tr></thead>
            <tbody>{directoryItems.map((item) => {
              const key = mailboxItemKey(item)
              const deleting = busyAction === `mail-delete-${key}`
              return <tr key={key} className="border-b border-[var(--border)]/60 hover:bg-[var(--bg-hover)]"><td className="px-5 py-3.5"><input type="checkbox" checked={selected.has(key)} onChange={() => toggleOne(key)} aria-label={text(language, `选择 ${item.email}`, `Select ${item.email}`)} /></td><td className="px-5 py-3.5 font-medium text-[var(--text-primary)]">{item.email}</td><td className="px-5 py-3.5"><Badge variant="secondary">{item.source === 'icloud' ? 'iCloud' : item.source === 'generic_api' ? text(language, '通用 API', 'Generic API') : 'Outlook'}</Badge></td><td className="px-5 py-3.5"><select value={String(item.status || 'available')} disabled={Boolean(busyAction)} onChange={(event) => updateMailboxStatus(item, event.target.value as Exclude<MailStatus, 'all'>)} className="control-surface h-9 min-w-28 text-sm"><option value="available">{text(language, '未使用', 'Available')}</option><option value="used">{text(language, '已使用', 'Used')}</option><option value="failed">{text(language, '待复核', 'Needs review')}</option><option value="disabled">{text(language, '已停用', 'Disabled')}</option></select></td><td className="px-5 py-3.5 font-mono text-xs text-[var(--text-muted)]">{formatTime(item.imported_at)}</td><td className="px-5 py-3.5 text-right"><Button type="button" variant="ghost" size="sm" className="text-red-600 hover:text-red-700" onClick={() => deleteMailboxes([item])} disabled={Boolean(busyAction)}>{deleting ? <Loader2 className="h-4 w-4 animate-spin" /> : <Trash2 className="h-4 w-4" />}<span className="sr-only">{text(language, `删除 ${item.email}`, `Delete ${item.email}`)}</span></Button></td></tr>
            })}</tbody>
          </table>
        )}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--border)] px-5 py-3"><div className="text-sm text-[var(--text-muted)]">{text(language, `第 ${page}/${totalPages} 页 · 共 ${directoryTotal} 个`, `Page ${page}/${totalPages} · ${directoryTotal} total`)}</div><div className="flex items-center gap-2"><Button type="button" variant="outline" size="sm" onClick={() => setPage((current) => Math.max(1, current - 1))} disabled={page <= 1 || loading}><ChevronLeft className="mr-1 h-4 w-4" />{text(language, '上一页', 'Previous')}</Button><Button type="button" variant="outline" size="sm" onClick={() => setPage((current) => Math.min(totalPages, current + 1))} disabled={page >= totalPages || loading}>{text(language, '下一页', 'Next')}<ChevronRight className="ml-1 h-4 w-4" /></Button></div></div>
    </Card>
  )

  const renderDirectory = () => mode === 'import' ? renderMailboxDirectory() : renderLegacyDirectory()

  return (
    <div className="space-y-5 text-[15px]">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex items-start gap-3">
          <div className="mt-0.5 flex h-11 w-11 items-center justify-center rounded-xl border border-[var(--accent-edge)] bg-[var(--accent-soft)] text-[var(--accent)]"><HeaderIcon className="h-5 w-5" /></div>
          <div><h1 className="text-2xl font-semibold tracking-tight text-[var(--text-primary)]">{text(language, meta.titleZh, meta.titleEn)}</h1><p className="mt-1 max-w-3xl text-[15px] leading-6 text-[var(--text-secondary)]">{text(language, meta.descriptionZh, meta.descriptionEn)}</p></div>
        </div>
        <Badge variant="secondary" className="px-3 py-1 text-xs">SQLite + JSON Backup</Badge>
      </div>

      {mode === 'import' ? (
        <Card className="space-y-5 p-5">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div><div className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]"><Upload className="h-5 w-5 text-[var(--accent)]" />{text(language, '导入配置', 'Import configuration')}</div><p className="mt-1 text-sm text-[var(--text-muted)]">{text(language, '先选择邮箱来源，再粘贴多行素材或选择 TXT 文件。', 'Choose a source, then paste multiple lines or select a TXT file.')}</p></div>
            <div className="flex flex-wrap gap-2"><input ref={fileInputRef} type="file" accept=".txt,.csv,.log" className="hidden" onChange={(event) => handleFile(event.target.files?.[0])} /><Button type="button" variant="outline" onClick={() => fileInputRef.current?.click()}><FileUp className="mr-2 h-4 w-4" />{text(language, '选择文件', 'Choose file')}</Button><Button type="button" onClick={importMailboxes} disabled={busyAction === 'import'}>{busyAction === 'import' ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <MailPlus className="mr-2 h-4 w-4" />}{text(language, `导入 ${previewLines.length} 条`, `Import ${previewLines.length}`)}</Button></div>
          </div>
          <div className="grid gap-3 lg:grid-cols-4">
            <button type="button" onClick={() => { setMailSource('outlook'); localStorage.setItem('account-tools-mail-source', 'outlook') }} className={cn('rounded-xl border p-4 text-left transition-colors', mailSource === 'outlook' ? 'border-[var(--accent)] bg-[var(--accent-soft)]' : 'border-[var(--border)] bg-[var(--bg-input)] hover:bg-[var(--bg-hover)]')}><div className="flex items-center justify-between gap-2"><span className="font-semibold text-[var(--text-primary)]">Outlook</span><div className="flex items-center gap-2"><Badge variant="secondary">4~6 {text(language, '段', 'fields')}</Badge>{mailSource === 'outlook' ? <CheckCircle2 className="h-4 w-4 text-[var(--accent)]" /> : null}</div></div><div className="mt-2 font-mono text-xs leading-5 text-[var(--text-muted)]">email----password----clientId----refreshToken<br />[----accessToken----totpSecret]</div><div className="mt-2 text-xs text-[var(--text-muted)]">{text(language, '分隔符：---- 或 ====', 'Separator: ---- or ====')}</div></button>
            <button type="button" onClick={() => { setMailSource('generic_api'); localStorage.setItem('account-tools-mail-source', 'generic_api') }} className={cn('rounded-xl border p-4 text-left transition-colors', mailSource === 'generic_api' ? 'border-[var(--accent)] bg-[var(--accent-soft)]' : 'border-[var(--border)] bg-[var(--bg-input)] hover:bg-[var(--bg-hover)]')}><div className="flex items-center justify-between gap-2"><span className="font-semibold text-[var(--text-primary)]">{text(language, '通用 API 邮箱', 'Generic API mailbox')}</span><div className="flex items-center gap-2"><Badge variant="secondary">2~4 {text(language, '段', 'fields')}</Badge>{mailSource === 'generic_api' ? <CheckCircle2 className="h-4 w-4 text-[var(--accent)]" /> : null}</div></div><div className="mt-2 font-mono text-xs leading-5 text-[var(--text-muted)]">email----code_url<br />[----access_token----totp_secret]</div><div className="mt-2 text-xs text-[var(--text-muted)]">{text(language, '分隔符：---- 或 ====', 'Separator: ---- or ====')}</div></button>
            <button type="button" onClick={() => { setMailSource('icloud'); localStorage.setItem('account-tools-mail-source', 'icloud') }} className={cn('rounded-xl border p-4 text-left transition-colors', mailSource === 'icloud' ? 'border-[var(--accent)] bg-[var(--accent-soft)]' : 'border-[var(--border)] bg-[var(--bg-input)] hover:bg-[var(--bg-hover)]')}><div className="flex items-center justify-between gap-2"><span className="font-semibold text-[var(--text-primary)]">iCloud</span><div className="flex items-center gap-2"><Badge variant="secondary">2 {text(language, '段', 'fields')}</Badge>{mailSource === 'icloud' ? <CheckCircle2 className="h-4 w-4 text-[var(--accent)]" /> : null}</div></div><div className="mt-2 font-mono text-xs leading-5 text-[var(--text-muted)]">email@icloud.com-access_key</div><div className="mt-2 text-xs text-[var(--text-muted)]">{text(language, '粘贴时也会自动识别该格式', 'This format is also detected automatically')}</div></button>
            <label className={cn('cursor-pointer rounded-xl border p-4 transition-colors', asRegistered ? 'border-emerald-500/50 bg-emerald-500/10' : 'border-[var(--border)] bg-[var(--bg-input)] hover:bg-[var(--bg-hover)]')}>
              <div className="flex items-start gap-3">
                <input type="checkbox" checked={asRegistered} onChange={(event) => setAsRegistered(event.target.checked)} className="mt-1 h-4 w-4 shrink-0 accent-[var(--accent)]" />
                <span className="min-w-0">
                  <span className="flex items-center gap-2 font-semibold text-[var(--text-primary)]">{text(language, '导入后默认视为“注册成功账号”', 'Import as registered accounts')}{asRegistered ? <CheckCircle2 className="h-4 w-4 text-emerald-500" /> : null}</span>
                  <span className="mt-2 block text-sm leading-5 text-[var(--text-muted)]">{asRegistered ? text(language, '邮箱池标记为已用，导入后自动验证订阅并更新 AT 有效性。', 'Mailboxes are marked used, then subscription and AT validity are verified automatically.') : text(language, '未勾选时导入未使用邮箱池，由注册工作台按顺序领取。', 'When unchecked, mailboxes enter the unused pool for registration jobs.')}</span>
                </span>
              </div>
            </label>
          </div>
          {containsIcloudImport ? (
            <label className="block">
              <span className="mb-2 block text-sm font-medium text-[var(--text-secondary)]">iCloud Base URL</span>
              <input
                type="url"
                required
                value={icloudBaseUrl}
                onChange={(event) => setIcloudBaseUrl(event.target.value)}
                className="control-surface"
                placeholder="http://47.77.231.76"
                aria-required="true"
              />
            </label>
          ) : null}
          <div className="grid gap-4 xl:grid-cols-[minmax(0,1.6fr)_minmax(360px,0.8fr)]">
            <label className="block"><span className="mb-2 block text-sm font-medium text-[var(--text-secondary)]">{text(language, '邮箱素材（一行一个）', 'Mailbox material (one per line)')}</span><textarea value={importText} onChange={(event) => setImportText(event.target.value)} className="control-surface control-surface-mono min-h-64 resize-y text-sm leading-6" spellCheck={false} placeholder={mailSource === 'outlook' ? 'EMAIL----PASSWORD----CLIENT_ID----REFRESH_TOKEN' : mailSource === 'icloud' ? 'EMAIL@ICLOUD.COM-ACCESS_KEY' : 'EMAIL----CODE_URL'} /></label>
            <div><div className="mb-2 flex items-center justify-between"><span className="text-sm font-medium text-[var(--text-secondary)]">{text(language, '本地预检', 'Local preflight')}</span><Badge variant={previewLines.some((line) => !line.valid) ? 'warning' : previewLines.length ? 'success' : 'secondary'}>{text(language, `${previewLines.filter((line) => line.valid).length}/${previewLines.length} 格式正常`, `${previewLines.filter((line) => line.valid).length}/${previewLines.length} valid`)}</Badge></div><div className="max-h-64 overflow-auto rounded-lg border border-[var(--border)] bg-[var(--bg-input)]">{previewLines.length === 0 ? <div className="flex min-h-40 items-center justify-center px-4 text-sm text-[var(--text-muted)]">{text(language, '粘贴后在这里检查行数和格式。', 'Paste content to preview rows and formatting.')}</div> : previewLines.slice(0, 100).map((line) => <div key={line.line} className="flex items-center gap-3 border-b border-[var(--border)]/60 px-3 py-2.5 text-sm last:border-0"><span className="w-8 shrink-0 font-mono text-xs text-[var(--text-muted)]">#{line.line}</span>{line.valid ? <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-500" /> : <AlertCircle className="h-4 w-4 shrink-0 text-amber-500" />}<span className="min-w-0 flex-1 truncate text-[var(--text-secondary)]">{line.email}</span><Badge variant={line.valid ? 'secondary' : 'warning'}>{line.fields} fields</Badge></div>)}</div></div>
          </div>
        </Card>
      ) : (
        <Card className="space-y-4 p-5">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div><div className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]"><Filter className="h-5 w-5 text-[var(--accent)]" />{mode === 'codex' ? text(language, '完成库配置与导出', 'Completed library and export') : text(language, '筛选与批量操作', 'Filters and bulk actions')}</div><p className="mt-1 text-sm text-[var(--text-muted)]">{mode === 'codex' ? text(language, '默认只查看补跑成功账号，导出前再根据凭证完整度筛选。', 'Successful follow-ups are shown by default; refine by credential completeness before export.') : text(language, '筛选不会丢失已选账号，批量操作始终以已选列表为准。', 'Changing filters keeps selected accounts; bulk actions use the full selection.')}</p></div>
            <div className="flex flex-wrap items-end gap-2">
              <Button type="button" variant="outline" onClick={() => setSettingsOpen(true)}><Settings2 className="mr-2 h-4 w-4" />{text(language, '补跑参数', 'Follow-up settings')}</Button>
              {mode === 'filter' ? (
                <label className="flex shrink-0 items-center gap-2 text-sm text-[var(--text-secondary)]">
                  <span className="whitespace-nowrap">{text(language, '当前页前 N 个', 'Current page first N')}</span>
                  <input
                    type="number"
                    min={1}
                    max={500}
                    step={1}
                    value={subscriptionCheckCount}
                    onChange={(event) => setSubscriptionCheckCount(Number(event.target.value))}
                    onBlur={() => setSubscriptionCheckCount(Math.max(1, Math.min(Math.trunc(subscriptionCheckCount || 50), 500)))}
                    disabled={Boolean(busyAction)}
                    className="control-surface h-10 w-24 px-3 text-center"
                    aria-label={text(language, '当前页前 N 个账号数量', 'Number of accounts from current page')}
                  />
                </label>
              ) : null}
              <Button type="button" variant="outline" onClick={() => { void refreshPlans('selection') }} disabled={Boolean(busyAction)}>{busyAction === 'refresh-plan' ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}{text(language, '刷新套餐', 'Refresh plans')}</Button>
              {mode === 'filter' ? <Button type="button" variant="outline" onClick={() => { void refreshPlans('page_prefix') }} disabled={Boolean(busyAction) || visibleIds.length === 0}>{busyAction === 'refresh-plan' ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}{text(language, '刷新当前页前 N 个', 'Refresh current page first N')}</Button> : null}
              {mode === 'filter' ? <Button type="button" variant="outline" onClick={() => { void refreshSessions('selection') }} disabled={Boolean(busyAction) || Boolean(sessionRefreshScan?.running)}>{sessionRefreshScan?.running ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}{text(language, '重新获取 AT（无头登录）', 'Refresh AT (headless login)')}</Button> : null}
              {mode === 'filter' ? <Button type="button" variant="outline" onClick={() => { void refreshSessions('page_prefix') }} disabled={Boolean(busyAction) || Boolean(sessionRefreshScan?.running) || visibleIds.length === 0}>{sessionRefreshScan?.running ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}{text(language, '重新获取当前页前 N 个 AT', 'Refresh AT for current page first N')}</Button> : null}
              {mode === 'filter' ? <Button type="button" variant="outline" onClick={() => { void auditOaiChain(Array.from(selected).map(Number), 'audit-oai-selected') }} disabled={Boolean(busyAction) || selected.size === 0}>{busyAction === 'audit-oai-selected' ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ScanSearch className="mr-2 h-4 w-4" />}{text(language, `检测选中账号 (${selected.size})`, `Audit selected (${selected.size})`)}</Button> : null}
              {mode === 'filter' ? <Button type="button" variant="outline" onClick={() => { void copySelectedAccessTokens() }} disabled={Boolean(busyAction) || selected.size === 0}>{busyAction === 'copy-selected-at' ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Copy className="mr-2 h-4 w-4" />}{text(language, `复制已选 AT (${selected.size})`, `Copy selected AT (${selected.size})`)}</Button> : null}
            </div>
          </div>
          {mode === 'filter' && sessionRefreshScan ? (
            <div className="space-y-3 border-y border-[var(--border)] py-3">
              <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                <div className="flex min-w-0 items-center gap-2 text-[var(--text-secondary)]">
                  {sessionRefreshScan.running ? <Loader2 className="h-4 w-4 shrink-0 animate-spin text-[var(--accent)]" /> : <RefreshCw className="h-4 w-4 shrink-0 text-emerald-500" />}
                  <span className="font-medium text-[var(--text-primary)]">{text(language, 'AT 刷新进度', 'AT refresh progress')}</span>
                  <span>{sessionRefreshScan.completed} / {sessionRefreshScan.total}</span>
                </div>
                <span className="max-w-full truncate font-mono text-xs text-[var(--text-muted)]">{sessionRefreshScan.currentEmail || text(language, '等待刷新账号', 'Waiting for an account')}</span>
              </div>
              <div className="h-2 overflow-hidden rounded-full bg-[var(--bg-input)]" role="progressbar" aria-valuemin={0} aria-valuemax={Math.max(1, sessionRefreshScan.total)} aria-valuenow={sessionRefreshScan.completed}>
                <div className="h-full bg-[var(--accent)] transition-[width] duration-300" style={{ width: `${sessionRefreshScan.total ? Math.min(100, sessionRefreshScan.completed / sessionRefreshScan.total * 100) : 0}%` }} />
              </div>
              <div className="flex flex-wrap gap-2">
                <Badge variant="success">{text(language, `AT 成功 ${sessionRefreshScan.succeeded}`, `AT succeeded ${sessionRefreshScan.succeeded}`)}</Badge>
                <Badge variant={sessionRefreshScan.failed ? 'warning' : 'secondary'}>{text(language, `AT 失败 ${sessionRefreshScan.failed}`, `AT failed ${sessionRefreshScan.failed}`)}</Badge>
                <Badge variant="secondary">Free {sessionRefreshScan.plans.free}</Badge>
                <Badge variant="success">Plus {sessionRefreshScan.plans.plus}</Badge>
                <Badge variant="default">Team {sessionRefreshScan.plans.team}</Badge>
                <Badge variant={sessionRefreshScan.subscriptionFailed ? 'warning' : 'secondary'}>{text(language, `订阅验证失败 ${sessionRefreshScan.subscriptionFailed}`, `Subscription failed ${sessionRefreshScan.subscriptionFailed}`)}</Badge>
              </div>
            </div>
          ) : null}
          {mode === 'filter' && subscriptionScan ? (
            <div className="space-y-3 border-y border-[var(--border)] py-3">
              <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                <div className="flex min-w-0 items-center gap-2 text-[var(--text-secondary)]">
                  {subscriptionScan.running ? <Loader2 className="h-4 w-4 shrink-0 animate-spin text-[var(--accent)]" /> : <ShieldCheck className="h-4 w-4 shrink-0 text-emerald-500" />}
                  <span className="font-medium text-[var(--text-primary)]">{text(language, '套餐刷新进度', 'Plan refresh progress')}</span>
                  <span>{subscriptionScan.completed} / {subscriptionScan.total}</span>
                </div>
                <span className="max-w-full truncate font-mono text-xs text-[var(--text-muted)]" title={subscriptionScan.currentEmail}>{subscriptionScan.currentEmail || text(language, '等待刷新账号', 'Waiting for an account')}</span>
              </div>
              <div className="h-2 overflow-hidden rounded-full bg-[var(--bg-input)]" role="progressbar" aria-valuemin={0} aria-valuemax={Math.max(1, subscriptionScan.total)} aria-valuenow={subscriptionScan.completed}>
                <div className="h-full bg-[var(--accent)] transition-[width] duration-300" style={{ width: `${subscriptionScan.total ? Math.min(100, subscriptionScan.completed / subscriptionScan.total * 100) : 0}%` }} />
              </div>
              <div className="flex flex-wrap gap-2">
                <Badge variant="secondary">Free {subscriptionScan.plans.free}</Badge>
                <Badge variant="success">Plus {subscriptionScan.plans.plus}</Badge>
                <Badge variant="default">Team {subscriptionScan.plans.team}</Badge>
                <Badge variant={subscriptionScan.failed ? 'warning' : 'secondary'}>{text(language, `失败 ${subscriptionScan.failed}`, `Failed ${subscriptionScan.failed}`)}</Badge>
                <Badge variant={subscriptionScan.unauthorized ? 'danger' : 'secondary'}>{text(language, `AT 失效 ${subscriptionScan.unauthorized}`, `AT invalid ${subscriptionScan.unauthorized}`)}</Badge>
              </div>
              {subscriptionScan.bannedEmails.length ? <div className="break-words text-xs leading-5 text-red-500">{text(language, '已封禁并从全部工作台剔除：', 'Banned and excluded from all workbenches: ')}{subscriptionScan.bannedEmails.join('、')}</div> : null}
            </div>
          ) : null}
          {renderFilterControls(mode === 'codex')}
          {mode === 'filter' ? <div className="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg-input)] p-3"><span className="mr-1 text-sm font-medium text-[var(--text-secondary)]">{text(language, '链接格式', 'Link format')}</span><button type="button" onClick={() => updateFilter('oaiChainStatus', '')} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', !filters.oaiChainStatus ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{text(language, '全部', 'All')} {summary.total ?? total}</button>{filterOptions.oai_chain_status.map((option) => <button key={option.value} type="button" onClick={() => updateFilter('oaiChainStatus', option.value)} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', filters.oaiChainStatus === option.value ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{accountFilterLabel('oai_chain_status', option, language)} {option.count}</button>)}</div> : null}
          {mode === 'filter' ? <div className="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg-input)] p-3"><span className="mr-1 text-sm font-medium text-[var(--text-secondary)]">Codex</span><button type="button" onClick={() => updateFilter('codexStatus', '')} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', !filters.codexStatus ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{text(language, '全部', 'All')} {summary.total ?? total}</button>{filterOptions.codex_status.map((option) => <button key={option.value} type="button" onClick={() => updateFilter('codexStatus', option.value)} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', filters.codexStatus === option.value ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{accountFilterLabel('codex_status', option, language)} {option.count}</button>)}</div> : <div className="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg-input)] p-3"><span className="mr-1 text-sm font-medium text-[var(--text-secondary)]">{text(language, '凭证完整度', 'Credential readiness')}</span><button type="button" onClick={() => { setPage(1); setReadiness('exportable') }} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', readiness === 'exportable' ? 'border-emerald-500/50 bg-emerald-500/10 text-emerald-500' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{text(language, '可导出', 'Exportable')} {summary.codex_exportable ?? 0}</button><button type="button" onClick={() => { setPage(1); setReadiness('incomplete') }} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', readiness === 'incomplete' ? 'border-amber-500/50 bg-amber-500/10 text-amber-500' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{text(language, '凭证不完整', 'Incomplete')} {summary.codex_incomplete ?? 0}</button><button type="button" onClick={() => { setPage(1); setReadiness('all') }} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', readiness === 'all' ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{text(language, '全部成功', 'All successful')} {summary.codex_succeeded ?? total}</button></div>}
          <div className="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg-input)] p-3"><span className="mr-1 text-sm font-medium text-[var(--text-secondary)]">{text(language, '导出状态', 'Export status')}</span><button type="button" onClick={() => { setPage(1); setCodexExportStatus('all') }} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', codexExportStatus === 'all' ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{text(language, '全部', 'All')} {mode === 'codex' ? summary.codex_exportable ?? 0 : countValue(summary.exported) + countValue(summary.unexported)}</button><button type="button" onClick={() => { setPage(1); setCodexExportStatus('unexported') }} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', codexExportStatus === 'unexported' ? 'border-amber-500/50 bg-amber-500/10 text-amber-500' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{text(language, '未导出', 'Unexported')} {mode === 'codex' ? summary.codex_unexported ?? 0 : summary.unexported ?? 0}</button><button type="button" onClick={() => { setPage(1); setCodexExportStatus('exported') }} className={cn('rounded-lg border px-3 py-1.5 text-sm transition-colors', codexExportStatus === 'exported' ? 'border-emerald-500/50 bg-emerald-500/10 text-emerald-500' : 'border-[var(--border)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{text(language, '已导出', 'Exported')} {mode === 'codex' ? summary.codex_exported ?? 0 : summary.exported ?? 0}</button></div>
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg-pane)] p-3">
            <div className="flex flex-wrap gap-2"><Badge variant="secondary" className="px-3 py-1 text-xs">{text(language, `匹配 ${total}`, `${total} matched`)}</Badge>{filterOptions.plan.map((option) => <Badge key={option.value} variant={option.value === 'plus' ? 'success' : option.value === 'free:eligible' ? 'default' : 'secondary'} className="px-3 py-1 text-xs">{accountFilterLabel('plan', option, language)} {option.count}</Badge>)}<Badge variant={countValue(summary.invalid) ? 'danger' : 'secondary'} className="px-3 py-1 text-xs">{text(language, `失效 ${summary.invalid ?? 0}`, `Invalid ${summary.invalid ?? 0}`)}</Badge><Badge variant="default" className="px-3 py-1 text-xs">{text(language, `已选 ${selected.size}`, `${selected.size} selected`)}</Badge></div>
            <div className="flex flex-wrap items-center gap-2">
              <Button type="button" variant="outline" size="sm" onClick={() => submitCodex(Array.from(selected).map(Number).filter(Number.isFinite))} disabled={busyAction === 'run-codex' || selected.size === 0}>{busyAction === 'run-codex' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <FileKey2 className="mr-1.5 h-4 w-4" />}{text(language, '选中账号补跑', 'Run selected')}</Button>
              <Button type="button" variant="outline" size="sm" onClick={() => submitCodex(selectedFailedIds, true)} disabled={busyAction === 'retry-codex' || selectedFailedIds.length === 0}>{busyAction === 'retry-codex' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <RotateCcw className="mr-1.5 h-4 w-4" />}{text(language, `重跑选中失败 ${selectedFailedIds.length}`, `Retry failures ${selectedFailedIds.length}`)}</Button>
              {mode === 'filter' ? <Button type="button" variant="outline" size="sm" onClick={exportSelectedIcloud} disabled={Boolean(busyAction) || selected.size === 0}>{busyAction === 'export-icloud' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Download className="mr-1.5 h-4 w-4" />}{text(language, `导出所选 iCloud ${selected.size}`, `Export selected iCloud ${selected.size}`)}</Button> : null}
              {mode === 'codex' ? <><div className="flex overflow-hidden rounded-lg border border-[var(--border)]">{(['cpa', 'sub2api', 'json'] as const).map((format) => <button key={format} type="button" onClick={() => setExportFormat(format)} className={cn('px-3 py-2 text-xs font-semibold transition-colors', exportFormat === format ? 'bg-[var(--accent)] text-white' : 'bg-[var(--bg-input)] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]')}>{format === 'sub2api' ? 'Sub2API' : format.toUpperCase()}</button>)}</div><Button type="button" variant="outline" size="sm" onClick={() => exportCodex('selected')} disabled={busyAction.startsWith('export') || selectedExportableCount === 0}>{busyAction === 'export-selected' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Download className="mr-1.5 h-4 w-4" />}{text(language, `导出已选 ${selectedExportableCount}`, `Export selected ${selectedExportableCount}`)}</Button><Button type="button" variant="outline" size="sm" onClick={() => exportCodex('unexported')} disabled={busyAction.startsWith('export') || countValue(summary.codex_unexported) === 0}>{busyAction === 'export-unexported' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Download className="mr-1.5 h-4 w-4" />}{text(language, `一键导出未导出 ${countValue(summary.codex_unexported)}`, `Export unexported ${countValue(summary.codex_unexported)}`)}</Button><Button type="button" size="sm" onClick={() => exportCodex('filtered')} disabled={busyAction.startsWith('export') || readiness === 'incomplete'}>{busyAction === 'export-filtered' ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : exportFormat === 'json' ? <FileJson2 className="mr-1.5 h-4 w-4" /> : <Download className="mr-1.5 h-4 w-4" />}{text(language, '导出全部筛选可用', 'Export all filtered ready')}</Button></> : null}
            </div>
          </div>
        </Card>
      )}

      {mode === 'import' && importResult ? <Card className="p-5"><div className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]"><ShieldCheck className="h-5 w-5 text-emerald-500" />{text(language, '本次导入结果', 'Latest import result')}</div><div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-5">{[
        [text(language, '已解析', 'Parsed'), countValue(importResult.parsed), 'default'],
        [text(language, '新增', 'Inserted'), countValue(importResult.inserted ?? importResult.created), 'success'],
        [text(language, '更新', 'Updated'), countValue(importResult.updated), 'success'],
        [text(language, '跳过', 'Skipped'), countValue(importResult.skipped), 'secondary'],
        [text(language, '异常', 'Errors'), Array.isArray(importResult.errors) ? importResult.errors.length : countValue(importResult.errors), 'warning'],
      ].map(([label, value, variant]) => <div key={String(label)} className="rounded-xl border border-[var(--border)] bg-[var(--bg-input)] p-4"><div className="text-sm text-[var(--text-muted)]">{label}</div><div className="mt-2 text-2xl font-semibold text-[var(--text-primary)]">{value}</div><Badge variant={variant as BadgeVariant} className="mt-2">{label}</Badge></div>)}</div>{importResult.verification ? <div className="mt-4 flex flex-wrap items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg-input)] px-4 py-3 text-sm text-[var(--text-secondary)]">{['queued', 'claimed', 'running'].includes(String(importResult.verification.status || '')) ? <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" /> : <ShieldCheck className="h-4 w-4 text-[var(--accent)]" />}<span>{text(language, '订阅验证', 'Subscription verification')}</span>{['queued', 'claimed', 'running'].includes(String(importResult.verification.status || '')) ? <Badge variant="warning">{text(language, '后台验证中', 'Running')} {countValue(importResult.verification.completed)} / {countValue(importResult.verification.total)}</Badge> : <Badge variant={countValue(importResult.verification.failed) ? 'warning' : 'success'}>{countValue(importResult.verification.success)} / {countValue(importResult.verification.total)}</Badge>}{importResult.verification.plans ? <span className="text-[var(--text-muted)]">Free {countValue(importResult.verification.plans?.free)} · Plus {countValue(importResult.verification.plans?.plus)} · Team {countValue(importResult.verification.plans?.team)}</span> : <span className="text-[var(--text-muted)]">{text(language, '最多 10 路并发', 'Up to 10 concurrent')}</span>}{countValue(importResult.verification.failed) ? <span className="text-amber-500">{text(language, `失败 ${countValue(importResult.verification.failed)}`, `${countValue(importResult.verification.failed)} failed`)}</span> : null}</div> : null}{Array.isArray(importResult.errors) && importResult.errors.length ? <div className="mt-4 max-h-40 overflow-auto rounded-lg border border-amber-500/20 bg-amber-500/10 p-3 text-sm text-amber-500">{importResult.errors.slice(0, 20).map((item: any, index: number) => <div key={index} className="border-b border-amber-500/10 py-1.5 last:border-0">{typeof item === 'string' ? item : `${item?.line ? `#${item.line} ` : ''}${item?.message || item?.error || JSON.stringify(item)}`}</div>)}</div> : null}</Card> : null}

      <ActionLog items={activity} language={language} />

      <div className={mode === 'import' ? 'hidden' : ''}>

      {mode === 'import' ? <Card className="space-y-3 p-5"><div className="flex flex-wrap items-center justify-between gap-3"><div><div className="text-lg font-semibold text-[var(--text-primary)]">{text(language, '邮箱库存', 'Mailbox inventory')}</div><div className="mt-1 text-sm text-[var(--text-muted)]">{text(language, '只查看仍可领取的邮箱，默认按最新导入在前。', 'Only claimable mailboxes are shown, newest imports first.')}</div></div><div className="flex flex-wrap gap-2"><Badge variant="success">{text(language, `未使用 ${summary.available ?? total}`, `${summary.available ?? total} available`)}</Badge><Badge variant="secondary">Outlook {summary.available ?? total}</Badge></div></div><label className="relative block"><Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--text-muted)]" /><input value={filters.search} onChange={(event) => updateFilter('search', event.target.value)} className="control-surface h-11 pl-10 text-[15px]" placeholder={text(language, '搜索未使用邮箱', 'Search unused mailboxes')} /></label></Card> : null}
      </div>
      {renderDirectory()}

      {settingsOpen ? <CodexSettingsDialog value={codexSettings} language={language} onClose={() => setSettingsOpen(false)} onSave={saveCodexSettings} /> : null}
    </div>
  )
}
