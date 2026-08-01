import { useEffect, useMemo, useState } from 'react'
import {
  Check,
  ChevronRight,
  CircleDollarSign,
  Eye,
  EyeOff,
  FlaskConical,
  KeyRound,
  MessageSquareText,
  Plus,
  Radio,
  Save,
  Settings2,
  ShieldCheck,
  Smartphone,
  Trash2,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { ProviderField, ProviderOption, ProviderSetting } from '@/lib/config-options'
import { invalidateConfigOptionsCache } from '@/lib/app-data'
import { apiFetch, cn } from '@/lib/utils'
import { useI18n } from '@/lib/i18n-context'

type Props = {
  catalog: ProviderOption[]
  settings: ProviderSetting[]
  onReload: () => Promise<void>
  onCreateCustom?: () => void
}

type Draft = {
  enabled: boolean
  isDefault: boolean
  config: Record<string, string>
  auth: Record<string, string>
}

type TestResult = {
  ok: boolean
  message?: string
  error?: string
  balance?: number
}

type AsyncOption = { value: string; label: string }

function copy(language: string, zh: string, en: string) {
  return language === 'zh-CN' ? zh : en
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function getAsyncItems(data: unknown): unknown[] {
  if (Array.isArray(data)) return data
  if (!isRecord(data)) return []
  for (const key of ['countries', 'services', 'data']) {
    if (Array.isArray(data[key])) return data[key]
  }
  return []
}

function isOn(value: string | boolean | undefined) {
  if (typeof value === 'boolean') return value
  return ['true', '1', 'yes', 'on'].includes(String(value || '').toLowerCase())
}

function sameSmsProvider(left: string | undefined, right: string | undefined) {
  const aliases: Record<string, string> = {
    herosms_api: 'herosms',
    sms_activate_api: 'sms_activate',
    smsbower_api: 'smsbower',
  }
  const normalize = (value: string | undefined) => aliases[String(value || '')] || String(value || '')
  return normalize(left) === normalize(right)
}

function fieldValue(field: ProviderField, draft: Draft) {
  return field.category === 'auth' ? draft.auth[field.key] || '' : draft.config[field.key] || ''
}

function getFieldGroup(field: ProviderField) {
  if (field.category === 'auth' || field.secret || /api.?key|token|secret/i.test(field.key)) return 'auth'
  if (/country|service|price/i.test(field.key)) return 'allocation'
  return 'behavior'
}

function providerAccent(providerKey: string) {
  if (providerKey.includes('bower')) return 'from-violet-500/20 to-fuchsia-500/5 text-violet-400'
  if (providerKey.includes('activate')) return 'from-emerald-500/20 to-teal-500/5 text-emerald-400'
  return 'from-blue-500/20 to-cyan-500/5 text-blue-400'
}

function Toggle({ checked, onChange, disabled }: { checked: boolean; onChange: (value: boolean) => void; disabled?: boolean }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={cn(
        'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full border transition-colors',
        checked ? 'border-[var(--accent)] bg-[var(--accent)]' : 'border-[var(--border)] bg-[var(--chip-bg)]',
        disabled && 'cursor-not-allowed opacity-50',
      )}
    >
      <span className={cn('h-4 w-4 rounded-full bg-white shadow-sm transition-transform', checked ? 'translate-x-[22px]' : 'translate-x-1')} />
    </button>
  )
}

export default function SmsProviderSettings({ catalog, settings, onReload, onCreateCustom }: Props) {
  const { language } = useI18n()
  const defaultSetting = settings.find(item => item.is_default) || settings[0]
  const defaultCatalogKey = catalog.find(item => sameSmsProvider(item.value, defaultSetting?.provider_key))?.value
  const [selectedKey, setSelectedKey] = useState(defaultCatalogKey || catalog[0]?.value || '')
  const [draft, setDraft] = useState<Draft>({ enabled: true, isDefault: false, config: {}, auth: {} })
  const [showSecrets, setShowSecrets] = useState<Record<string, boolean>>({})
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [removing, setRemoving] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [testResult, setTestResult] = useState<TestResult | null>(null)
  const [asyncOptions, setAsyncOptions] = useState<Record<string, AsyncOption[]>>({})
  const [asyncLoading, setAsyncLoading] = useState<Record<string, boolean>>({})

  const selectedProvider = catalog.find(item => item.value === selectedKey) || catalog[0] || null
  const selectedSetting = settings.find(item => sameSmsProvider(item.provider_key, selectedProvider?.value)) || null
  const fields = useMemo(() => selectedProvider?.fields || [], [selectedProvider])

  useEffect(() => {
    const preferredKey = catalog.find(item => sameSmsProvider(item.value, defaultSetting?.provider_key))?.value || catalog[0]?.value || ''
    if ((!selectedKey || !catalog.some(item => item.value === selectedKey)) && preferredKey) {
      setSelectedKey(preferredKey)
    }
  }, [catalog, defaultSetting?.provider_key, selectedKey])

  useEffect(() => {
    setDraft({
      enabled: selectedSetting?.enabled ?? true,
      isDefault: selectedSetting?.is_default ?? settings.length === 0,
      config: { ...(selectedSetting?.config || {}) },
      auth: { ...(selectedSetting?.auth || {}) },
    })
    setNotice('')
    setError('')
    setTestResult(null)
  }, [selectedKey, selectedSetting, settings.length])

  const countryValue = useMemo(() => {
    const field = fields.find(item => /country/i.test(item.key))
    return field ? fieldValue(field, draft) : ''
  }, [draft, fields])

  useEffect(() => {
    let cancelled = false
    const load = async () => {
      for (const field of fields) {
        if (field.type !== 'async-select' || !field.asyncUrl) continue
        setAsyncLoading(current => ({ ...current, [field.key]: true }))
        try {
          const separator = field.asyncUrl.includes('?') ? '&' : '?'
          const url = /service/i.test(field.key) && countryValue
            ? `${field.asyncUrl}${separator}country=${encodeURIComponent(countryValue)}`
            : field.asyncUrl
          const data: unknown = await apiFetch(url)
          const items = getAsyncItems(data)
          const valueKey = field.asyncValueKey || 'value'
          const labelKey = field.asyncLabelKey || 'label'
          const options = items.map(item => {
            if (typeof item !== 'object') return { value: String(item), label: String(item) }
            if (!isRecord(item)) return { value: '', label: '' }
            const value = String(item[valueKey] ?? item.id ?? item.code ?? item.country ?? '')
            const label = String(item[labelKey] ?? item.name ?? item.eng ?? item.title ?? value)
            return { value, label: label && label !== value ? `${label} · ${value}` : value }
          }).filter((item: AsyncOption) => item.value)
          if (!cancelled) setAsyncOptions(current => ({ ...current, [field.key]: options }))
        } catch {
          if (!cancelled) setAsyncOptions(current => ({ ...current, [field.key]: [] }))
        } finally {
          if (!cancelled) setAsyncLoading(current => ({ ...current, [field.key]: false }))
        }
      }
    }
    void load()
    return () => { cancelled = true }
  }, [selectedKey, countryValue, fields, selectedSetting])

  const updateField = (field: ProviderField, value: string) => {
    setDraft(current => field.category === 'auth'
      ? { ...current, auth: { ...current.auth, [field.key]: value } }
      : { ...current, config: { ...current.config, [field.key]: value } })
  }

  const payload = (makeDefault = draft.isDefault) => ({
    id: selectedSetting?.id || undefined,
    provider_type: 'sms',
    provider_key: selectedProvider?.value,
    display_name: selectedSetting?.display_name || selectedProvider?.label || selectedProvider?.value,
    auth_mode: selectedSetting?.auth_mode || selectedProvider?.default_auth_mode || '',
    enabled: draft.enabled,
    is_default: makeDefault,
    config: draft.config,
    auth: draft.auth,
    metadata: selectedSetting?.metadata || {},
  })

  const save = async (makeDefault = draft.isDefault) => {
    if (!selectedProvider) return
    setSaving(true)
    setError('')
    setNotice('')
    try {
      await apiFetch('/provider-settings', {
        method: selectedSetting ? 'PUT' : 'POST',
        body: JSON.stringify(payload(makeDefault)),
      })
      invalidateConfigOptionsCache()
      await onReload()
      setNotice(makeDefault
        ? copy(language, `${selectedProvider.label} 已保存并设为默认接码服务`, `${selectedProvider.label} saved as the default SMS service`)
        : copy(language, `${selectedProvider.label} 配置已保存`, `${selectedProvider.label} settings saved`))
    } catch (e) {
      setError(e instanceof Error ? e.message : copy(language, '保存失败', 'Save failed'))
    } finally {
      setSaving(false)
    }
  }

  const testConnection = async () => {
    if (!selectedProvider) return
    setTesting(true)
    setError('')
    setTestResult(null)
    try {
      const result = await apiFetch('/provider-settings/test', {
        method: 'POST',
        body: JSON.stringify({
          provider_type: 'sms',
          provider_key: selectedProvider.value,
          config: draft.config,
          auth: draft.auth,
        }),
      })
      setTestResult(result)
    } catch (e) {
      setTestResult({ ok: false, error: e instanceof Error ? e.message : copy(language, '连接测试失败', 'Connection test failed') })
    } finally {
      setTesting(false)
    }
  }

  const remove = async () => {
    if (!selectedSetting) return
    const confirmed = window.confirm(copy(language, `确定移除 ${selectedProvider?.label || selectedKey} 的接码配置吗？`, `Remove the SMS configuration for ${selectedProvider?.label || selectedKey}?`))
    if (!confirmed) return
    setRemoving(true)
    setError('')
    try {
      await apiFetch(`/provider-settings/${selectedSetting.id}`, { method: 'DELETE' })
      invalidateConfigOptionsCache()
      await onReload()
      setNotice(copy(language, '接码配置已移除', 'SMS configuration removed'))
    } catch (e) {
      setError(e instanceof Error ? e.message : copy(language, '移除失败', 'Remove failed'))
    } finally {
      setRemoving(false)
    }
  }

  const renderField = (field: ProviderField) => {
    const value = fieldValue(field, draft)
    const options = asyncOptions[field.key] || []
    const secretVisible = showSecrets[field.key]

    if (field.type === 'toggle') {
      const checked = isOn(value)
      return (
        <div key={field.key} className="flex items-start justify-between gap-5 rounded-lg border border-[var(--border-soft)] bg-[var(--bg-hover)] px-3.5 py-3">
          <div>
            <div className="text-sm font-medium text-[var(--text-primary)]">{field.label}</div>
            {field.hint && <p className="mt-1 text-xs leading-5 text-[var(--text-muted)]">{field.hint}</p>}
          </div>
          <Toggle checked={checked} onChange={next => updateField(field, next ? 'true' : 'false')} />
        </div>
      )
    }

    return (
      <label key={field.key} className="block">
        <span className="mb-1.5 flex items-center gap-2 text-xs font-medium text-[var(--text-secondary)]">
          {field.label}
          {field.secret && <ShieldCheck className="h-3.5 w-3.5 text-[var(--text-muted)]" />}
        </span>
        {field.hint && <span className="mb-1.5 block text-xs leading-5 text-[var(--text-muted)]">{field.hint}</span>}
        <div className="relative">
          {field.type === 'textarea' ? (
            <textarea
              value={value}
              placeholder={field.placeholder || ''}
              onChange={event => updateField(field, event.target.value)}
              className="control-surface min-h-28 resize-y"
              autoComplete="off"
            />
          ) : field.type === 'async-select' && (options.length > 0 || asyncLoading[field.key]) ? (
            <select
              className="control-surface appearance-none pr-9"
              value={value}
              disabled={asyncLoading[field.key]}
              onChange={event => updateField(field, event.target.value)}
            >
              <option value="">{asyncLoading[field.key] ? copy(language, '正在加载…', 'Loading…') : field.placeholder || copy(language, '请选择', 'Select')}</option>
              {value && !options.some(item => item.value === value) && <option value={value}>{value}</option>}
              {options.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
            </select>
          ) : (
            <input
              type={field.secret && !secretVisible ? 'password' : 'text'}
              value={value}
              placeholder={field.placeholder || ''}
              onChange={event => updateField(field, event.target.value)}
              className={cn('control-surface', field.secret && 'pr-10')}
              autoComplete={field.secret ? 'new-password' : 'off'}
              data-1p-ignore
              data-lpignore="true"
            />
          )}
          {field.secret && (
            <button
              type="button"
              onClick={() => setShowSecrets(current => ({ ...current, [field.key]: !current[field.key] }))}
              className="absolute right-3 top-1/2 -translate-y-1/2 text-[var(--text-muted)] hover:text-[var(--text-secondary)]"
              aria-label={secretVisible ? copy(language, '隐藏密钥', 'Hide secret') : copy(language, '显示密钥', 'Show secret')}
            >
              {secretVisible ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
            </button>
          )}
        </div>
      </label>
    )
  }

  const groups = [
    { key: 'auth', title: copy(language, '接口凭证', 'API credentials'), description: copy(language, '用于连接接码平台，密钥只保存在本地配置中。', 'Used to connect to the SMS platform. Secrets stay in local configuration.'), icon: KeyRound },
    { key: 'allocation', title: copy(language, '号码分配', 'Number allocation'), description: copy(language, '控制默认国家、服务类型和单次拿号价格。', 'Choose the default country, service, and rental price limit.'), icon: Radio },
    { key: 'behavior', title: copy(language, '使用策略', 'Usage policy'), description: copy(language, '设置号码复用、自动选国及其他运行行为。', 'Configure phone reuse, automatic country selection, and runtime behavior.'), icon: Settings2 },
  ]

  if (!selectedProvider) {
    return <div className="empty-state-panel">{copy(language, '当前没有可用的接码 Provider。', 'No SMS providers are available.')}</div>
  }

  return (
    <div className="grid gap-4 xl:grid-cols-[300px_minmax(0,1fr)]">
      <aside className="space-y-3">
        <div className="rounded-xl border border-[var(--border)] bg-[var(--bg-card)] p-3">
          <div className="mb-3 flex items-center justify-between px-1">
            <div>
              <h3 className="text-sm font-semibold text-[var(--text-primary)]">{copy(language, '接码平台', 'SMS providers')}</h3>
              <p className="mt-0.5 text-xs text-[var(--text-muted)]">{copy(language, `${settings.length} 个已配置`, `${settings.length} configured`)}</p>
            </div>
            <MessageSquareText className="h-4 w-4 text-[var(--text-muted)]" />
          </div>
          <div className="space-y-1.5">
            {catalog.map(provider => {
              const setting = settings.find(item => sameSmsProvider(item.provider_key, provider.value))
              const active = provider.value === selectedProvider.value
              return (
                <button
                  key={provider.value}
                  type="button"
                  onClick={() => setSelectedKey(provider.value)}
                  className={cn(
                    'group flex w-full items-center gap-3 rounded-lg border px-3 py-3 text-left transition-colors',
                    active
                      ? 'border-[var(--accent-edge)] bg-[var(--accent-soft)]'
                      : 'border-transparent hover:border-[var(--border)] hover:bg-[var(--bg-hover)]',
                  )}
                >
                  <span className={cn('flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-gradient-to-br', providerAccent(provider.value))}>
                    <Smartphone className="h-4 w-4" />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="flex items-center gap-2">
                      <span className="truncate text-sm font-medium text-[var(--text-primary)]">{provider.label}</span>
                      {setting?.is_default && <span className="h-1.5 w-1.5 rounded-full bg-[var(--accent)]" />}
                    </span>
                    <span className={cn('mt-0.5 block text-xs', setting?.enabled ? 'text-emerald-500' : 'text-[var(--text-muted)]')}>
                      {setting?.enabled ? copy(language, '已启用', 'Enabled') : setting ? copy(language, '已停用', 'Disabled') : copy(language, '未配置', 'Not configured')}
                    </span>
                  </span>
                  <ChevronRight className={cn('h-4 w-4 text-[var(--text-muted)] transition-transform', active && 'translate-x-0.5 text-[var(--accent)]')} />
                </button>
              )
            })}
          </div>
          {onCreateCustom && (
            <button
              type="button"
              onClick={onCreateCustom}
              className="mt-3 flex w-full items-center justify-center gap-2 rounded-lg border border-dashed border-[var(--border)] px-3 py-2.5 text-xs font-medium text-[var(--text-muted)] hover:border-[var(--accent-edge)] hover:bg-[var(--accent-soft)] hover:text-[var(--accent)]"
            >
              <Plus className="h-3.5 w-3.5" />
              {copy(language, '新增自定义接码 Provider', 'Add custom SMS provider')}
            </button>
          )}
        </div>

        <div className="rounded-xl border border-[var(--border)] bg-[var(--bg-card)] p-4">
          <div className="flex items-center gap-2 text-xs font-medium text-[var(--text-secondary)]">
            <CircleDollarSign className="h-4 w-4 text-[var(--accent)]" />
            {copy(language, '连接测试', 'Connection check')}
          </div>
          <p className="mt-2 text-xs leading-5 text-[var(--text-muted)]">
            {copy(language, '测试只会查询账户余额，不会购买号码或产生费用。', 'The test only checks account balance. It will not rent a number or create charges.')}
          </p>
        </div>
      </aside>

      <section className="overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--bg-card)]">
        <div className="border-b border-[var(--border)] bg-gradient-to-r from-[var(--accent-soft)] to-transparent px-5 py-5 sm:px-6">
          <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
            <div className="flex min-w-0 items-start gap-3.5">
              <span className={cn('flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br', providerAccent(selectedProvider.value))}>
                <Smartphone className="h-5 w-5" />
              </span>
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-base font-semibold text-[var(--text-primary)]">{selectedProvider.label}</h2>
                  {selectedSetting?.is_default && <Badge variant="default">{copy(language, '当前默认', 'Default')}</Badge>}
                  <Badge variant={selectedSetting ? (draft.enabled ? 'success' : 'warning') : 'secondary'}>
                    {selectedSetting ? (draft.enabled ? copy(language, '已启用', 'Enabled') : copy(language, '已停用', 'Disabled')) : copy(language, '待配置', 'Setup required')}
                  </Badge>
                </div>
                <p className="mt-1 max-w-2xl text-xs leading-5 text-[var(--text-muted)]">{selectedProvider.description || copy(language, '配置此接码服务的认证和号码策略。', 'Configure authentication and number allocation for this SMS service.')}</p>
              </div>
            </div>
            <div className="flex items-center gap-3 rounded-lg border border-[var(--border)] bg-[var(--bg-card)]/80 px-3 py-2">
              <div>
                <div className="text-xs font-medium text-[var(--text-primary)]">{copy(language, '启用服务', 'Enable service')}</div>
                <div className="text-[11px] text-[var(--text-muted)]">{copy(language, '允许任务自动使用', 'Allow automatic use')}</div>
              </div>
              <Toggle checked={draft.enabled} onChange={value => setDraft(current => ({ ...current, enabled: value, isDefault: value ? current.isDefault : false }))} />
            </div>
          </div>
        </div>

        <div className="space-y-5 p-5 sm:p-6">
          {(error || notice) && (
            <div className={cn(
              'rounded-lg border px-3.5 py-3 text-sm',
              error ? 'border-red-500/20 bg-red-500/10 text-red-500' : 'border-emerald-500/20 bg-emerald-500/10 text-emerald-500',
            )}>
              {error || notice}
            </div>
          )}

          {testResult && (
            <div className={cn(
              'flex items-start gap-3 rounded-lg border px-3.5 py-3',
              testResult.ok ? 'border-emerald-500/20 bg-emerald-500/10' : 'border-red-500/20 bg-red-500/10',
            )}>
              <span className={cn('mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full', testResult.ok ? 'bg-emerald-500/15 text-emerald-500' : 'bg-red-500/15 text-red-500')}>
                {testResult.ok ? <Check className="h-3.5 w-3.5" /> : <Radio className="h-3.5 w-3.5" />}
              </span>
              <div>
                <div className={cn('text-sm font-medium', testResult.ok ? 'text-emerald-500' : 'text-red-500')}>
                  {testResult.ok ? copy(language, '连接成功', 'Connection successful') : copy(language, '连接失败', 'Connection failed')}
                </div>
                <div className="mt-0.5 text-xs leading-5 text-[var(--text-secondary)]">
                  {testResult.ok && typeof testResult.balance === 'number'
                    ? copy(language, `当前余额：${testResult.balance}`, `Current balance: ${testResult.balance}`)
                    : testResult.ok ? testResult.message : testResult.error}
                </div>
              </div>
            </div>
          )}

          {groups.map(group => {
            const groupFields = fields.filter(field => getFieldGroup(field) === group.key)
            if (groupFields.length === 0) return null
            const Icon = group.icon
            return (
              <div key={group.key} className="rounded-xl border border-[var(--border)] bg-[var(--bg-pane)]/40 p-4 sm:p-5">
                <div className="mb-4 flex items-start gap-3">
                  <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent)]">
                    <Icon className="h-4 w-4" />
                  </span>
                  <div>
                    <h3 className="text-sm font-semibold text-[var(--text-primary)]">{group.title}</h3>
                    <p className="mt-0.5 text-xs leading-5 text-[var(--text-muted)]">{group.description}</p>
                  </div>
                </div>
                <div className="grid gap-4 md:grid-cols-2">
                  {groupFields.map(field => (
                    <div key={field.key} className={field.type === 'toggle' ? 'md:col-span-2' : ''}>{renderField(field)}</div>
                  ))}
                </div>
              </div>
            )
          })}

          {fields.length === 0 && (
            <div className="empty-state-panel">{copy(language, '这个 Provider 没有额外配置字段。', 'This provider has no additional settings.')}</div>
          )}
        </div>

        <div className="flex flex-col-reverse gap-2 border-t border-[var(--border)] bg-[var(--bg-pane)]/35 px-5 py-4 sm:flex-row sm:items-center sm:justify-between sm:px-6">
          <div>
            {selectedSetting && (
              <Button variant="ghost" size="sm" onClick={remove} disabled={removing} className="text-red-500 hover:bg-red-500/10 hover:text-red-500">
                <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                {removing ? copy(language, '正在移除…', 'Removing…') : copy(language, '移除配置', 'Remove configuration')}
              </Button>
            )}
          </div>
          <div className="flex flex-col gap-2 sm:flex-row">
            {!selectedSetting?.is_default && (
              <Button variant="outline" onClick={() => void save(true)} disabled={saving || !draft.enabled}>
                <Radio className="mr-2 h-4 w-4" />
                {copy(language, '保存并设为默认', 'Save as default')}
              </Button>
            )}
            <Button variant="outline" onClick={testConnection} disabled={testing || fields.length === 0}>
              <FlaskConical className="mr-2 h-4 w-4" />
              {testing ? copy(language, '正在测试…', 'Testing…') : copy(language, '测试连接', 'Test connection')}
            </Button>
            <Button onClick={() => void save()} disabled={saving}>
              <Save className="mr-2 h-4 w-4" />
              {saving ? copy(language, '正在保存…', 'Saving…') : copy(language, '保存设置', 'Save settings')}
            </Button>
          </div>
        </div>
      </section>
    </div>
  )
}
