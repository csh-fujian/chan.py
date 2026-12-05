<template>
  <Panel title="信号口径" sub="仅统计已有 T+1 评估结果的信号">
    <div class="ss-toolbar">
      <span class="ss-label">分组维度</span>
      <el-select v-model="groupBy" size="small" style="width: 140px" @change="load">
        <el-option label="子类型" value="type" />
        <el-option label="类别" value="kind" />
        <el-option label="周期" value="kl_type" />
        <el-option label="评分区间" value="grade" />
      </el-select>
      <span class="spacer"></span>
      <el-button size="small" :loading="loading" @click="load">刷新</el-button>
    </div>

    <el-table
      v-loading="loading"
      :data="rows"
      stripe
      empty-text="暂无统计"
      style="width: 100%"
    >
      <el-table-column label="分组" min-width="150">
        <template #default="{ row }">
          <span class="badge badge--default">{{ groupLabel(row.key) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="信号数" width="110" align="right" class-name="col-num">
        <template #default="{ row }">
          <span class="num">{{ row.total }}</span>
        </template>
      </el-table-column>
      <el-table-column label="已评估数" width="120" align="right" class-name="col-num">
        <template #default="{ row }">
          <span class="num">{{ row.with_outcome }}</span>
        </template>
      </el-table-column>
      <el-table-column label="1日胜率 %" width="120" align="right" class-name="col-num">
        <template #default="{ row }">
          <span v-if="row.win_rate == null" class="dim">—</span>
          <span v-else class="num">{{ (row.win_rate * 100).toFixed(1) }}%</span>
        </template>
      </el-table-column>
      <el-table-column label="平均收益 %" width="130" align="right" class-name="col-num">
        <template #default="{ row }">
          <span v-if="row.avg_return_pct == null" class="dim">—</span>
          <span
            v-else
            class="num"
            :class="row.avg_return_pct >= 0 ? 'text-rise' : 'text-fall'"
          >
            {{ signed(row.avg_return_pct) }}
          </span>
        </template>
      </el-table-column>
      <el-table-column label="平均超额 %" width="130" align="right" class-name="col-num">
        <template #default="{ row }">
          <span v-if="row.avg_excess_pct == null" class="dim">—</span>
          <span
            v-else
            class="num"
            :class="row.avg_excess_pct >= 0 ? 'text-rise' : 'text-fall'"
          >
            {{ signed(row.avg_excess_pct) }}
          </span>
        </template>
      </el-table-column>
      <template #empty>
        <EmptyState description="暂无信号评估数据" />
      </template>
    </el-table>
  </Panel>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import Panel from '@/components/ui/Panel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { getSignalStats } from '@/api/modules/signals'
import type { SignalStatsGroupBy, SignalStatsRow } from '@/api/types'

/**
 * 信号口径面板（PerformanceView 内嵌，Task 13b）。
 * 口径：GET /api/signals/stats 仅统计已有 T+1（horizon=1）评估结果的信号；
 * win_rate 为 0~1 小数，avg_*_pct 已是百分点；空值显示 '—'。
 */
const groupBy = ref<SignalStatsGroupBy>('type')
const rows = ref<SignalStatsRow[]>([])
const loading = ref(false)

const KL_LABELS: Record<string, string> = {
  '30m': '30分钟',
  '60m': '60分钟',
  D: '日线',
  W: '周线',
  M: '月线',
}

/** 信号类别（signal_event.kind）中文名 */
const TYPE_LABELS: Record<string, string> = {
  bsp: '买卖点',
  pattern: '形态',
  strategy: '策略',
  monitor: '监控',
  alert: '预警',
  manual: '手工',
}

/** 评分区间分桶（后端 grade_score：>=80 / 60~79 / <60 / NULL） */
const GRADE_LABELS: Record<string, string> = {
  '80+': '80+ 分',
  '60-79': '60-79 分',
  '<60': '60 分以下',
  未评分: '未评分',
}

async function load() {
  loading.value = true
  try {
    const res = await getSignalStats({ group_by: groupBy.value })
    rows.value = Array.isArray(res) ? res : []
  } catch {
    rows.value = []
  } finally {
    loading.value = false
  }
}

function groupLabel(key: string | null): string {
  if (key == null || key === '') return '(空)'
  if (groupBy.value === 'kl_type') return KL_LABELS[key] || key
  if (groupBy.value === 'grade') return GRADE_LABELS[key] || key
  if (groupBy.value === 'type' || groupBy.value === 'kind') {
    return TYPE_LABELS[key] || key
  }
  return key
}

/** 百分点数值 → 带正负号的百分比文案（如 '+1.23%'） */
function signed(v: number): string {
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
}

onMounted(load)
</script>

<style scoped>
.ss-toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  padding-bottom: var(--sp-md);
}
.ss-label {
  font-size: 13px;
  color: var(--text-secondary);
}
.ss-toolbar .spacer {
  flex: 1;
}
.dim {
  color: var(--text-disabled);
}
</style>
