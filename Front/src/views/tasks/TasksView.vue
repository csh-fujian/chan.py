<template>
  <div class="page-layout">
    <div class="main-panel">
      <section class="panel reveal reveal--1">
        <div class="panel__head">
          任务中心
          <span class="panel__sub">SSE 实时推送 · 最新在前</span>
          <span class="spacer"></span>
          <span
            class="conn"
            :class="`conn--${connState}`"
            :title="connState === 'offline' ? connDetail || '连接已断开，点击刷新重连' : ''"
          >
            <span class="conn__dot"></span>{{ CONN_LABELS[connState] }}
          </span>
          <button class="btn btn--default btn--sm" type="button" :disabled="loading" @click="refresh">
            <el-icon><Refresh /></el-icon> 刷新
          </button>
        </div>

        <div class="tasks-body">
          <div class="toolbar tasks-toolbar">
            <el-select
              v-model="statusFilter"
              size="small"
              clearable
              placeholder="全部状态"
              style="width: 132px"
            >
              <el-option
                v-for="s in STATUS_OPTIONS"
                :key="s.value"
                :label="s.label"
                :value="s.value"
              />
            </el-select>
            <el-select
              v-model="kindFilter"
              size="small"
              clearable
              placeholder="全部类型"
              style="width: 160px"
            >
              <el-option v-for="k in kindOptions" :key="k.value" :label="k.label" :value="k.value" />
            </el-select>
            <span class="toolbar-hint">共 {{ filteredRuns.length }} 条</span>
            <span class="spacer"></span>
            <span v-if="loadError" class="load-error">{{ loadError }}</span>
          </div>

          <el-table
            v-loading="loading"
            :data="filteredRuns"
            row-key="id"
            stripe
            style="width: 100%"
          >
            <template #empty>
              <div class="empty-state">
                <span class="empty-title">暂无任务记录</span>
                <span class="empty-hint">
                  {{
                    statusFilter || kindFilter
                      ? '当前筛选下没有任务，可清除筛选后重试'
                      : '任务运行后会实时出现在这里'
                  }}
                </span>
              </div>
            </template>

            <el-table-column label="ID" width="78" align="right">
              <template #default="{ row }">
                <span class="mono num">{{ row.id }}</span>
              </template>
            </el-table-column>

            <el-table-column label="类型" min-width="150">
              <template #default="{ row }">
                <div class="cell-kind">
                  <span>{{ kindLabel(row.kind) }}</span>
                  <span v-if="kindLabel(row.kind) !== row.kind" class="cell-kind__code mono">
                    {{ row.kind }}
                  </span>
                </div>
              </template>
            </el-table-column>

            <el-table-column label="状态" width="96" align="center">
              <template #default="{ row }">
                <span class="badge" :class="statusBadgeClass(row.status)">
                  {{ statusLabel(row.status) }}
                </span>
              </template>
            </el-table-column>

            <el-table-column label="进度" width="158">
              <template #default="{ row }">
                <div class="progress-cell">
                  <div class="progress">
                    <div
                      class="progress__bar"
                      :class="[progressTone(row.status), { 'is-static': !isActive(row.status) }]"
                      :style="{ width: `${progressOf(row)}%` }"
                    ></div>
                  </div>
                  <span class="num progress-cell__num">{{ progressOf(row) }}%</span>
                </div>
              </template>
            </el-table-column>

            <el-table-column label="开始时间" width="158" align="center">
              <template #default="{ row }">
                <span class="num dim">{{ fmtTime(row.started_at) }}</span>
              </template>
            </el-table-column>

            <el-table-column label="结束时间" width="158" align="center">
              <template #default="{ row }">
                <span class="num dim">{{ fmtTime(row.ended_at) }}</span>
              </template>
            </el-table-column>

            <el-table-column label="错误" min-width="190">
              <template #default="{ row }">
                <el-tooltip
                  v-if="row.error"
                  :content="row.error"
                  placement="top"
                  :show-after="200"
                >
                  <span class="error-text">{{ truncate(row.error, 48) }}</span>
                </el-tooltip>
                <span v-else class="dim">—</span>
              </template>
            </el-table-column>

            <el-table-column v-if="canManage" label="操作" width="82" align="right">
              <template #default="{ row }">
                <el-button
                  v-if="row.status === 'queued'"
                  link
                  type="danger"
                  size="small"
                  :loading="cancellingId === row.id"
                  @click="onCancel(row)"
                >
                  取消
                </el-button>
                <span v-else class="dim">—</span>
              </template>
            </el-table-column>
          </el-table>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Refresh } from '@element-plus/icons-vue'
