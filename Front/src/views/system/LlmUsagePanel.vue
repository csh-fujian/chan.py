<template>
  <div class="llm-usage-panel">
    <!-- ================= 1. 汇总卡片 + 筛选 ================= -->
    <section class="lu-section">
      <div class="lu-section__head">
        <span class="lu-section__title">用量汇总</span>
        <span class="lu-section__hint">费用按配置单价估算；未配置单价或供应商未返回时显示「—」</span>
        <span class="spacer"></span>
        <el-date-picker
          v-model="month"
          type="month"
          value-format="YYYY-MM"
          :clearable="false"
          placeholder="选择月份"
          class="month-picker"
          @change="reload"
        />
        <el-select
          v-model="scene"
          clearable
          placeholder="全部场景"
          class="scene-select"
          @change="loadUsage"
        >
          <el-option
            v-for="s in sceneOptions"
            :key="s"
            :label="sceneLabel(s)"
            :value="s"
          />
        </el-select>
        <el-button size="small" :loading="loading || budgetLoading" @click="reload">刷新</el-button>
      </div>

      <div v-loading="loading || budgetLoading" class="usage-cards">
        <StatCard
          label="本月费用"
          :value="fmtCost(summary.total_cost)"
          :foot="`${month} · 按配置单价估算`"
          accent
        />
        <StatCard
          label="调用次数"
          :value="fmtInt(summary.total_calls)"
          :foot="`${month} 月度累计`"
        />
        <StatCard
          label="月度预算"
          :value="budgetConfigured ? fmtCost(budget?.budget) : '不限'"
          :foot="budgetConfigured ? '达到预算后阻断调用（测试连接除外）' : '未配置预算'"
        />
        <StatCard
          label="是否超限"
          :foot="budgetConfigured ? '当月用量 ≥ 月度预算即为超限' : '预算未配置时不判定'"
        >
          <span v-if="!budgetConfigured" class="badge badge--default">未配置预算</span>
          <span v-else-if="exceeded" class="badge badge--rise">已超限</span>
          <span v-else class="badge badge--success">未超限</span>
        </StatCard>
      </div>
    </section>

    <!-- ================= 2. 按场景 ================= -->
    <section class="lu-section">
      <div class="lu-section__head">
        <span class="lu-section__title">按场景</span>
      </div>
      <el-table
        v-loading="loading"
        :data="byScene"
        stripe
        empty-text="暂无数据"
        style="width: 100%"
      >
        <el-table-column label="场景" min-width="160">
          <template #default="{ row }">{{ sceneLabel(row.scene) }}</template>
        </el-table-column>
        <el-table-column label="调用次数" prop="calls" width="110" align="right" class-name="mono-col" />
        <el-table-column label="输入 tokens" width="130" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtInt(row.prompt_tokens) }}</template>
        </el-table-column>
        <el-table-column label="输出 tokens" width="130" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtInt(row.completion_tokens) }}</template>
        </el-table-column>
        <el-table-column label="费用" width="130" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ================= 3. 按模型 ================= -->
    <section class="lu-section">
      <div class="lu-section__head">
        <span class="lu-section__title">按模型</span>
      </div>
      <el-table
        v-loading="loading"
        :data="byModel"
        stripe
        empty-text="暂无数据"
        style="width: 100%"
      >
        <el-table-column label="供应商" min-width="140">
          <template #default="{ row }">{{ row.provider || '—' }}</template>
        </el-table-column>
        <el-table-column label="模型" min-width="180" class-name="mono-col">
          <template #default="{ row }">{{ row.model || '—' }}</template>
        </el-table-column>
        <el-table-column label="调用次数" prop="calls" width="110" align="right" class-name="mono-col" />
        <el-table-column label="输入 tokens" width="130" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtInt(row.prompt_tokens) }}</template>
        </el-table-column>
        <el-table-column label="输出 tokens" width="130" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtInt(row.completion_tokens) }}</template>
        </el-table-column>
        <el-table-column label="费用" width="130" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ================= 4. 最近调用 ================= -->
    <section class="lu-section">
      <div class="lu-section__head">
        <span class="lu-section__title">最近调用</span>
        <span class="lu-section__hint">当前筛选下最近 100 条</span>
      </div>
      <el-table
        v-loading="loading"
        :data="items"
        stripe
        empty-text="暂无调用记录"
        style="width: 100%"
      >
        <el-table-column label="时间" width="180">
          <template #default="{ row }">
            <span class="mono">{{ fmtDateTime(row.created_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="场景" width="120">
          <template #default="{ row }">{{ sceneLabel(row.scene) }}</template>
        </el-table-column>
        <el-table-column label="模型" min-width="180" class-name="mono-col">
          <template #default="{ row }">{{ row.model || '—' }}</template>
        </el-table-column>
        <el-table-column label="输入 tokens" width="120" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtInt(row.prompt_tokens) }}</template>
        </el-table-column>
        <el-table-column label="输出 tokens" width="120" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtInt(row.completion_tokens) }}</template>
        </el-table-column>
        <el-table-column label="耗时" width="110" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtLatency(row.latency_ms) }}</template>
        </el-table-column>
        <el-table-column label="费用" width="120" align="right" class-name="mono-col">
          <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
        </el-table-column>
      </el-table>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import StatCard from '@/components/ui/StatCard.vue'
