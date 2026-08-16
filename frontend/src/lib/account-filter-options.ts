export type AccountFilterOption = {
  value: string
  label?: string
  count: number
}

export type AccountFilterOptions = {
  plan: AccountFilterOption[]
  validity_status: AccountFilterOption[]
  subscription_status: AccountFilterOption[]
  oai_chain_status: AccountFilterOption[]
  codex_status: AccountFilterOption[]
}

export const EMPTY_ACCOUNT_FILTER_OPTIONS: AccountFilterOptions = {
  plan: [],
  validity_status: [],
  subscription_status: [],
  oai_chain_status: [],
  codex_status: [],
}

const LABELS: Record<string, Record<string, [string, string]>> = {
  plan: {
    plus: ['Plus', 'Plus'],
    unknown: ['未识别套餐', 'Unrecognized plan'],
    'free:eligible': ['Free（有试用）', 'Free (trial eligible)'],
    'free:ineligible': ['Free（无试用）', 'Free (not trial eligible)'],
    'free:unknown': ['Free（资格未检测）', 'Free (eligibility not checked)'],
  },
  validity_status: {
    valid: ['有效', 'Valid'],
    invalid: ['失效', 'Invalid'],
    unknown: ['未检测', 'Not checked'],
  },
  subscription_status: {
    succeeded: ['成功', 'Succeeded'],
    failed: ['失败', 'Failed'],
    unverified: ['未验证', 'Unverified'],
  },
  oai_chain_status: {
    oaics: ['OAI 链', 'OAI chain'],
    cs: ['CS 链', 'CS chain'],
    error: ['检测异常', 'Audit error'],
    unverified: ['未检测', 'Not audited'],
  },
  codex_status: {
    succeeded: ['补跑成功', 'Succeeded'],
    failed: ['补跑失败', 'Failed'],
    running: ['补跑中', 'Running'],
    queued: ['等待补跑', 'Queued'],
    not_run: ['未补跑', 'Not run'],
    cancelled: ['已取消', 'Cancelled'],
    interrupted: ['已中断', 'Interrupted'],
    skipped: ['已跳过', 'Skipped'],
    deactivated: ['账号已废', 'Deactivated'],
  },
}

export function normalizeAccountFilterOptions(value: unknown): AccountFilterOptions {
  const source = value && typeof value === 'object' ? value as Record<string, unknown> : {}
  const normalize = (key: keyof AccountFilterOptions): AccountFilterOption[] => {
    const items = Array.isArray(source[key]) ? source[key] : []
    return items.flatMap((item) => {
      if (!item || typeof item !== 'object') return []
      const record = item as Record<string, unknown>
      const optionValue = String(record.value || '').trim()
      if (!optionValue) return []
      return [{
        value: optionValue,
        label: String(record.label || optionValue),
        count: Math.max(0, Number(record.count) || 0),
      }]
    })
  }

  return {
    plan: normalize('plan'),
    validity_status: normalize('validity_status'),
    subscription_status: normalize('subscription_status'),
    oai_chain_status: normalize('oai_chain_status'),
    codex_status: normalize('codex_status'),
  }
}

export function accountFilterLabel(
  group: keyof AccountFilterOptions,
  option: Pick<AccountFilterOption, 'value' | 'label'>,
  language: string,
) {
  const known = LABELS[group]?.[option.value]
  if (known) return language === 'zh-CN' ? known[0] : known[1]
  if (group === 'plan' && option.value.startsWith('free:')) {
    const status = option.value.slice('free:'.length)
    return language === 'zh-CN' ? `Free（${status}）` : `Free (${status})`
  }
  if (group === 'plan' && option.value.includes(':')) {
    return option.value.slice(option.value.indexOf(':') + 1)
  }
  return option.label || option.value
}