import { cancelTask, getTasks, openTaskStream } from '@/api/modules/tasks'
import type { TaskRun } from '@/api/types'
import { useAuthStore } from '@/stores/auth'

/**
 * 任务中心（design D13 / Phase 4 Task 3）。
 * - 初始快照走 GET /api/tasks（本地筛选，与 SSE 全量推送保持一致）；
 * - SSE event: task 按 id upsert，最新在前；页面卸载关闭流；
 * - 取消仅对 queued 且拥有 manage 权限的用户展示。
 */

const auth = useAuthStore()
const canManage = computed(() => auth.hasPerm('manage'))

// ---- 词表 ----
const STATUS_OPTIONS = [
  { value: 'queued', label: '排队中' },
  { value: 'running', label: '运行中' },
  { value: 'succeeded', label: '成功' },
  { value: 'failed', label: '失败' },
  { value: 'cancelled', label: '已取消' },
  { value: 'skipped', label: '跳过' },
]

const KIND_OPTIONS = [
  { value: 'kl_ingest', label: 'K线入库' },
  { value: 'bsp_eod', label: '买卖点日终' },
  { value: 'strategy_eod', label: '策略日终' },
  { value: 'signal_sync', label: '信号同步' },
  { value: 'outcome_eval', label: '结果评估' },
  { value: 'prediction_eval', label: '预测评估' },
  { value: 'alert_eod', label: '收盘预警' },
  { value: 'market_review', label: '大盘复盘' },
  { value: 'news_fetch', label: '新闻采集' },
  { value: 'eod_post', label: '日终链' },
  { value: 'screening', label: '选股' },
]

const STATUS_LABELS: Record<string, string> = Object.fromEntries(
  STATUS_OPTIONS.map((s) => [s.value, s.label]),
)
const KIND_LABELS: Record<string, string> = Object.fromEntries(
  KIND_OPTIONS.map((k) => [k.value, k.label]),
)

function statusLabel(status: string): string {
  return STATUS_LABELS[status] || status || '—'
}

function kindLabel(kind: string): string {
  if (!kind) return '—'
  return KIND_LABELS[kind] || kind
}

/** 未知状态不套状态色，退化为默认徽章 */
function statusBadgeClass(status: string): string {
  switch (status) {
    case 'queued':
      return 'badge--default'
    case 'running':
      return 'badge--accent'
    case 'succeeded':
      return 'badge--success'
    case 'failed':
      return 'badge--rise'
    case 'cancelled':
      return 'badge--disabled'
    case 'skipped':
      return 'badge--default'
    default:
      return 'badge--default'
  }
}

function progressTone(status: string): string {
  switch (status) {
    case 'succeeded':
      return 'is-success'
    case 'failed':
      return 'is-failed'
    case 'cancelled':
      return 'is-muted'
    default:
      return ''
  }
}

function isActive(status: string): boolean {
  return status === 'queued' || status === 'running'
}

function progressOf(row: TaskRun): number {
  const n = Number(row.progress)
  if (!Number.isFinite(n)) return 0
  return Math.max(0, Math.min(100, Math.round(n)))
}

// ---- 连接状态 ----
type ConnState = 'connecting' | 'live' | 'offline'
const CONN_LABELS: Record<ConnState, string> = {
  connecting: '连接中',
  live: '实时',
  offline: '已断开',
}
const connState = ref<ConnState>('connecting')
/** 断流/连接失败原因（悬浮提示用） */
const connDetail = ref('')

// ---- 数据与筛选 ----
const runs = ref<TaskRun[]>([])
const loading = ref(false)
const loadError = ref('')
const statusFilter = ref('')
const kindFilter = ref('')

const filteredRuns = computed(() =>
  runs.value.filter(
    (r) =>
      (!statusFilter.value || r.status === statusFilter.value) &&
      (!kindFilter.value || r.kind === kindFilter.value),
  ),
)

/** 类型选项 = 已知类型 ∪ 台账中出现过的类型（并保留当前筛选值） */
const kindOptions = computed(() => {
  const map = new Map<string, string>(KIND_OPTIONS.map((k) => [k.value, k.label]))
  for (const r of runs.value) {
    if (r.kind && !map.has(r.kind)) map.set(r.kind, r.kind)
  }
  if (kindFilter.value && !map.has(kindFilter.value)) {
    map.set(kindFilter.value, kindFilter.value)
  }
  return [...map.entries()].map(([value, label]) => ({ value, label }))
})

const MAX_ROWS = 500

