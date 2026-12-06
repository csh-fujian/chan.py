<template>
  <div class="doctor-panel">
    <!-- ================= 顶部：刷新与检查时间 ================= -->
    <section class="dr-section">
      <div class="dr-section__head">
        <span class="dr-section__title">系统诊断</span>
        <span class="dr-section__hint">
          {{ report ? `检查时间 ${fmtDateTime(report.checked_at)}` : '尚未检查' }}
        </span>
        <span class="spacer"></span>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </div>

      <el-alert
        v-if="loadFailed"
        title="诊断请求失败，请稍后重试"
        type="error"
        :closable="false"
        show-icon
      />

      <EmptyState
        v-if="!report && !loading && !loadFailed"
        description="暂无诊断数据，点击右上角刷新"
      />

      <template v-if="report">
        <!-- 核心存储 / 服务状态卡 -->
        <div class="status-cards">
          <StatCard label="PostgreSQL" :foot="report.pg?.detail || '—'">
            <span class="badge" :class="okClass(report.pg?.ok)">
              {{ okText(report.pg?.ok) }}
            </span>
          </StatCard>

          <StatCard
            label="DuckDB"
            :foot="
              report.duckdb?.latest_bar
                ? `最新日线 ${report.duckdb.latest_bar}`
                : report.duckdb?.detail || '—'
            "
          >
            <span class="badge" :class="okClass(report.duckdb?.ok)">
              {{ okText(report.duckdb?.ok) }}
            </span>
          </StatCard>

          <StatCard
            label="LLM"
            :foot="
              report.llm?.configured
                ? `${report.llm?.provider || '—'} · ${report.llm?.model || '—'}`
                : report.llm?.detail || '未配置'
            "
          >
            <span class="badge" :class="report.llm?.configured ? 'badge--success' : 'badge--warning'">
              {{ report.llm?.configured ? '已配置' : '未配置' }}
            </span>
          </StatCard>
        </div>

        <!-- 功能开关 -->
        <div class="feature-row">
          <span class="feature-row__title">功能开关</span>
          <span
            v-for="f in features"
            :key="f.key"
            class="badge"
            :class="f.enabled ? 'badge--success' : 'badge--disabled'"
          >
            {{ f.label }}{{ f.enabled ? '可用' : '不可用' }}
          </span>
          <span v-if="!features.length" class="dim">暂无功能信息</span>
        </div>
      </template>
    </section>

    <!-- ================= 数据源健康 ================= -->
    <section v-if="report" class="dr-section">
      <div class="dr-section__head">
        <span class="dr-section__title">数据源</span>
        <span class="badge" :class="dataSourceSection.ok ? 'badge--success' : 'badge--rise'">
          {{ dataSourceSection.ok ? '正常' : '异常' }}
        </span>
        <span v-if="dataSourceSection.detail" class="dr-section__hint">
          {{ dataSourceSection.detail }}
        </span>
        <span v-else class="dr-section__hint">连续失败次数与熔断截止时间（毫秒时间戳转换为本地时间）</span>
      </div>

      <el-table
        :data="dataSources"
        stripe
        :empty-text="dataSourceSection.ok ? '暂无数据源健康记录' : '数据源健康信息不可用'"
        style="width: 100%"
      >
        <el-table-column label="提供方" prop="provider" min-width="140" class-name="mono-col" />
        <el-table-column label="接口" prop="api_name" min-width="140" class-name="mono-col" />
        <el-table-column label="连续失败" width="100" align="right" class-name="mono-col">
          <template #default="{ row }">
            <span :class="row.consecutive_failures > 0 ? 'text-rise' : ''">
              {{ row.consecutive_failures ?? 0 }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="熔断截止" width="170">
          <template #default="{ row }">{{ fmtBreaker(row.breaker_open_until) }}</template>
        </el-table-column>
        <el-table-column label="最近错误" min-width="240">
          <template #default="{ row }">
            <el-tooltip
              v-if="row.last_error"
              :content="row.last_error"
              placement="top"
              :show-after="200"
            >
              <span class="error-text">{{ truncate(row.last_error, 50) }}</span>
            </el-tooltip>
            <span v-else class="dim">—</span>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ================= 通知与任务摘要 ================= -->
    <section v-if="report" class="dr-section">
      <div class="dr-section__head">
        <span class="dr-section__title">通知与任务</span>
      </div>

      <div class="summary-grid">
        <div class="summary-card">
          <div class="summary-card__title">
            通知渠道
            <span class="badge" :class="notify.ok ? 'badge--success' : 'badge--rise'">
              {{ notify.ok ? '正常' : '异常' }}
            </span>
          </div>
          <div class="channel-list">
            <span v-for="ch in channels" :key="ch.name" class="channel-item">
              <span class="channel-name">{{ channelLabel(ch.name) }}</span>
              <span class="badge" :class="ch.configured ? 'badge--success' : 'badge--disabled'">
                {{ ch.configured ? '已配置' : '未配置' }}
              </span>
            </span>
            <span v-if="!channels.length" class="dim">暂无渠道信息</span>
          </div>
          <div v-if="notify.detail" class="summary-card__detail">{{ notify.detail }}</div>
        </div>

        <div class="summary-card">
          <div class="summary-card__title">通知路由</div>
          <div class="metric-list">
            <span class="metric">
              <span class="metric__label">启用路由</span>
              <b class="metric__value mono">{{ notify.routes_enabled ?? 0 }}</b>
            </span>
            <span class="metric">
              <span class="metric__label">近期失败投递</span>
              <b class="metric__value mono" :class="(notify.recent_failed ?? 0) > 0 ? 'text-rise' : ''">
                {{ notify.recent_failed ?? 0 }}
              </b>
            </span>
          </div>
        </div>

        <div class="summary-card">
          <div class="summary-card__title">
            任务
            <span class="badge" :class="tasks.ok ? 'badge--success' : 'badge--rise'">
              {{ tasks.ok ? '正常' : '异常' }}
            </span>
          </div>
          <div class="metric-list">
            <span class="metric">
              <span class="metric__label">运行中</span>
              <b class="metric__value mono">{{ tasks.running ?? 0 }}</b>
            </span>
            <span class="metric">
              <span class="metric__label">近期失败</span>
              <b class="metric__value mono" :class="(tasks.recent_failed ?? 0) > 0 ? 'text-rise' : ''">
                {{ tasks.recent_failed ?? 0 }}
              </b>
            </span>
          </div>
          <div v-if="tasks.detail" class="summary-card__detail">{{ tasks.detail }}</div>
        </div>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import StatCard from '@/components/ui/StatCard.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import * as systemApi from '@/api/modules/system'
import type {
  DoctorDataSourcesStatus,
  DoctorFeatures,
  DoctorNotifyStatus,
  DoctorTasksStatus,
  SystemDoctorReport,
} from '@/api/types'

/**
 * 系统诊断面板（仅 manage 可见，挂载于系统页）。
 * 后端各段独立降级，接口本身始终 200；本面板对缺失字段一律回退默认值。
 */

const CHANNEL_LABELS: Record<string, string> = {
  in_app: '站内',
  wecom_webhook: '企微群',
  wecom_bot: '企微私聊',
  feishu_webhook: '飞书',
  dingtalk_webhook: '钉钉',
  email: '邮件',
}

const FEATURE_LABELS: Record<keyof DoctorFeatures, string> = {
  portfolio: '组合',
  review: '复盘',
  news: '新闻',
  screening: '选股',
  alerts: '预警',
}

const report = ref<SystemDoctorReport | null>(null)
const loading = ref(false)
const loadFailed = ref(false)

const dataSourceSection = computed<DoctorDataSourcesStatus>(
  () => report.value?.data_sources ?? { ok: false, detail: '', items: [] },
)
const dataSources = computed(() => dataSourceSection.value.items ?? [])
const channels = computed(() => report.value?.notify?.channels ?? [])
// 缺失段按未知/异常处理，避免把读不到的数据显示成绿色 0/0
const notify = computed<DoctorNotifyStatus>(
  () => report.value?.notify ?? { ok: false, channels: [], routes_enabled: 0, recent_failed: 0 },
)
const tasks = computed<DoctorTasksStatus>(
  () => report.value?.tasks ?? { ok: false, running: 0, recent_failed: 0 },
)
const features = computed(() => {
  const flags = report.value?.features
  if (!flags) return []
  return (Object.keys(FEATURE_LABELS) as Array<keyof DoctorFeatures>).map((key) => ({
    key,
    label: FEATURE_LABELS[key],
    enabled: !!flags[key],
  }))
})

async function load() {
  loading.value = true
  loadFailed.value = false
  try {
    report.value = await systemApi.getSystemDoctor()
  } catch {
    // 错误提示由 client 拦截器按后端 detail 展示
    loadFailed.value = true
  } finally {
    loading.value = false
  }
}

onMounted(load)

// --- 展示辅助 ---
function okClass(ok: boolean | undefined): string {
  return ok ? 'badge--success' : 'badge--rise'
}

function okText(ok: boolean | undefined): string {
  return ok ? '正常' : '异常'
}

function channelLabel(name: string): string {
  return CHANNEL_LABELS[name] || name || '—'
}

function fmtDateTime(ts: number | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

function fmtBreaker(ts: number | null | undefined): string {
  return ts ? fmtDateTime(ts) : '—'
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text
}
</script>

<style scoped>
.doctor-panel {
  display: flex;
  flex-direction: column;
  gap: var(--sp-xl);
  padding-top: var(--sp-md);
}

.dr-section {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
}

.dr-section__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-sm);
  min-height: 28px;
}

.dr-section__head .spacer {
  flex: 1;
}

.dr-section__title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.dr-section__hint {
  font-size: 12px;
  color: var(--text-disabled);
}

.status-cards {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: var(--sp-md);
}

.feature-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-sm);
  padding: var(--sp-sm) 0;
}

.feature-row__title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: var(--sp-md);
}

.summary-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
  padding: var(--sp-md) var(--sp-lg);
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  background: var(--bg-surface);
}

.summary-card__title {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.summary-card__detail {
  font-size: 12px;
  color: var(--rise);
  line-height: 1.5;
}

.channel-list {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-sm) var(--sp-lg);
}

.channel-item {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
}

.channel-name {
  font-size: 13px;
  color: var(--text-primary);
}

.metric-list {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-lg);
}

.metric {
  display: flex;
  align-items: baseline;
  gap: var(--sp-sm);
}

.metric__label {
  font-size: 12px;
  color: var(--text-disabled);
}

.metric__value {
  font-size: 18px;
  color: var(--text-primary);
}

.mono {
  font-family: var(--font-mono);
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