import * as systemApi from '@/api/modules/system'
import type { LlmBudget, LlmUsageItem, LlmUsageSummary } from '@/api/types'

// 已知场景的中文标签；未知场景原样展示代码
const SCENE_LABELS: Record<string, string> = {
  qa: '问答',
  review: '复盘',
  agent: '助手',
  attribution: '归因',
  test: '连接测试',
}

function currentMonth(): string {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`
}

function emptySummary(): LlmUsageSummary {
  return { total_cost: 0, total_calls: 0, by_scene: [], by_model: [] }
}

function sceneLabel(scene: string): string {
  if (!scene) return '—'
  const label = SCENE_LABELS[scene]
  return label ? `${label}（${scene}）` : scene
}

const month = ref(currentMonth())
const scene = ref('')
const items = ref<LlmUsageItem[]>([])
const summary = ref<LlmUsageSummary>(emptySummary())
const budget = ref<LlmBudget | null>(null)
const loading = ref(false)
const budgetLoading = ref(false)

const byScene = computed(() => summary.value.by_scene ?? [])
const byModel = computed(() => summary.value.by_model ?? [])

// 场景筛选候选来自月度汇总（汇总不随 scene 过滤，候选稳定）
const sceneOptions = computed(() =>
  Array.from(new Set(byScene.value.map((b) => b.scene))).sort((a, b) => a.localeCompare(b)),
)

const budgetConfigured = computed(() => !!budget.value && budget.value.budget > 0)

// 所选月份与预算接口月份一致时用后端口径；查看历史月份时按该月费用与预算比较
const exceeded = computed(() => {
  const b = budget.value
  if (!b || !(b.budget > 0)) return false
  if (b.month === month.value) return b.exceeded
  return (summary.value.total_cost || 0) >= b.budget
})

async function loadUsage() {
  loading.value = true
  try {
    const res = await systemApi.getLlmUsage({
      month: month.value,
      scene: scene.value || undefined,
      limit: 100,
    })
    items.value = res.items ?? []
    summary.value = res.summary ?? emptySummary()
  } catch {
    // 错误提示由 client 拦截器按后端 detail 展示
    items.value = []
    summary.value = emptySummary()
  } finally {
    loading.value = false
  }
}

async function loadBudget() {
  budgetLoading.value = true
  try {
    budget.value = await systemApi.getLlmBudget()
  } catch {
    budget.value = null
  } finally {
    budgetLoading.value = false
  }
}

function reload() {
  loadUsage()
  loadBudget()
}

onMounted(reload)

// --- 格式化（tokens/费用可能为 null） ---
function fmtInt(v: number | null | undefined): string {
  return v === null || v === undefined ? '—' : String(v)
}

function fmtCost(v: number | null | undefined): string {
  return v === null || v === undefined || Number.isNaN(v) ? '—' : v.toFixed(4)
}

function fmtLatency(v: number | null | undefined): string {
  return v === null || v === undefined ? '—' : `${v} ms`
}

function fmtDateTime(ts: number | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}
</script>

<style scoped>
.llm-usage-panel {
  display: flex;
  flex-direction: column;
  gap: var(--sp-lg);
  padding: var(--sp-md) 0 var(--sp-lg);
}

.lu-section {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
}

.lu-section__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-sm);
  min-height: 28px;
}

.lu-section__head .spacer {
  flex: 1;
}

.lu-section__title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.lu-section__hint {
  font-size: 12px;
  color: var(--text-disabled);
}

.month-picker {
  width: 140px;
}

.scene-select {
  width: 180px;
}

.usage-cards {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--sp-md);
}

.mono-col {
  font-family: var(--font-mono);
}

@media (max-width: 900px) {
  .usage-cards {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