/** 按 id upsert（SSE 先推快照再推变更，同一 id 会重复到达） */
function upsert(run: TaskRun) {
  const idx = runs.value.findIndex((r) => r.id === run.id)
  if (idx >= 0) {
    runs.value[idx] = { ...runs.value[idx], ...run }
  } else {
    runs.value.push(run)
  }
  runs.value.sort((a, b) => b.id - a.id)
  if (runs.value.length > MAX_ROWS) runs.value.length = MAX_ROWS
}

let unmounted = false

async function load() {
  loading.value = true
  try {
    const data = await getTasks({ limit: 200 })
    if (unmounted) return
    runs.value = [...(data || [])].sort((a, b) => b.id - a.id)
    loadError.value = ''
  } catch {
    // 拦截器已按后端 detail 提示；这里保留表格内的内联提示，避免消息条消失后无迹可循
    if (!unmounted) loadError.value = '任务列表加载失败，可能仅显示实时推送数据'
  } finally {
    loading.value = false
  }
}

// ---- SSE ----
let closeStream: (() => void) | null = null

function stopStream() {
  closeStream?.()
  closeStream = null
}

function startStream() {
  // 先关旧流，避免重复订阅
  stopStream()
  connState.value = 'connecting'
  connDetail.value = ''
  closeStream = openTaskStream(
    (run) => {
      if (unmounted) return
      upsert(run)
    },
    (detail) => {
      if (unmounted) return
      connState.value = 'offline'
      connDetail.value = detail
      stopStream()
    },
    () => {
      if (!unmounted) {
        connState.value = 'live'
        connDetail.value = ''
      }
    },
  )
}

async function refresh() {
  await load()
  // 刷新始终重建流：服务端优雅关闭（done）或看门狗超时后，旧流已不可用
  if (!unmounted) startStream()
}

// ---- 取消 ----
const cancellingId = ref(0)

async function onCancel(row: TaskRun) {
  cancellingId.value = row.id
  try {
    const res = await cancelTask(row.id)
    if (res?.success) {
      row.status = 'cancelled'
      ElMessage.success(`任务 #${row.id} 已取消`)
    } else {
      ElMessage.warning(`任务 #${row.id} 已不在排队状态`)
      await load()
    }
  } catch {
    // 403/503 等错误提示由 client 拦截器展示
  } finally {
    cancellingId.value = 0
  }
}

// ---- 展示辅助 ----
function fmtTime(ts: number | null | undefined): string {
  if (ts == null || !Number.isFinite(ts)) return '—'
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return '—'
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text
}

onMounted(async () => {
  await load()
  if (!unmounted) startStream()
})

onBeforeUnmount(() => {
  unmounted = true
  stopStream()
})
</script>

<style scoped>
.tasks-body {
  padding: var(--sp-lg);
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
}

.tasks-toolbar {
  padding-bottom: var(--sp-sm);
}

.toolbar-hint {
  font-size: 12px;
  color: var(--text-disabled);
}

/* 快照读取失败的内联提示（消息条会消失，这里保留状态） */
.load-error {
  font-size: 12px;
  color: var(--rise);
}

/* 连接指示 */
.conn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}
.conn__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--text-disabled);
  flex-shrink: 0;
}
.conn--live .conn__dot {
  background: var(--fall);
  box-shadow: 0 0 0 3px var(--fall-dim);
}
.conn--live {
  color: var(--fall);
}
.conn--connecting .conn__dot {
  background: var(--warning);
  animation: conn-pulse 1.2s ease-in-out infinite;
}
.conn--connecting {
  color: var(--warning);
}
.conn--offline .conn__dot {
  background: var(--rise);
}
.conn--offline {
  color: var(--rise);
}
@keyframes conn-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}

/* 类型单元格 */
.cell-kind {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}
.cell-kind__code {
  font-size: 11px;
  color: var(--text-disabled);
}

/* 进度 */
.progress-cell {
  display: flex;
  align-items: center;
  gap: 8px;
}
.progress-cell .progress {
  flex: 1;
  height: 4px;
}
.progress-cell__num {
  width: 38px;
  text-align: right;
  font-size: 12px;
  color: var(--text-secondary);
  flex-shrink: 0;
}
.progress__bar.is-success {
  background: var(--fall);
}
.progress__bar.is-failed {
  background: var(--rise);
}
.progress__bar.is-muted {
  background: var(--text-disabled);
}
/* 终态不再播放扫描动效 */
.progress__bar.is-static::after {
  display: none;
}

.empty-hint {
  font-size: 12px;
  color: var(--text-disabled);
}

.mono {
  font-family: var(--font-mono);
}
.num {
  font-variant-numeric: tabular-nums;
}
.dim {
  color: var(--text-disabled);
}
.error-text {
  font-size: 12px;
  color: var(--rise);
  cursor: help;
}
</style>
