import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import {
  Check,
  CheckCircle2,
  Clipboard,
  ExternalLink,
  Link2,
  Loader2,
  ShieldCheck,
  Square,
  TriangleAlert,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { useI18n } from '@/lib/i18n-context'
import { apiFetch } from '@/lib/utils'

type ProgressState = 'running' | 'done' | 'warning' | 'error'

type ProgressEvent = {
  step: string
  message: string
  state: ProgressState
  details: Record<string, unknown>
}

type ExtractionResult = {
  ok: boolean
  protocol: string | null
  methods: string[]
  zero: boolean
  amount: number | null
  currency: string | null
  provider_url: string | null
  retries: number
  payment_proxy: string | null
  promo_proxy: string | null
  error_code: string | null
  error_message: string | null
}

type TaskSnapshot = {
  id: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled'
  progress: ProgressEvent[]
  result: ExtractionResult | null
}

const TERMINAL_STATUSES = new Set<TaskSnapshot['status']>([
  'succeeded',
  'failed',
  'cancelled',
])

function copy(language: string, zh: string, en: string) {
  return language === 'zh-CN' ? zh : en
}

function statusLabel(language: string, status: TaskSnapshot['status'] | 'submitting') {
  if (status === 'submitting') return copy(language, '提交中', 'Submitting')
  const labels: Record<TaskSnapshot['status'], [string, string]> = {
    queued: ['排队中', 'Queued'],
    running: ['运行中', 'Running'],
    succeeded: ['已完成', 'Completed'],
    failed: ['失败', 'Failed'],
    cancelled: ['已停止', 'Stopped'],
  }
  const [zh, en] = labels[status]
  return copy(language, zh, en)
}

function eventIcon(state: ProgressState) {
  if (state === 'done') return <CheckCircle2 className="h-4 w-4 text-emerald-500" />
  if (state === 'warning') return <TriangleAlert className="h-4 w-4 text-amber-500" />
  if (state === 'error') return <TriangleAlert className="h-4 w-4 text-red-500" />
  return <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
}

export default function GoPayLinkExtractor() {
  const { language } = useI18n()
  const [at, setAt] = useState('')
  const [indonesiaProxy, setIndonesiaProxy] = useState('')
  const [thailandProxy, setThailandProxy] = useState('')
  const [taskId, setTaskId] = useState('')
  const [snapshot, setSnapshot] = useState<TaskSnapshot | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState('')
  const pollRef = useRef<number | null>(null)

  const stopPolling = useCallback(() => {
    if (pollRef.current !== null) {
      window.clearInterval(pollRef.current)
      pollRef.current = null
    }
  }, [])

  const poll = useCallback(async (id: string) => {
    try {
      const next = await apiFetch(`/gopay-link-extractor/tasks/${id}`) as TaskSnapshot
      setSnapshot(next)
      const terminal = TERMINAL_STATUSES.has(next.status)
      if (terminal) {
        setCancelling(false)
        stopPolling()
      }
      return terminal
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : String(requestError))
      stopPolling()
      return true
    }
  }, [stopPolling])

  useEffect(() => () => stopPolling(), [stopPolling])

  const start = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setError('')
    setCopied(false)
    setSubmitting(true)
    setCancelling(false)
    stopPolling()
    try {
      const created = await apiFetch('/gopay-link-extractor/tasks', {
        method: 'POST',
        body: JSON.stringify({
          at,
          indonesia_proxy: indonesiaProxy,
          thailand_proxy: thailandProxy,
        }),
      }) as TaskSnapshot
      setTaskId(created.id)
      setSnapshot(created)
      // Clear sensitive fields as soon as the server has accepted the task.
      setAt('')
      setIndonesiaProxy('')
      setThailandProxy('')
      const terminal = await poll(created.id)
      if (!terminal) {
        pollRef.current = window.setInterval(() => void poll(created.id), 450)
      }
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : String(requestError))
    } finally {
      setSubmitting(false)
    }
  }

  const cancel = async () => {
    if (!taskId || cancelling || !snapshot || TERMINAL_STATUSES.has(snapshot.status)) return
    setCancelling(true)
    try {
      await apiFetch(`/gopay-link-extractor/tasks/${taskId}/cancel`, { method: 'POST' })
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : String(requestError))
      setCancelling(false)
    }
  }

  const providerUrl = snapshot?.result?.provider_url || ''
  const canCancel = Boolean(taskId && snapshot && !TERMINAL_STATUSES.has(snapshot.status))
  const canStart = !submitting && !canCancel

  const copyResult = async () => {
    if (!providerUrl) return
    try {
      await navigator.clipboard.writeText(providerUrl)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1200)
    } catch {
      setError(copy(language, '复制失败，请手动选择链接。', 'Copy failed; select the link manually.'))
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 overflow-y-auto p-4 md:p-6">
      <header className="max-w-3xl">
        <div className="mb-2 flex items-center gap-2 text-xs font-semibold uppercase tracking-[0.16em] text-[var(--accent)]">
          <Link2 className="h-4 w-4" />
          <span>LOCAL FIXTURE</span>
        </div>
        <h1 className="text-2xl font-semibold tracking-tight text-[var(--text-primary)] md:text-3xl">
          {copy(language, '印尼 0 元链接提取器', 'Indonesia zero-value link extractor')}
        </h1>
        <p className="mt-2 text-sm leading-6 text-[var(--text-muted)]">
          {copy(
            language,
            '填写 AT、印尼出口和泰国出口，在本机演示完整状态机。敏感输入只保留在任务运行期间。',
            'Enter an AT plus Indonesia and Thailand exits to run the complete local state machine. Sensitive inputs stay in memory only while the task runs.',
          )}
        </p>
      </header>

      <form onSubmit={(event) => void start(event)} className="grid max-w-5xl gap-4 lg:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)]">
        <Card>
          <CardHeader>
            <CardTitle>{copy(language, '提链输入', 'Extraction inputs')}</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <label className="block text-xs font-medium text-[var(--text-secondary)]" htmlFor="gopay-at">
              AT
              <textarea
                id="gopay-at"
                value={at}
                onChange={(event) => setAt(event.target.value)}
                rows={5}
                minLength={8}
                maxLength={16384}
                autoComplete="off"
                spellCheck={false}
                placeholder={copy(language, '粘贴 AT', 'Paste AT')}
                className="control-surface mt-2 min-h-32 w-full resize-y font-mono text-xs"
              />
            </label>
            <label className="block text-xs font-medium text-[var(--text-secondary)]" htmlFor="gopay-id-proxy">
              {copy(language, '印尼 IP / 代理', 'Indonesia IP / proxy')}
              <input
                id="gopay-id-proxy"
                value={indonesiaProxy}
                onChange={(event) => setIndonesiaProxy(event.target.value)}
                type="text"
                autoComplete="off"
                spellCheck={false}
                placeholder="http://user:pass@host:port?country=ID"
                className="control-surface mt-2 w-full font-mono text-xs"
              />
            </label>
            <label className="block text-xs font-medium text-[var(--text-secondary)]" htmlFor="gopay-th-proxy">
              {copy(language, '泰国 IP / 代理', 'Thailand IP / proxy')}
              <input
                id="gopay-th-proxy"
                value={thailandProxy}
                onChange={(event) => setThailandProxy(event.target.value)}
                type="text"
                autoComplete="off"
                spellCheck={false}
                placeholder="http://user:pass@host:port?country=TH"
                className="control-surface mt-2 w-full font-mono text-xs"
              />
            </label>
            <div className="flex flex-wrap items-center gap-2 pt-1">
              <Button type="submit" disabled={!canStart}>
                {submitting ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ShieldCheck className="mr-2 h-4 w-4" />}
                {submitting
                  ? statusLabel(language, 'submitting')
                  : copy(language, '开始提取', 'Start extraction')}
              </Button>
              <Button type="button" variant="outline" disabled={!canCancel || cancelling} onClick={() => void cancel()}>
                {cancelling ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Square className="mr-2 h-3.5 w-3.5" />}
                {cancelling ? copy(language, '停止中', 'Stopping') : copy(language, '停止', 'Stop')}
              </Button>
              {snapshot && (
                <Badge variant={snapshot.status === 'succeeded' ? 'success' : snapshot.status === 'failed' ? 'danger' : 'secondary'}>
                  {statusLabel(language, snapshot.status)}
                </Badge>
              )}
            </div>
            {error && (
              <div role="alert" className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-400">
                {error}
              </div>
            )}
          </CardContent>
        </Card>

        <Card className="min-h-0">
          <CardHeader className="flex-row items-center justify-between space-y-0">
            <CardTitle>{copy(language, '任务进度', 'Task progress')}</CardTitle>
            <span className="font-mono text-[11px] text-[var(--text-muted)]">
              {taskId ? taskId.slice(0, 10) : '—'}
            </span>
          </CardHeader>
          <CardContent>
            {snapshot?.progress.length ? (
              <div className="space-y-2">
                {snapshot.progress.map((item, index) => (
                  <div key={`${item.step}-${index}`} className="flex gap-2 rounded-lg border border-[var(--border)]/70 bg-[var(--bg-surface)]/40 px-3 py-2">
                    <span className="mt-0.5 shrink-0">{eventIcon(item.state)}</span>
                    <div className="min-w-0">
                      <p className="text-xs text-[var(--text-primary)]">{item.message}</p>
                      {Object.keys(item.details).length > 0 && (
                        <p className="mt-1 break-all font-mono text-[10px] text-[var(--text-muted)]">
                          {JSON.stringify(item.details)}
                        </p>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <div className="flex min-h-40 items-center justify-center rounded-lg border border-dashed border-[var(--border)] text-xs text-[var(--text-muted)]">
                {copy(language, '提交后显示实时步骤。', 'Live steps will appear after submission.')}
              </div>
            )}
          </CardContent>
        </Card>
      </form>

      {snapshot?.result && (
        <Card className="max-w-5xl">
          <CardHeader>
            <CardTitle>{copy(language, '提链结果', 'Extraction result')}</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {[
                [copy(language, '协议', 'Protocol'), snapshot.result.protocol || '—'],
                [copy(language, '支付方式', 'Methods'), snapshot.result.methods.join(' / ') || '—'],
                [copy(language, '金额', 'Amount'), snapshot.result.amount === null ? '—' : `${snapshot.result.amount} ${snapshot.result.currency || ''}`],
                [copy(language, '换 IP 次数', 'IP rotations'), String(snapshot.result.retries)],
              ].map(([label, value]) => (
                <div key={label} className="rounded-lg bg-[var(--bg-surface)] px-3 py-2">
                  <span className="block text-[11px] text-[var(--text-muted)]">{label}</span>
                  <strong className="mt-1 block truncate text-sm text-[var(--text-primary)]" title={value}>{value}</strong>
                </div>
              ))}
            </div>
            {providerUrl ? (
              <div>
                <label className="block text-xs font-medium text-[var(--text-secondary)]" htmlFor="gopay-result-url">
                  {copy(language, '结果链接', 'Result link')}
                </label>
                <div className="mt-2 flex gap-2">
                  <input id="gopay-result-url" value={providerUrl} readOnly className="control-surface min-w-0 flex-1 font-mono text-xs" />
                  <Button type="button" variant="outline" size="icon" onClick={() => void copyResult()} title={copy(language, '复制链接', 'Copy link')}>
                    {copied ? <Check className="h-4 w-4" /> : <Clipboard className="h-4 w-4" />}
                  </Button>
                  <Button type="button" variant="outline" size="icon" onClick={() => window.open(providerUrl, '_blank', 'noopener,noreferrer')} title={copy(language, '打开链接', 'Open link')}>
                    <ExternalLink className="h-4 w-4" />
                  </Button>
                </div>
              </div>
            ) : (
              <div role="status" className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-300">
                {snapshot.result.error_code || 'ERROR'}: {snapshot.result.error_message || copy(language, '任务失败', 'Task failed')}
              </div>
            )}
          </CardContent>
        </Card>
      )}
    </div>
  )
}
