<template>
  <div class="page-layout">
    <div class="main-panel">
      <div class="signals-page">
        <!-- 筛选栏：类别/状态/类型/代码/周期/日期/最低评分 -->
        <div class="toolbar reveal reveal--1">
          <el-select
            v-model="query.kind"
            placeholder="类别"
            clearable
            style="width: 110px"
          >
            <el-option
              v-for="item in KIND_OPTIONS"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
          <el-select
            v-model="query.status"
            placeholder="状态"
            clearable
            style="width: 110px"
          >
            <el-option
              v-for="item in STATUS_OPTIONS"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
          <el-input
            v-model="query.type"
            placeholder="类型（如 1B / w_bottom）"
            clearable
            style="width: 190px"
          />
          <el-input
            v-model="query.code"
            placeholder="股票代码"
            clearable
            style="width: 140px"
            @keyup.enter="onQuery"
          />
          <el-select
            v-model="query.kl_type"
            placeholder="周期"
            clearable
            style="width: 100px"
          >
            <el-option
              v-for="item in KL_OPTIONS"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
          <el-date-picker
            v-model="dateRange"
            type="daterange"
            value-format="YYYY-MM-DD"
            start-placeholder="开始日期"
            end-placeholder="结束日期"
            unlink-panels
            clearable
            style="width: 240px"
          />
          <el-input-number
            v-model="query.min_score"
            :min="0"
            :max="100"
            :step="5"
            :controls="false"
            placeholder="最低评分"
            style="width: 110px"
          />
          <button class="btn btn--primary" @click="onQuery">查询</button>
          <button class="btn btn--default" @click="onReset">重置</button>
        </div>

        <div class="panel reveal reveal--2">
          <div class="tbl-wrap" v-loading="loading">
            <el-table
              :data="rows"
              row-key="id"
              empty-text="暂无信号记录"
              @row-click="onRowClick"
            >
              <el-table-column label="首次出现" width="140">
                <template #default="{ row }">
                  <span class="num dim">{{ fmtDateTime(row.first_seen_at) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="代码 / 类别" min-width="150">
                <template #default="{ row }">
                  <div class="cell-stock">
                    <span class="nm mono">{{ row.code }}</span>
                    <span class="cd">{{ kindLabel(row.kind) }}</span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="类型" min-width="110">
                <template #default="{ row }">
                  <span class="badge badge--default">{{ row.type || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="方向" width="76" align="center">
                <template #default="{ row }">
                  <span class="badge" :class="directionClass(row.direction)">
                    {{ directionLabel(row.direction) }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="周期" width="80" align="center">
                <template #default="{ row }">
                  <span class="num">{{ klLabel(row.kl_type) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="评分" width="80" align="right" class-name="col-num">
                <template #default="{ row }">
                  <span class="num">{{ fmtScore(row.grade_score) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="86" align="center">
                <template #default="{ row }">
                  <span class="badge" :class="statusClass(row.status)">
                    {{ statusLabel(row.status) }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="1日收益 / 超额" width="118" align="right" class-name="col-num">
                <template #default="{ row }">
                  <div class="outcome-cell">
                    <span class="num" :class="pctClass(outcomeOf(row, 1)?.return_pct)">
                      {{ fmtPct(outcomeOf(row, 1)?.return_pct) }}
                    </span>
                    <span class="num sub" :class="pctClass(outcomeOf(row, 1)?.excess_pct)">
                      超额 {{ fmtPct(outcomeOf(row, 1)?.excess_pct) }}
                    </span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="5日收益 / 超额" width="118" align="right" class-name="col-num">
                <template #default="{ row }">
                  <div class="outcome-cell">
                    <span class="num" :class="pctClass(outcomeOf(row, 5)?.return_pct)">
                      {{ fmtPct(outcomeOf(row, 5)?.return_pct) }}
                    </span>
                    <span class="num sub" :class="pctClass(outcomeOf(row, 5)?.excess_pct)">
                      超额 {{ fmtPct(outcomeOf(row, 5)?.excess_pct) }}
                    </span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="70" align="right">
                <template #default="{ row }">
                  <el-button link type="primary" size="small" @click.stop="onRowClick(row)">
                    详情
                  </el-button>
                </template>
              </el-table-column>
              <template #empty>
                <EmptyState description="暂无信号，请调整筛选条件" />
              </template>
            </el-table>
          </div>
          <div v-if="total > 0" class="pager">
            <el-pagination
              v-model:current-page="query.page"
              v-model:page-size="query.page_size"
              :total="total"
              :page-sizes="[20, 50, 100]"
              layout="total, sizes, prev, pager, next, jumper"
              background
              @current-change="loadList"
              @size-change="onSizeChange"
            />
          </div>
        </div>
      </div>
    </div>

    <SignalDetailDrawer
      v-model:visible="drawerVisible"
      :event-id="activeId"
      @changed="loadList"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, onMounted } from 'vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import SignalDetailDrawer from './SignalDetailDrawer.vue'
import { getSignals } from '@/api/modules/signals'
import type { SignalEvent, SignalOutcome } from '@/api/types'

const KIND_OPTIONS = [
  { value: 'bsp', label: '买卖点' },
  { value: 'pattern', label: '形态' },
  { value: 'strategy', label: '策略' },
  { value: 'monitor', label: '监控' },
]

const STATUS_OPTIONS = [
  { value: 'active', label: '活跃' },
  { value: 'closed', label: '已关闭' },
  { value: 'invalidated', label: '已失效' },
]

const KL_OPTIONS = [
  { value: 'D', label: '日线' },
  { value: '60m', label: '60分钟' },
  { value: '30m', label: '30分钟' },
  { value: '5m', label: '5分钟' },
  { value: 'W', label: '周线' },
  { value: 'M', label: '月线' },
]

/** kl_type 展示映射：兼容前端词表与后端 DuckDB 枚举名（K_DAY 等 legacy 值） */
const KL_LABELS: Record<string, string> = {
  D: '日线',
  W: '周线',
  M: '月线',
  '60m': '60分钟',
  '30m': '30分钟',
  '15m': '15分钟',
  '5m': '5分钟',
  '1m': '1分钟',
  '1h': '60分钟',
  K_DAY: '日线',
  K_WEEK: '周线',
  K_MON: '月线',
  K_60M: '60分钟',
  K_30M: '30分钟',
  K_15M: '15分钟',
  K_5M: '5分钟',
  K_1M: '1分钟',
  '1d': '日线',
  '1w': '周线',
  '1M': '月线',
}

const query = reactive({
  kind: '',
  status: '',
  type: '',
  code: '',
  kl_type: '',
  min_score: undefined as number | undefined,
  page: 1,
  page_size: 20,
})

const dateRange = ref<[string, string] | null>(null)
const rows = ref<SignalEvent[]>([])
const total = ref(0)
const loading = ref(false)

async function loadList() {
  loading.value = true
  try {
    const res = await getSignals({
      kind: query.kind || undefined,
      status: query.status || undefined,
      type: query.type || undefined,
      code: query.code || undefined,
      kl_type: query.kl_type || undefined,
      date_from: dateRange.value?.[0] || undefined,
      date_to: dateRange.value?.[1] || undefined,
      min_score: query.min_score,
      page: query.page,
      page_size: query.page_size,
    })
    rows.value = res.items || []
    total.value = res.total || 0
  } catch (e) {
    console.warn('[SignalsView.loadList] 信号查询失败', e)
    rows.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

function onQuery() {
  query.page = 1
  loadList()
}

function onReset() {
  Object.assign(query, {
    kind: '',
    status: '',
    type: '',
    code: '',
    kl_type: '',
    min_score: undefined,
    page: 1,
    page_size: 20,
  })
  dateRange.value = null
  loadList()
}

function onSizeChange() {
  query.page = 1
  loadList()
}

onMounted(loadList)

// ---- 详情抽屉 ----
const drawerVisible = ref(false)
const activeId = ref<number | null>(null)

function onRowClick(row: SignalEvent) {
  activeId.value = row.id
  drawerVisible.value = true
}

// ---- 展示辅助 ----
function kindLabel(kind: string): string {
  return KIND_OPTIONS.find((item) => item.value === kind)?.label || kind || '—'
}

function statusLabel(status: string): string {
  return STATUS_OPTIONS.find((item) => item.value === status)?.label || status || '—'
}

function statusClass(status: string): string {
  if (status === 'active') return 'badge--accent'
  if (status === 'closed') return 'badge--disabled'
  if (status === 'invalidated') return 'badge--warning'
  return 'badge--default'
}

function directionLabel(direction: string): string {
  if (direction === 'buy') return '买'
  if (direction === 'sell') return '卖'
  return '中性'
}

function directionClass(direction: string): string {
  if (direction === 'buy') return 'badge--rise'
  if (direction === 'sell') return 'badge--fall'
  return 'badge--default'
}

function klLabel(kl: string): string {
  return KL_LABELS[kl] || kl || '—'
}

function fmtScore(score: number | null): string {
  return score == null ? '—' : score.toFixed(1)
}

function fmtPct(value: number | null | undefined): string {
  if (value == null) return '—'
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`
}

function pctClass(value: number | null | undefined): string {
  if (value == null || value === 0) return ''
  return value > 0 ? 'text-rise' : 'text-fall'
}

function outcomeOf(row: SignalEvent, horizon: number): SignalOutcome | undefined {
  return (row.outcomes || []).find((item) => item.horizon === horizon)
}

function fmtDateTime(ts: number | null): string {
  if (ts == null) return '—'
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}
</script>

<style scoped>
.signals-page {
  display: flex;
  flex-direction: column;
  gap: var(--sp-lg);
  flex: 1;
  min-width: 0;
}
.toolbar {
  flex-wrap: wrap;
}
.dim {
  color: var(--text-disabled);
}
.cell-stock {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}
.cell-stock .nm {
  color: var(--text-primary);
  font-weight: 600;
}
.cell-stock .cd {
  color: var(--text-disabled);
  font-size: 11px;
}
.outcome-cell {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}
.outcome-cell .sub {
  font-size: 11px;
  color: var(--text-disabled);
}
</style>
