import type {
  AlertNotification,
  AlertRule,
  AlertRulePayload,
  AlertTestResult,
  AlertTrigger,
} from '@/api/types'

/**
 * 预警 mock 数据（VITE_USE_MOCK=false 时不参与运行，仅保证类型与真实契约同步）。
 * 真实接口见 WebAPI/routers/alerts.py。
 */
export const alertRules: AlertRule[] = [
  {
    id: 1,
    name: '平安银行价格突破',
    owner_user_id: 1,
    market: 'cn',
    code: 'sz.000001',
    codes: ['sz.000001'],
    stock_name: '平安银行',
    kl_type: 'D',
    rule_type: 'price_above',
    params: { threshold: 12 },
    condition: '价格上穿 12.00',
    enabled: true,
    cooldown_minutes: 240,
    max_triggers_per_day: 3,
    trigger_count: 3,
    last_triggered_at: Date.now() - 3600000,
    created_at: Date.now() - 86400000 * 7,
  },
  {
    id: 2,
    name: '贵州茅台量比异动',
    owner_user_id: 1,
    market: 'cn',
    code: 'sh.600519',
    codes: ['sh.600519'],
    stock_name: '贵州茅台',
    kl_type: 'D',
    rule_type: 'volume_ratio',
    params: { threshold: 2 },
    condition: '量比 ≥ 2.00',
    enabled: true,
    cooldown_minutes: 240,
    max_triggers_per_day: 3,
    trigger_count: 1,
    last_triggered_at: null,
    created_at: Date.now() - 86400000 * 3,
  },
  {
    id: 3,
    name: '新买卖点提醒',
    owner_user_id: 1,
    market: 'cn',
    code: '',
    codes: [],
    stock_name: '全部股票',
    kl_type: 'D',
    rule_type: 'bsp_new',
    params: { types: ['1', '2'], min_score: 60 },
    condition: '新买卖点',
    enabled: false,
    cooldown_minutes: 240,
    max_triggers_per_day: 3,
    trigger_count: 0,
    last_triggered_at: null,
    created_at: Date.now() - 86400000 * 14,
  },
]

export const alertNotifications: AlertNotification[] = [
  {
    id: 1,
    user_id: 1,
    event_type: '',
    title: '预警触发：sz.000001 平安银行价格突破',
    body: '**平安银行价格突破**\n\n- 代码：sz.000001\n- 条件：价格上穿 12.00\n- 触发：价格 12.10 高于阈值 12.00',
    ref_type: 'alert_rule',
    ref_id: '1',
    read_at: null,
    created_at: Date.now() - 3600000,
  },
  {
    id: 2,
    user_id: 1,
    event_type: '',
    title: '预警触发：sh.600519 贵州茅台量比异动',
    body: '**贵州茅台量比异动**\n\n- 代码：sh.600519\n- 条件：量比 ≥ 2.00\n- 触发：量比 2.35 ≥ 阈值 2.00',
    ref_type: 'alert_rule',
    ref_id: '2',
    read_at: Date.now() - 7200000,
    created_at: Date.now() - 86400000,
  },
]

export const alertTriggers: AlertTrigger[] = [
  {
    id: 1,
    rule_id: 1,
    code: 'sz.000001',
    triggered_at: Date.now() - 3600000,
    snapshot: { price: 12.1, threshold: 12, date: '2026-12-05' },
    message: '价格 12.10 高于阈值 12.00',
    dedup_key: '1:sz.000001:12.1',
  },
]

let nextRuleId = 4
let nextNotiId = 3

export function addRule(r: AlertRulePayload): AlertRule {
  const codes = r.codes?.length ? [...r.codes] : r.code ? [r.code] : []
  const rule: AlertRule = {
    id: nextRuleId++,
    name: r.name,
    owner_user_id: 1,
    market: r.market || 'cn',
    code: r.code || codes[0] || '',
    codes,
    stock_name: codes[0] || '全部股票',
    kl_type: r.kl_type || 'D',
    rule_type: r.rule_type,
    params: r.params || {},
    condition: r.rule_type,
    enabled: r.enabled ?? true,
    cooldown_minutes: r.cooldown_minutes ?? 240,
    max_triggers_per_day: r.max_triggers_per_day ?? 3,
    trigger_count: 0,
    last_triggered_at: null,
    created_at: Date.now(),
  }
  alertRules.push(rule)
  return rule
}

export function updateRule(id: number, patch: Partial<AlertRulePayload>): AlertRule | null {
  const idx = alertRules.findIndex((r) => r.id === id)
  if (idx < 0) return null
  alertRules[idx] = { ...alertRules[idx], ...patch } as AlertRule
  return alertRules[idx]
}

export function removeRule(id: number) {
  const idx = alertRules.findIndex((r) => r.id === id)
  if (idx >= 0) alertRules.splice(idx, 1)
}

export function setRuleEnabled(id: number, enabled: boolean): AlertRule | null {
  const rule = alertRules.find((r) => r.id === id)
  if (!rule) return null
  rule.enabled = enabled
  return rule
}

export function testRuleMock(id: number): AlertTestResult {
  const rule = alertRules.find((r) => r.id === id)
  if (!rule) return { triggered: false, reason: '规则不存在', quote: null }
  return {
    triggered: false,
    reason: `${rule.code || '股票'}：mock 环境不可试算`,
    quote: null,
  }
}

export function listTriggersMock(ruleId: number): AlertTrigger[] {
  return alertTriggers.filter((t) => t.rule_id === ruleId)
}

export function addNotification(n: Omit<AlertNotification, 'id'>): AlertNotification {
  const item = { ...n, id: nextNotiId++ }
  alertNotifications.unshift(item)
  return item
}

export function markRead(id: number) {
  const n = alertNotifications.find((n) => n.id === id)
  if (n) n.read_at = Date.now()
}

export function markAllRead() {
  alertNotifications.forEach((n) => (n.read_at = n.read_at ?? Date.now()))
}
