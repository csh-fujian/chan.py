import client from '../client'
import { useAuthStore } from '@/stores/auth'
import type { TaskRun } from '@/api/types'

/**
 * 任务运行 API（WebAPI/routers/tasks.py，Task 11）。
 * - GET /api/tasks：运行台账（kind/status 过滤，登录即可读）
 * - GET /api/tasks/stream：SSE（event: task），连接先推最近 50 条，之后推订阅更新
 * - POST /api/tasks/{id}/cancel：取消排队任务（manage 或管理员）
 */

export interface TaskQuery {
  kind?: string
  status?: string
  limit?: number
}

/** 任务运行台账（limit 后端上限 500，默认 50） */
export function getTasks(params: TaskQuery = {}) {
  return client.get<unknown, TaskRun[]>('/tasks', { params })
}

/** 取消排队中的任务（仅 queued 可取消；返回是否成功） */
export function cancelTask(id: number) {
  return client.post<unknown, { success: boolean }>(`/tasks/${id}/cancel`)
}

/**
 * 订阅任务状态 SSE 流，返回关闭函数。
 *
 * 说明：原生 EventSource 无法自定义 `Authorization` 头，后端 `/api/tasks/stream`
 * 只从 header 取 token（`get_current_user`），直接用 EventSource 会 401 并无限重连。
 * 因此与 qa 的 SSE 保持一致，用 fetch + ReadableStream 解析，手动携带 Bearer token。
 */
export function openTaskStream(
  onEvent: (run: TaskRun) => void,
  onError?: (detail: string) => void,
  onOpen?: () => void,
): () => void {
  const auth = useAuthStore()
  const base = import.meta.env.VITE_API_BASE || '/api'
  const controller = new AbortController()
  let closed = false

  const fail = (detail: string) => {
    if (closed) return
    onError?.(detail)
  }

  void (async () => {
    try {
      const res = await fetch(`${base}/tasks/stream`, {
        headers: {
          Accept: 'text/event-stream',
          ...(auth.token ? { Authorization: `Bearer ${auth.token}` } : {}),
        },
        signal: controller.signal,
      })

      if (!res.ok) {
        fail(`任务流连接失败（HTTP ${res.status}）`)
        return
      }
      if (!res.body) {
        fail('响应无内容流')
        return
      }
      if (!closed) onOpen?.()

      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buf = ''

      while (!closed) {
        const { done, value } = await reader.read()
        if (done) break
        buf += decoder.decode(value, { stream: true })
        // SSE 事件以空行分隔（兼容 \r\n\r\n），心跳注释（`: ping`）解析为 null 后忽略
        let sep: number
        while ((sep = findEventSeparator(buf)) >= 0) {
          const raw = buf.slice(0, sep)
          buf = buf.slice(sep + separatorLength(buf, sep))
          const run = parseTaskFrame(raw)
          if (run && !closed) onEvent(run)
        }
      }
    } catch (e) {
      if (e instanceof DOMException && e.name === 'AbortError') return
      fail(e instanceof Error ? e.message : String(e))
    }
  })()

  return () => {
    closed = true
    controller.abort()
  }
}

/** 事件分隔符定位（兼容 \r\n\r\n 与 \n\n） */
function findEventSeparator(buf: string): number {
  const a = buf.indexOf('\n\n')
  const b = buf.indexOf('\r\n\r\n')
  if (a < 0) return b
  if (b < 0) return a
  return Math.min(a, b)
}

function separatorLength(buf: string, sep: number): number {
  return buf.startsWith('\r\n\r\n', sep) ? 4 : 2
}

/** 解析单个 SSE 帧：仅消费 `event: task`，data 为单行 run JSON */
function parseTaskFrame(raw: string): TaskRun | null {
  let eventName = ''
  const dataLines: string[] = []
  for (const line of raw.split(/\r?\n/)) {
    if (line.startsWith('event:')) {
      eventName = line.slice(6).trim()
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).replace(/^ /, ''))
    }
  }
  if (eventName && eventName !== 'task') return null
  if (!dataLines.length) return null
  try {
    return JSON.parse(dataLines.join('\n')) as TaskRun
  } catch {
    console.warn('[openTaskStream] 无法解析 SSE 事件', { raw })
    return null
  }
}
