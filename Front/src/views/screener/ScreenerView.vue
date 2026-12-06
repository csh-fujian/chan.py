<template>
  <div class="page-layout">
    <!-- 左侧：内置策略 + 运行历史 -->
    <aside class="panel sidebar reveal reveal--1">
      <div class="sidebar__head">
        选股
        <span class="spacer"></span>
        <button class="btn btn--ghost btn--sm" title="刷新策略与历史" @click="refreshAll">
          <el-icon><Refresh /></el-icon>
        </button>
      </div>
      <div class="tree">
        <div class="sidebar__group">
          <div class="sidebar__group-label">内置策略</div>
          <div
            v-for="s in strategies"
            :key="s.key"
            class="tree__item"
            :class="{ 'is-active': selectedKey === s.key }"
            :title="s.description"
            @click="selectedKey = s.key"
          >
            <span class="ellipsis">{{ s.name }}</span>
          </div>
          <div v-if="!strategies.length" class="sidebar-empty">
            {{ loadingStrategies ? '加载中…' : '未加载到策略' }}
          </div>
        </div>

        <div class="sidebar__group">
          <div class="sidebar__group-label">运行历史</div>
          <div
            v-for="r in runs"
            :key="r.id"
            class="tree__item run-item"
            :class="{ 'is-active': activeRun?.id === r.id }"
            :title="runTitle(r)"
            @click="openRun(r)"
          >
            <div class="run-item__top">
              <span class="run-item__name">{{ strategyName(r.strategy_key) }}</span>
              <span class="run-item__count">{{ r.item_count }}</span>
            </div>
            <div class="run-item__bottom">
              <span class="run-item__time">{{ r.as_of || fmtDateTime(r.created_at) }}</span>
              <span class="run-status" :class="`run-status--${r.status}`">
                {{ runStatusLabel(r.status) }}
              </span>
            </div>
          </div>
          <div v-if="!runs.length" class="sidebar-empty">
            {{ loadingRuns ? '加载中…' : '暂无运行记录' }}
          </div>
        </div>
      </div>
    </aside>

    <!-- 右侧：策略选择 / 当前运行 / 结果表 -->
    <div class="main-panel">
      <div class="toolbar reveal reveal--2">
        <el-select
          v-model="selectedKey"
          placeholder="选择选股策略"
          style="width: 220px"
          :disabled="loadingStrategies"
        >
          <el-option v-for="s in strategies" :key="s.key" :label="s.name" :value="s.key" />
        </el-select>
        <span class="strategy-desc" :title="currentStrategy?.description">
          {{ currentStrategy?.description || '请选择策略' }}
        </span>
        <span class="spacer"></span>
        <button class="btn btn--default" :disabled="loadingRuns" @click="loadRuns">
          <el-icon><Refresh /></el-icon> 刷新历史
        </button>
        <button
          class="btn btn--primary"
          :disabled="!currentStrategy || polling || !strategies.length"
          @click="runDialogVisible = true"
        >
          <el-icon><VideoPlay /></el-icon> 运行选股
        </button>
      </div>

      <!-- 当前运行状态 -->
      <div v-if="activeRun || polling" class="panel run-banner reveal reveal--2">
        <template v-if="activeRun">
          <div class="run-banner__title">
            <span class="run-banner__name">{{ strategyName(activeRun.strategy_key) }}</span>
            <span class="badge" :class="runBadgeClass(activeRun.status)">
              {{ runStatusLabel(activeRun.status) }}
            </span>
            <span v-if="activeRun.as_of" class="run-banner__meta">交易日 {{ activeRun.as_of }}</span>
            <span class="run-banner__meta">创建 {{ fmtDateTime(activeRun.created_at) }}</span>
            <span v-if="runDuration" class="run-banner__meta">耗时 {{ runDuration }}</span>
          </div>
          <div class="run-banner__sub">
            <span>结果 {{ activeRun.item_count }} 只</span>
            <span v-if="polling" class="run-banner__wait">
              已等待 {{ waitedSec }}s · 每 2 秒自动刷新（最多 60 次）
            </span>
          </div>
          <p v-if="activeRun.status === 'failed'" class="run-banner__error">
            {{ activeRun.error || '选股运行失败' }}
          </p>
        </template>
        <div v-else class="run-banner__title">
          <span class="run-banner__name">正在创建运行记录…</span>
        </div>
        <div v-if="polling" class="progress">
          <div class="progress__bar"></div>
        </div>
      </div>

      <!-- 结果表 -->
      <div class="panel reveal reveal--3">
        <div class="panel__head">
          运行结果
          <span class="panel__sub">匹配 {{ results.length }} 只</span>
          <span class="spacer"></span>
          <button
            class="btn btn--default btn--sm"
            :disabled="selection.length === 0"
            @click="openPromote('watchlist', selection.map((r) => r.code))"
          >
            加入自选{{ selection.length ? `（${selection.length}）` : '' }}
          </button>
          <button
            class="btn btn--default btn--sm"
            :disabled="selection.length === 0"
            @click="openPromote('monitor', selection.map((r) => r.code))"
          >
            加入监控{{ selection.length ? `（${selection.length}）` : '' }}
          </button>
        </div>
        <div class="tbl-wrap" v-loading="loadingRun">
          <el-table
            :data="results"
            row-key="code"
            @selection-change="onSelectionChange"
          >
            <el-table-column type="selection" width="44" />
            <el-table-column label="代码" width="120">
              <template #default="{ row }">
                <span class="mono">{{ row.code }}</span>
              </template>
            </el-table-column>
            <el-table-column label="名称" width="120">
              <template #default="{ row }">
                <span>{{ row.name || '--' }}</span>
              </template>
            </el-table-column>
            <el-table-column label="行业" min-width="150">
              <template #default="{ row }">
                <IndustryBadges v-if="row.industries?.length" :industries="row.industries" />
                <span v-else class="text-disabled">--</span>
              </template>
            </el-table-column>
            <el-table-column label="价格" width="110" align="right">
              <template #default="{ row }">
                <span class="num">{{ fmtPrice(row.price) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="涨跌幅" width="110" align="right">
              <template #default="{ row }">
                <ChangeBadge v-if="row.change_pct != null" :value="row.change_pct" />
                <span v-else class="text-disabled">--</span>
              </template>
            </el-table-column>
            <el-table-column label="评分" width="90" align="right" sortable :sort-by="'score'">
              <template #default="{ row }">
                <span class="num score">{{ fmtScore(row.score) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="理由" min-width="240">
              <template #default="{ row }">
                <span v-if="row.reasons?.length" class="reason-chips">
                  <span v-for="(reason, i) in row.reasons" :key="i" class="badge badge--default">
                    {{ reason }}
                  </span>
                </span>
                <span v-else class="text-disabled">--</span>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="170" align="right">
              <template #default="{ row }">
                <button class="row-action" @click="openPromote('watchlist', [row.code])">
                  加入自选
                </button>
                <button class="row-action" @click="openPromote('monitor', [row.code])">
                  加入监控
                </button>
              </template>
            </el-table-column>
            <template #empty>
              <EmptyState :description="emptyText" />
            </template>
          </el-table>
        </div>
      </div>
    </div>

    <!-- 运行参数弹窗 -->
    <RunDialog
      v-model:visible="runDialogVisible"
      :strategy="currentStrategy"
      @created="onRunCreated"
    />

    <!-- 推广弹窗（加入自选 / 加入监控） -->
    <PromoteDialog
      v-model:visible="promoteVisible"
      :run-id="activeRun?.id ?? null"
      :target="promoteTarget"
      :codes="promoteCodes"
      @done="onPromoteDone"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Refresh, VideoPlay } from '@element-plus/icons-vue'
import IndustryBadges from '@/components/ui/IndustryBadges.vue'
import ChangeBadge from '@/components/ui/ChangeBadge.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RunDialog from './RunDialog.vue'
import PromoteDialog from './PromoteDialog.vue'
import { getRun, getRuns, getStrategies } from '@/api/modules/screener'
import type {
  ScreenerItem,
  ScreenerPromoteResult,
  ScreenerPromoteTarget,
  ScreenerRun,
  ScreenerRunDetail,
  ScreenerRunStatus,
  ScreenerStrategy,
} from '@/api/types'

const POLL_INTERVAL = 2000
const POLL_MAX_TRIES = 60

const strategies = ref<ScreenerStrategy[]>([])
const runs = ref<ScreenerRun[]>([])
const selectedKey = ref('')
const loadingStrategies = ref(false)
const loadingRuns = ref(false)

const activeRun = ref<ScreenerRunDetail | null>(null)
const loadingRun = ref(false)
const selection = ref<ScreenerItem[]>([])

const polling = ref(false)
const waitedSec = ref(0)
let pollingRunId: number | null = null
let pollTries = 0
let pollTimer: ReturnType<typeof setTimeout> | null = null
let waitTimer: ReturnType<typeof setInterval> | null = null

const currentStrategy = computed(
  () => strategies.value.find((s) => s.key === selectedKey.value) || null,
)
const results = computed(() => activeRun.value?.items ?? [])

const runDuration = computed(() => {
  const run = activeRun.value
  if (!run?.finished_at || !run.created_at) return ''
  const sec = Math.max(1, Math.round((run.finished_at - run.created_at) / 1000))
  return `${sec}s`
})

const emptyText = computed(() => {
  if (loadingRun.value) return '加载中…'
  if (!activeRun.value) return '选择策略并运行，或从左侧运行历史查看结果'
  if (activeRun.value.status === 'queued' || activeRun.value.status === 'running') {
    return '选股运行中，结果生成后自动显示'
  }
  if (activeRun.value.status === 'failed') return '本次运行失败，请查看上方错误信息'
  return '本次运行没有匹配到股票'
})

// ---- 数据加载 ----
async function loadStrategies() {
  loadingStrategies.value = true
  try {
    const list = await getStrategies()
    strategies.value = list
    if (!selectedKey.value && list.length > 0) selectedKey.value = list[0].key
  } catch {
    strategies.value = []
  } finally {
    loadingStrategies.value = false
  }
}

async function loadRuns() {
  loadingRuns.value = true
  try {
    runs.value = await getRuns(50)
  } catch {
    runs.value = []
  } finally {
    loadingRuns.value = false
  }
}

function refreshAll() {
  void loadStrategies()
  void loadRuns()
}

// ---- 运行历史 / 详情 ----
async function openRun(run: ScreenerRun) {
  if (polling.value) stopPolling()
  selectedKey.value = run.strategy_key
  loadingRun.value = true
  try {
    activeRun.value = await getRun(run.id)
  } catch {
    // 失败已由拦截器提示
  } finally {
    loadingRun.value = false
  }
}

// ---- 新建运行 + 轮询 ----
function onRunCreated(runId: number) {
  runDialogVisible.value = false
  activeRun.value = null
  void loadRuns()
  startPolling(runId)
}

function startPolling(runId: number) {
  stopPolling()
  polling.value = true
  pollingRunId = runId
  pollTries = 0
  waitedSec.value = 0
  const startedAt = Date.now()
  waitTimer = setInterval(() => {
    waitedSec.value = Math.floor((Date.now() - startedAt) / 1000)
  }, 1000)
  void pollOnce(runId)
}

async function pollOnce(runId: number) {
  if (!polling.value || pollingRunId !== runId) return
  pollTries += 1
  try {
    const detail = await getRun(runId)
    if (!polling.value || pollingRunId !== runId) return
    activeRun.value = detail

    if (detail.status === 'succeeded') {
      stopPolling()
      ElMessage.success(`选股完成，匹配 ${detail.item_count} 只`)
      void loadRuns()
      return
    }
    if (detail.status === 'failed') {
      stopPolling()
      ElMessage.error(detail.error || '选股运行失败')
      void loadRuns()
      return
    }
    if (pollTries >= POLL_MAX_TRIES) {
      stopPolling()
      ElMessage.warning('选股任务仍在运行，请稍后在运行历史中查看结果')
      void loadRuns()
      return
    }
    pollTimer = setTimeout(() => void pollOnce(runId), POLL_INTERVAL)
  } catch {
    // 请求失败（已提示）；停止轮询避免持续报错
    stopPolling()
  }
}

/** 停止轮询与计时（清理定时器，保留当前展示的运行详情） */
function stopPolling() {
  polling.value = false
  pollingRunId = null
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  if (waitTimer) {
    clearInterval(waitTimer)
    waitTimer = null
  }
}

// ---- 推广 ----
const runDialogVisible = ref(false)
const promoteVisible = ref(false)
const promoteTarget = ref<ScreenerPromoteTarget>('watchlist')
const promoteCodes = ref<string[]>([])

function onSelectionChange(rows: ScreenerItem[]) {
  selection.value = rows
}

function openPromote(target: ScreenerPromoteTarget, codes: string[]) {
  if (!activeRun.value) {
    ElMessage.warning('请先运行选股或选择一条运行记录')
    return
  }
  if (codes.length === 0) {
    ElMessage.warning('请先选择要推广的股票')
    return
  }
  promoteTarget.value = target
  promoteCodes.value = [...new Set(codes)]
  promoteVisible.value = true
}

function onPromoteDone(_result: ScreenerPromoteResult) {
  // 推广不改变选股结果本身，无需刷新列表；弹窗内已展示 added/skipped
}

// ---- 展示工具 ----
const STATUS_LABELS: Record<ScreenerRunStatus, string> = {
  queued: '排队中',
  running: '运行中',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
  skipped: '已跳过',
}

const STATUS_BADGES: Record<ScreenerRunStatus, string> = {
  queued: 'badge--default',
  running: 'badge--info',
  succeeded: 'badge--success',
  failed: 'badge--rise',
  cancelled: 'badge--warning',
  skipped: 'badge--default',
}

function runStatusLabel(status: ScreenerRunStatus) {
  return STATUS_LABELS[status] || status
}

function runBadgeClass(status: ScreenerRunStatus) {
  return STATUS_BADGES[status] || 'badge--default'
}

function strategyName(key: string) {
  return strategies.value.find((s) => s.key === key)?.name || key
}

/** 毫秒时间戳 → 本地时间 YYYY-MM-DD HH:mm:ss */
function fmtDateTime(ts: number | null | undefined) {
  if (ts == null) return '--'
  const d = new Date(ts)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(
    d.getHours(),
  )}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

function fmtPrice(v: number | null | undefined) {
  if (v == null) return '--'
  return v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

function fmtScore(v: number | null | undefined) {
  if (v == null) return '--'
  return v.toFixed(2)
}

function runTitle(run: ScreenerRun) {
  const parts = [
    strategyName(run.strategy_key),
    `状态：${runStatusLabel(run.status)}`,
    `创建：${fmtDateTime(run.created_at)}`,
    `结果：${run.item_count} 只`,
  ]
  if (run.error) parts.push(`错误：${run.error}`)
  return parts.join('\n')
}

onMounted(() => {
  void loadStrategies()
  void loadRuns()
})

onBeforeUnmount(() => {
  stopPolling()
})
</script>

<style scoped>
.ellipsis {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.strategy-desc {
  flex: 1;
  min-width: 160px;
  max-width: 520px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: var(--text-secondary);
}
.sidebar-empty {
  padding: 8px 10px;
  font-size: 12px;
  color: var(--text-disabled);
}

/* 运行历史条目：两行紧凑布局 */
.run-item {
  flex-direction: column;
  align-items: stretch;
  justify-content: center;
  gap: 2px;
  height: auto;
  padding: 7px 10px;
  margin: 1px 0;
}
.run-item__top,
.run-item__bottom {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.run-item__name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
}
.run-item__count {
  flex-shrink: 0;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-disabled);
}
.run-item__time {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-disabled);
}
.run-status {
  flex-shrink: 0;
  font-size: 11px;
}
.run-status--queued { color: var(--text-disabled); }
.run-status--running { color: var(--accent-hover); }
.run-status--succeeded { color: var(--fall); }
.run-status--failed { color: var(--rise); }

/* 当前运行状态条 */
.run-banner {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: var(--sp-md) var(--sp-lg);
}
.run-banner__title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.run-banner__name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.run-banner__meta {
  font-size: 12px;
  color: var(--text-secondary);
}
.run-banner__sub {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-md);
  font-size: 12px;
  color: var(--text-secondary);
}
.run-banner__wait {
  color: var(--accent-hover);
  font-family: var(--font-mono);
}
.run-banner__error {
  margin: 0;
  font-size: 12px;
  color: var(--rise);
  word-break: break-all;
}

.score {
  font-weight: 600;
  color: var(--accent-hover);
}
.reason-chips {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
}
.reason-chips .badge {
  height: 20px;
  font-size: 11px;
  padding: 0 8px;
}
</style>
