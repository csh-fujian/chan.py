import client from '../client'

// ---------------------------------------------------------------------------
// 企业微信管理接口（/api/wecom/*，design §11.2）
// 读接口 menu:system，写接口 manage；会话读取非管理员只能看自己。
// ---------------------------------------------------------------------------

/** 企微长连接状态（毫秒 epoch；last_error 为发生错误的时间戳，非文案） */
export interface WecomBotStatus {
  state: 'unconfigured' | 'connecting' | 'online' | 'offline' | 'disabled' | string
  last_connected_at: number | null
  last_ping_at: number | null
  last_frame_at: number | null
  reconnect_count: number
  last_error: number | null
}

/** GET /api/wecom/status：连接状态 + 推送任务摘要 */
export interface WecomStatus {
  bot: WecomBotStatus
  push: {
    tasks: number
    last: { key: string; last_run_at: number | null; last_status: string | null }[]
  }
}

// --- Agent 配置 ---
export interface WecomAgent {
  key: string
  name: string
  /** DB 覆盖的提示词；空串 = 沿用注册表默认 */
  system_prompt: string
  default_prompt: string
  enabled: boolean
  tools: string[]
  min_role: string
}

export interface WecomAgentUpdate {
  name?: string
  system_prompt?: string
  enabled?: boolean
}

// --- 推送任务 ---
export interface WecomPushTask {
  id: number
  key: string
  name: string
  /** HH:MM（00:00–23:59） */
  time: string
  trading_day_only: boolean
  target: string
  params: Record<string, unknown>
  enabled: boolean
  last_run_at: number | null
  last_status: string | null
}

export interface WecomPushTaskInput {
  key: string
  name: string
  time: string
  trading_day_only: boolean
  params: Record<string, unknown>
  enabled: boolean
}

export interface WecomPushLog {
  id: number
  task_id: number
  /** YYYY-MM-DD */
  task_date: string
  content: string | null
  /** ok / skipped / error */
  status: string
  detail: string | null
  created_at: number | null
}

/** 立即执行结果：sent / skipped / error + 说明 */
export interface WecomPushRunResult {
  status: string
  detail: string
}

// --- 会话 ---
export interface WecomSession {
  id: number
  user_id: number
  channel: string
  /** open / closed */
  status: string
  last_code: string | null
  last_period: string | null
  created_at: number | null
  last_active_at: number | null
}

export interface WecomMessage {
  id: number
  session_id: number
  user_id: number
  role: string
  channel: string
  msg_type: string
  content: string
  agent: string | null
  intent: string | null
  confidence: number | null
  entities: unknown
  tool_calls: unknown
  tokens_in: number | null
  tokens_out: number | null
  latency_ms: number | null
  /** ok / error / timeout / rate_limited */
  status: string
  error: string | null
  wecom_msg_id: string | null
  req_id: string | null
  created_at: number | null
}

// --- 身份绑定 ---
export interface WecomIdentity {
  user_id: number
  wecom_userid: string
  chat_id?: string
  display_name: string
  username: string
  nickname: string
  role: string
  enabled: boolean
  blocked: boolean
  first_seen_at: number | null
  last_seen_at: number | null
}

// --- 设置 ---
/** 单个角色的限流/超时；null = 不限 */
export interface WecomRoleLimit {
  per_minute: number | null
  per_day: number | null
  llm_timeout: number | null
}

/** GET /api/wecom/settings 合并后的设置对象（router_mode 未设置时缺省，等同 tools） */
export interface WecomSettings {
  default_role: string
  'limit.viewer': WecomRoleLimit
  'limit.trader': WecomRoleLimit
  'limit.admin': WecomRoleLimit
  max_history_turns: number
  router_confidence_min: number
  router_mode?: 'tools' | 'json'
}

// --- 交互日志 ---
export interface WecomLogRecord {
  ts?: string
  level?: string
  user_id?: number
  [key: string]: unknown
}

// ---------------------------------------------------------------------------
// 接口
// ---------------------------------------------------------------------------

export function getStatus() {
  return client.get<unknown, WecomStatus>('/wecom/status')
}

/** 手动重连（bot 未配置 → 409） */
export function reconnect() {
  return client.post<unknown, WecomBotStatus>('/wecom/reconnect')
}

export function getAgents() {
  return client.get<unknown, WecomAgent[]>('/wecom/agents')
}

export function updateAgent(key: string, patch: WecomAgentUpdate) {
  return client.put<unknown, WecomAgent>(`/wecom/agents/${encodeURIComponent(key)}`, patch)
}

export function getPushTasks() {
  return client.get<unknown, WecomPushTask[]>('/wecom/push-tasks')
}

/** 新建（无 id，按 key upsert）或更新（有 id，PUT /push-tasks/{id}） */
export function upsertPushTask(data: WecomPushTaskInput, id?: number) {
  if (id != null) {
    return client.put<unknown, WecomPushTask>(`/wecom/push-tasks/${id}`, data)
  }
  return client.post<unknown, WecomPushTask>('/wecom/push-tasks', data)
}

export function deletePushTask(id: number) {
  return client.delete<unknown, { success: boolean }>(`/wecom/push-tasks/${id}`)
}

export function runPushTask(id: number) {
  return client.post<unknown, WecomPushRunResult>(`/wecom/push-tasks/${id}/run`)
}

export function getPushTaskLogs(id: number, limit = 10) {
  return client.get<unknown, WecomPushLog[]>(`/wecom/push-tasks/${id}/logs`, { params: { limit } })
}

export function getSessions(params?: { user_id?: number; limit?: number }) {
  return client.get<unknown, WecomSession[]>('/wecom/sessions', { params })
}

export function getSessionMessages(sessionId: number) {
  return client.get<unknown, WecomMessage[]>(`/wecom/sessions/${sessionId}/messages`)
}

export function getIdentities() {
  return client.get<unknown, WecomIdentity[]>('/wecom/identities')
}

/** 预绑定/改绑企微 userid 到已有 app_user */
export function bindIdentity(data: { wecom_userid: string; user_id: number; display_name?: string }) {
  return client.post<unknown, Record<string, unknown>>('/wecom/identities', data)
}

export function unbindIdentity(userId: number) {
  return client.delete<unknown, { success: boolean }>(`/wecom/identities/${userId}`)
}

export function setBlocked(userId: number, blocked: boolean) {
  return client.post<unknown, { success: boolean }>(`/wecom/identities/${userId}/blocked`, { blocked })
}

export function getSettings() {
  return client.get<unknown, WecomSettings>('/wecom/settings')
}

/** 批量写设置（可全量可局部；未知键/非法值 → 422） */
export function updateSettings(payload: Partial<WecomSettings>) {
  return client.put<unknown, WecomSettings>('/wecom/settings', payload)
}

export function getLogs(params?: { user_id?: number; date?: string; level?: string; limit?: number }) {
  return client.get<unknown, { items: WecomLogRecord[] }>('/wecom/logs', { params })
}
