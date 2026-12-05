<template>
  <div class="kline-page">
    <!-- 顶栏工具栏 — design.md D9 -->
    <header class="topbar reveal">
      <!-- 折叠左侧面板（置于最左侧） -->
      <button class="btn btn--ghost btn--sm panel-toggle" :title="panelCollapsed ? '展开面板' : '折叠面板'" @click="panelCollapsed = !panelCollapsed">
        <el-icon><Expand v-if="panelCollapsed" /><Fold v-else /></el-icon>
      </button>

      <!-- 搜索框：el-autocomplete 远程下拉（D5 Enter 语义 / D6 300ms 本地防抖） -->
      <div class="code-field" @keydown.capture="onSearchKeydown">
        <el-autocomplete
          ref="acRef"
          v-model="codeInput"
          :fetch-suggestions="queryStocks"
          :trigger-on-focus="false"
          :debounce="0"
          placeholder="代码/名称/拼音 如 sz.000001"
          :prefix-icon="SearchIcon"
          size="default"
          @select="onSelectSuggestion"
        >
          <template #default="{ item }">
            <div class="sug-item" :class="{ 'sug-item--empty': item.placeholder }">
              <template v-if="item.placeholder">
                <span class="sug-item__empty">{{ item.name }}</span>
              </template>
              <template v-else>
                <span class="sug-item__code mono">{{ item.code }}</span>
                <span class="sug-item__name">{{ item.name }}</span>
              </template>
            </div>
          </template>
        </el-autocomplete>
      </div>
      <el-button type="primary" size="default" :loading="loading" @click="handleSearch">
        搜索
      </el-button>

      <!-- 周期选项与 DuckDB kl_type 对齐：K_5M/K_15M/K_30M/K_60M/K_DAY/K_WEEK/K_MON（无 1 分钟） -->
      <el-select v-model="period" size="default" class="period-select">
        <el-option label="5分钟" value="5m" />
        <el-option label="15分钟" value="15m" />
        <el-option label="30分钟" value="30m" />
        <el-option label="60分钟" value="60m" />
        <el-option label="日线" value="1d" />
        <el-option label="周线" value="1w" />
        <el-option label="月线" value="1M" />
      </el-select>

      <!-- 日期定位：选一个日期后把图表视口滚到该日（居中展示前后走势），清空保持当前视口 -->
      <el-date-picker
        v-model="datePoint"
        type="date"
        size="default"
        class="range-picker"
        placeholder="定位日期"
        value-format="YYYY-MM-DD"
        :clearable="true"
        @change="onDatePointChange"
      />

      <!-- 副图指标：自定义多选（缩略展示 + 悬浮查看全部） -->
      <el-popover
        v-model:visible="indicatorMenuVisible"
        trigger="click"
        placement="bottom-start"
        :width="220"
        :show-arrow="false"
      >
        <template #reference>
          <button class="indicator-trigger" type="button">
            <span class="indicator-trigger__label">副图指标</span>
            <el-tooltip
              v-if="subIndicators.length"
              :content="indicatorTooltip"
              placement="bottom"
              :disabled="subIndicators.length < 2"
            >
              <span class="indicator-trigger__val mono">{{ indicatorSummary }}</span>
            </el-tooltip>
            <el-icon class="indicator-trigger__chev"><ArrowDown /></el-icon>
          </button>
        </template>
        <div class="indicator-menu">
          <div
            v-for="opt in indicatorOptions"
            :key="opt.value"
            class="indicator-option"
            @click="toggleIndicator(opt.value)"
          >
            <span class="check-dot" :class="{ 'is-on': subIndicators.includes(opt.value) }" />
            <span>{{ opt.label }}</span>
          </div>
        </div>
      </el-popover>

      <!-- 均线配置 — kline-chart-change D2 -->
      <button class="btn btn--ghost btn--sm topbar-action" @click="maDialogVisible = true">
        <el-icon><TrendCharts /></el-icon> 均线
      </button>

      <!-- 技术选项：控制图上叠加哪一层技术标注（缠论结构 / 买卖形态）。
           与「副图指标」同一套 popover 多选交互，视觉语言一致；
           状态存 chartConfig store，跨刷新保留，默认两项全开。 -->
      <el-popover
        v-model:visible="technicalMenuVisible"
        trigger="click"
        placement="bottom-start"
        :width="220"
        :show-arrow="false"
      >
        <template #reference>
          <button class="indicator-trigger" type="button" title="控制图上叠加的技术标注">
            <span class="indicator-trigger__label">技术选项</span>
            <span class="indicator-trigger__val">{{ technicalSummary }}</span>
            <el-icon class="indicator-trigger__chev"><ArrowDown /></el-icon>
          </button>
        </template>
        <div class="indicator-menu">
          <div
            v-for="opt in technicalOptions"
            :key="opt.value"
            class="indicator-option"
            @click="toggleTechnical(opt.value)"
          >
            <span
              class="check-dot"
              :class="{ 'is-on': opt.value === 'chan' ? chartConfig.showChan : opt.value === 'pattern' ? chartConfig.showPattern : chartConfig.showWeakSignal }"
            />
            <span class="technical-option__label">{{ opt.label }}</span>
          </div>
        </div>
      </el-popover>

      <!-- 缠论参数配置 — chan-config-panel 5.8 -->
      <button class="btn btn--ghost btn--sm topbar-action" @click="chanConfigVisible = true">
        <el-icon><Setting /></el-icon> 缠论参数
        <span v-if="!canManageChanConfig" class="topbar-action__hint">只读</span>
      </button>

      <span class="topbar__spacer" />

      <!-- 快捷入口：加入自选 / AI 问答 -->
      <button class="btn btn--ghost btn--sm topbar-action" @click="jumpTo('stock')">
        <el-icon><Star /></el-icon> 加入自选
      </button>
      <button class="btn btn--ghost btn--sm topbar-action" @click="jumpTo('qa')">
        <el-icon><ChatDotRound /></el-icon> AI 问答
      </button>

      <!-- 图例提示 — design.md D9 图例 -->
      <div class="tip legend-trigger">
        <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="12" cy="12" r="9" /><path d="M12 8v5M12 16.5v.01" />
        </svg>
        <div class="tip__bubble">
          <div class="legend-title">缠论图例</div>
          <div class="legend-row"><span class="sw"></span>笔（灰线）</div>
          <div class="legend-row"><span class="sw sw--seg"></span>线段（蓝线）</div>
          <!-- kline-unsure-dashed：未确认笔/段为同色虚线，补示意项解释虚线语义 -->
          <div class="legend-row"><span class="sw sw--unsure"></span>未确认笔/段（虚线）</div>
          <div class="legend-row"><span class="sw sw--box"></span>笔中枢（灰框）</div>
          <div class="legend-row"><span class="sw sw--box sw--box2"></span>线段中枢（蓝框）</div>
          <div class="legend-row"><span class="dot dot--buy"></span>买点（1B/2B/L2B/3B）</div>
          <div class="legend-row"><span class="dot dot--sell"></span>卖点（1S/2S/L2S/3S）</div>
        </div>
      </div>
    </header>

    <!-- 主体：可折叠左侧面板 + 主图 — design.md D1 -->
    <div class="kline-body">
      <aside class="kline-side" :class="{ 'is-collapsed': panelCollapsed }">
        <div class="kline-side__tabs">
          <button class="tab" :class="{ 'is-active': activeTab === 'stock' }" @click="activeTab = 'stock'">标的</button>
          <button class="tab" :class="{ 'is-active': activeTab === 'meta' }" @click="activeTab = 'meta'">股票信息</button>
          <button class="tab" :class="{ 'is-active': activeTab === 'qa' }" @click="activeTab = 'qa'">问答</button>
        </div>
        <div class="kline-side__body">
          <!-- Tab 内容缓存（design D7 / 1.3）：组件 :is + KeepAlive，三个 Tab 各一缓存槽，
               首次切换才挂载、其后本地状态跨 Tab 保留；缓存实例经 :code/:period prop 更新换股刷新 -->
          <KeepAlive>
            <component :is="activeTabComponent" v-bind="activeTabProps" />
          </KeepAlive>
        </div>
      </aside>

      <section class="chart chart--grid main-chart reveal reveal--1">
        <div class="chart__tag">
          {{ code.toUpperCase() }} · {{ periodLabel }} · 前复权<span v-if="dateLabel"> · {{ dateLabel }}</span>
        </div>
        <KLineChart ref="chartComp" :result="result" :code="code" :period="period" />
      </section>
    </div>

    <!-- 均线配置弹窗 — kline-chart-change 1.4 -->
    <MaConfigDialog v-model="maDialogVisible" />

    <!-- 缠论参数配置抽屉 — chan-config-panel 5.3 / 5.8 -->
    <ChanConfigDrawer
      v-model="chanConfigVisible"
      :code="code"
      :period="period"
      :can-manage="canManageChanConfig"
      @saved="onChanConfigSaved"
    />
  </div>
</template>

<script setup lang="ts">
/**
 * KLineView.vue — K 线分析页
 * design.md D1：可折叠左侧面板（标的 / 股票信息 / 问答）+ 主图
 * design.md D7 / 1.3：面板 Tab 内容缓存（KeepAlive 三槽，换股经 prop 刷新）
 * design.md D6：切换代码/周期触发命令式重载
 * kline-metadata-change D5/D6：搜索框 el-autocomplete 远程下拉 + Enter 语义 + 300ms 本地防抖
 * design.md D10（2026-10-04 修订）：AppShell KeepAlive include 白名单按组件名匹配，
 *   故显式命名 KLineView（script setup 组件默认匿名，include 不命中即不缓存）
 */
defineOptions({ name: 'KLineView' })

import { ref, computed, onMounted, onBeforeUnmount, onDeactivated, watch } from 'vue'
import { useRoute, onBeforeRouteLeave } from 'vue-router'
import { Search, Star, ChatDotRound, Fold, Expand, ArrowDown, TrendCharts, Setting } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox, type AutocompleteInstance } from 'element-plus'
import KLineChart from '@/components/charts/KLineChart.vue'
import StockPanel from '@/components/kline/StockPanel.vue'
import StockMetaPanel from '@/components/kline/StockMetaPanel.vue'
import QaPanel from '@/components/kline/QaPanel.vue'
import MaConfigDialog from '@/components/kline/MaConfigDialog.vue'
import ChanConfigDrawer from '@/components/kline/ChanConfigDrawer.vue'
import { getKLine } from '@/api/modules/kline'
import { searchStocks } from '@/api/modules/stock'
import { useAuthStore } from '@/stores/auth'
import { useChanConfigStore } from '@/stores/chanConfig'
import { useChartConfigStore } from '@/stores/chartConfig'
import type { ChanResult } from '@/api/types'

const route = useRoute()
const auth = useAuthStore()
const SearchIcon = Search

/**
 * 缠论参数抽屉（chan-config-panel 5.8）。
 *
 * 可见性只受 `menu:kline` 控制（能进本页就能看），编辑/保存/同步受 `manage`
 * 控制 —— 观察者可以打开抽屉看「当前的规则长什么样」，但控件全部只读。
 */
const chanConfigVisible = ref(false)
const canManageChanConfig = computed(() => auth.hasPerm('manage'))
const chanConfigStore = useChanConfigStore()

/**
 * 抽屉里是否有未保存的改动（5.5 离开保护）。
 *
 * 判据是 store 的 `dirtyCount`，但**只在抽屉打开时**算 —— 抽屉关着时草稿
 * 已被丢弃，不该再拦人。
 */
const chanDraftDirty = computed(
  () => chanConfigVisible.value && chanConfigStore.dirtyCount > 0,
)

/** 二次确认「有未保存的缠论参数改动」；返回 true 表示可以离开 */
async function confirmLeaveWithDraft(): Promise<boolean> {
  try {
    await ElMessageBox.confirm(
      `缠论参数有 ${chanConfigStore.dirtyCount} 项修改尚未保存，离开将丢弃这些修改。`,
      '未保存的修改',
      { type: 'warning', confirmButtonText: '丢弃并离开', cancelButtonText: '留在此页' },
    )
    return true
  } catch {
    return false
  }
}

/**
 * 路由离开守卫（5.5）：有草稿时拦一次。
 * 注意本页被 KeepAlive 缓存（design D10），页面内切 Tab/换股不触发路由守卫，
 * 所以顶栏换股/换周期另由 `notifyContextChanged` 兜住（只提示、不拦截 —— 参数
 * 是全局的，草稿对新的标的同样适用）。
 */
onBeforeRouteLeave(async () => {
  if (!chanDraftDirty.value) return true
  const ok = await confirmLeaveWithDraft()
  if (ok) {
    chanConfigStore.discardDraft()
    chanConfigVisible.value = false
  }
  return ok
})

/**
 * 组件被 KeepAlive 失活（切到别的路由页）时，同样不能把草稿悄无声息带走 ——
 * `onBeforeRouteLeave` 已覆盖路由场景，这里只补「缓存失活」这一路的兜底：
 * 若有草稿，直接丢弃草稿并关抽屉（用户已在上一步确认过离开）。
 */
onDeactivated(() => {
  if (chanConfigVisible.value) {
    chanConfigStore.discardDraft()
    chanConfigVisible.value = false
  }
})

/**
 * 换股票/换周期前的守卫（5.5）。
 *
 * 保存语义是「保存后重算**当前**股票」，草稿本身不带股票上下文，但用户改参数时
 * 心里想的是正在看的这只票。换股后草稿仍适用于新票（参数是全局的），因此这里
 * 不拦、只提示 —— 拦下来反而会让人以为参数忽然不属于自己了。
 */
function notifyContextChanged(): void {
  if (chanDraftDirty.value) {
    ElMessage.info('已切换标的，缠论参数草稿仍然保留，保存后会对新标的重算')
  }
}

/** 保存参数后：按新参数重拉当前股票（后端读的是已保存的全局配置） */
function onChanConfigSaved(): void {
  load()
}

/** 默认标的：上证指数（大盘优先，进页面先看走势） */
const DEFAULT_CODE = 'sh.000001'

const codeInput = ref(DEFAULT_CODE)
const code = ref(DEFAULT_CODE)
const period = ref('1d')
const loading = ref(false)
const result = ref<ChanResult | null>(null)
const subIndicators = ref<string[]>(['VOL', 'MACD'])

// ---------------------------------------------------------------------------
// 日期定位：选一个日期（YYYY-MM-DD），把图表视口滚到该日居中。
// 不重新拉数据 —— K 线始终到最新一根，选完日期只滚视口；清空保持当前视口。
// ---------------------------------------------------------------------------
const datePoint = ref<string | null>(null)

/** 日期字符串（YYYY-MM-DD）→ 当日 00:00 的毫秒时间戳 */
function dayStartTs(d: string): number {
  return new Date(`${d}T00:00:00`).getTime()
}

/**
 * 日期变化（选择/清空）→ 视口定位（KLineChart.scrollToDate，居中）。
 * 数据未加载（首屏前误操作）或日期晚于最新 K 线时提示；非交易日自动
 * 吸附到最近一根 K 线（由 scrollToDate 内部二分处理）。
 */
function onDatePointChange(): void {
  const d = datePoint.value
  if (!d) return // 清空：保持当前视口
  const ts = dayStartTs(d)
  const klines = result.value?.klines
  if (!klines || klines.length === 0) {
    ElMessage.warning('K 线数据尚未加载')
    return
  }
  if (ts > klines[klines.length - 1].timestamp) {
    ElMessage.warning('所选日期晚于最新 K 线')
    return
  }
  chartComp.value?.scrollToDate(ts)
}

/** 图表标签中的定位日期展示（选择后显示，如 2026-08-15） */
const dateLabel = computed(() => datePoint.value ?? '')

// 副图指标多选（自定义缩略展示）
const indicatorMenuVisible = ref(false)
// 均线配置弹窗（kline-chart-change 1.4）
const maDialogVisible = ref(false)
const indicatorOptions = [
  { label: '成交量 VOL', value: 'VOL' },
  { label: 'MACD', value: 'MACD' },
  { label: 'BOLL', value: 'BOLL' },
  { label: 'RSI', value: 'RSI' },
  { label: 'KDJ', value: 'KDJ' },
]
const indicatorSummary = computed(() => {
  const n = subIndicators.value.length
  if (n === 0) return ''
  const rest = n - 1
  return rest > 0 ? `${subIndicators.value[0]} +${rest}` : subIndicators.value[0]
})
const indicatorTooltip = computed(() =>
  subIndicators.value
    .map((v) => indicatorOptions.find((o) => o.value === v)?.label ?? v)
    .join('、'),
)

// 技术选项多选（缠论结构 / 买卖形态）—— 状态存 chartConfig store，
// KLineChart 内部 watch 后重建 overlay；此处只负责选择控件。
const chartConfig = useChartConfigStore()
const technicalMenuVisible = ref(false)
const technicalOptions = [
  { label: '缠论（笔/段/中枢/买卖点）', value: 'chan' as const },
  { label: '买卖形态（K 线形态信号）', value: 'pattern' as const },
  // 弱信号开关（买点验证报告问题 4，2026-12-01）：<45 分确认点默认隐藏
  // （胜率 21% 低于随机基线），勾选后才在图上显示
  { label: '弱信号（低于45分的形态确认）', value: 'weak' as const },
]
const technicalSummary = computed(() => {
  const on: string[] = []
  if (chartConfig.showChan) on.push('缠论')
  if (chartConfig.showPattern) on.push('形态')
  if (chartConfig.showWeakSignal) on.push('弱信号')
  return on.length === 0 ? '全部关闭' : on.join(' + ')
})
function toggleTechnical(value: 'chan' | 'pattern' | 'weak'): void {
  if (value === 'chan') chartConfig.setTechnicals({ showChan: !chartConfig.showChan })
  else if (value === 'pattern') chartConfig.setTechnicals({ showPattern: !chartConfig.showPattern })
  else chartConfig.setTechnicals({ showWeakSignal: !chartConfig.showWeakSignal })
}

// 左侧面板状态（默认仍为「标的」）
const panelCollapsed = ref(false)
const activeTab = ref<'stock' | 'meta' | 'qa'>('stock')

// Tab → 组件映射（design D7 / 1.3）：KeepAlive 按组件类型各占一缓存槽
const tabComponentMap = {
  stock: StockPanel,
  meta: StockMetaPanel,
  qa: QaPanel,
} as const

const activeTabComponent = computed(() => tabComponentMap[activeTab.value])

/** 各 Tab 所需 props：问答 Tab 携带 code/period 用于提问上下文（6.1 / design D8.4） */
const activeTabProps = computed(() =>
  activeTab.value === 'qa'
    ? { code: code.value, period: period.value }
    : { code: code.value },
)

const chartComp = ref<InstanceType<typeof KLineChart> | null>(null)

const periodLabel = computed(() => {
  const m: Record<string, string> = {
    '5m': '5分钟', '15m': '15分钟', '30m': '30分钟', '60m': '60分钟',
    '1d': '日线', '1w': '周线', '1M': '月线',
  }
  return m[period.value] ?? period.value
})

/** URL query 合法周期集合（任务 4.3）：词表外值（如 bsp 词表 D/W/M 未映射前）回退默认，不触发误加载 */
const PERIOD_MAP: Record<string, boolean> = {
  '5m': true, '15m': true, '30m': true, '60m': true, '1d': true, '1w': true, '1M': true,
}

/** 快捷入口：切到指定 Tab 并展开面板 */
function jumpTo(tab: 'stock' | 'qa'): void {
  activeTab.value = tab
  panelCollapsed.value = false
}

/** 加载序号：快速连续切换周期/股票时丢弃过期响应，避免旧周期数据覆盖新周期 */
let loadSeq = 0

/** 加载 K 线 + 缠论数据 */
async function load(): Promise<void> {
  const seq = ++loadSeq
  loading.value = true
  try {
    const res = await getKLine(code.value, period.value)
    if (seq !== loadSeq) return
    result.value = res
  } catch (e) {
    if (seq !== loadSeq) return
    ElMessage.error('加载 K 线数据失败')
    result.value = null
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

/** 搜索 — 切换代码/周期触发重载 */
function handleSearch(): void {
  cancelSuggest()
  arrowBrowsed.value = false
  acRef.value?.close()
  const c = codeInput.value.trim()
  if (!c) {
    ElMessage.warning('请输入股票代码')
    return
  }
  code.value = c
  notifyContextChanged()
  load()
}

// ---------------------------------------------------------------------------
// 股票搜索下拉（kline-stock-search）：300ms 本地防抖 + 后发覆盖 + Enter 语义
// ---------------------------------------------------------------------------
interface StockSuggestion {
  /** el-autocomplete valueKey 默认取 value；点选后回填输入框 */
  value: string
  code: string
  name: string
  /** 无匹配候选的空态提示项，不参与加载 */
  placeholder?: boolean
}

const acRef = ref<AutocompleteInstance | null>(null)
/** 用户是否用 ↑↓ 浏览过候选（D5 Enter 分流标志，输入内容变化时重置） */
const arrowBrowsed = ref(false)
let suggestTimer: ReturnType<typeof setTimeout> | null = null
let suggestSeq = 0

/** 取消在途/待发的搜索请求（后发覆盖的作废通道） */
function cancelSuggest(): void {
  if (suggestTimer !== null) {
    clearTimeout(suggestTimer)
    suggestTimer = null
  }
  suggestSeq++
}

/**
 * 远程搜索候选（D6：300ms 本地 setTimeout 防抖，不引 lodash）。
 * 空输入不请求并收起下拉；过期响应丢弃，只采纳最后一次 query 的结果。
 */
function queryStocks(q: string, cb: (items: StockSuggestion[]) => void): void {
  if (suggestTimer !== null) {
    clearTimeout(suggestTimer)
    suggestTimer = null
  }
  const query = q.trim()
  if (!query) {
    cancelSuggest()
    cb([])
    return
  }
  // 请求发出前先收起旧候选，避免加载态闪烁；结果到达后再展开
  cb([])
  suggestTimer = setTimeout(async () => {
    suggestTimer = null
    const seq = ++suggestSeq
    try {
      const list = await searchStocks(query)
      if (seq !== suggestSeq) return // 过期响应丢弃（后发覆盖）
      if (!list.length) {
        // 无匹配候选：下拉空态提示，不阻断手动输入加载（4.4）
        cb([{ value: query, code: '', name: '无匹配候选', placeholder: true }])
        return
      }
      cb(list.map((s) => ({ value: s.code, code: s.code, name: s.name })))
    } catch (e) {
      if (seq !== suggestSeq) return
      console.warn('[KLineView.queryStocks] 股票搜索失败', {
        query,
        error: e instanceof Error ? e.message : String(e),
      })
      cb([])
    }
  }, 300)
}

/** 点选候选（鼠标任何时候）：同步输入框为 code 并精确加载 */
function onSelectSuggestion(item: StockSuggestion): void {
  cancelSuggest()
  arrowBrowsed.value = false
  acRef.value?.close()
  if (item.placeholder) {
    // 空态提示项：仅收起下拉，不发起加载
    return
  }
  codeInput.value = item.code
  code.value = item.code
  notifyContextChanged()
  load()
}

/**
 * Enter 语义（D5，捕获阶段拦截，防 autocomplete 默认回车劫持）：
 * - 未用 ↑↓ 浏览过候选 → Enter 按输入框原值走既有 handleSearch()
 * - 用 ↑↓ 浏览过且有高亮项 → 交给 autocomplete 选中高亮项
 */
function onSearchKeydown(e: KeyboardEvent): void {
  // IME 组合确认的 Enter（如中文「平安」上屏）不触发搜索
  if (e.isComposing || e.keyCode === 229) return
  if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
    arrowBrowsed.value = true
    return // 继续传播，由 autocomplete 移动高亮
  }
  if (e.key !== 'Enter') return
  const ac = acRef.value
  const highlighted = ac?.highlightedIndex ?? -1
  const count = ac?.suggestions?.length ?? 0
  if (arrowBrowsed.value && highlighted >= 0 && highlighted < count) {
    return // 交给 autocomplete 选中高亮候选
  }
  e.preventDefault()
  e.stopPropagation()
  handleSearch()
}

/** 副图指标增删（自定义多选） */
function toggleIndicator(value: string): void {
  const i = subIndicators.value.indexOf(value)
  if (i >= 0) {
    subIndicators.value.splice(i, 1)
  } else {
    if (subIndicators.value.length >= 5) {
      ElMessage.warning('副图指标最多 5 个')
      return
    }
    subIndicators.value.push(value)
  }
  chartComp.value?.syncSubIndicators(subIndicators.value)
}

onMounted(() => {
  // 从 URL query 参数读取股票代码与周期（从其他页面跳转，如买卖点页双击行）
  const qCode = route.query.code
  if (qCode && typeof qCode === 'string' && qCode.trim()) {
    code.value = qCode.trim()
    codeInput.value = code.value
  }
  const qPeriod = route.query.period
  if (qPeriod && typeof qPeriod === 'string' && PERIOD_MAP[qPeriod]) {
    period.value = qPeriod
  }
  load()
})

// 页面缓存（design.md D10）：本页被 KeepAlive 缓存后，onMounted 不再执行，
// 带参跳入（自选 → kline?code=）需经此 watch 按新代码加载；
// query 缺省（普通切回）或与当前一致时保持缓存原样，不触发重载
watch(
  () => route.query,
  (q) => {
    const qCode = q.code
    if (typeof qCode === 'string' && qCode.trim()) {
      const c = qCode.trim()
      // 输入框始终同步为 URL 中的代码（即使与当前已加载代码一致）
      if (c !== codeInput.value) codeInput.value = c
      // 仅代码变化才触发重载；与当前一致时保持缓存数据原样
      if (c !== code.value) {
        code.value = c
        notifyContextChanged()
        load()
      }
    }
    // 周期变化（如买卖点页双击行带 period 跳入）：合法才应用，经 watch(period) 触发重载
    const qPeriod = q.period
    if (typeof qPeriod === 'string' && PERIOD_MAP[qPeriod] && qPeriod !== period.value) {
      period.value = qPeriod
    }
  },
)

// 周期切换触发重载
watch(period, () => {
  notifyContextChanged()
  load()
})

// 输入内容变化 → 重置 ↑↓ 浏览标志（D5）
watch(codeInput, () => {
  arrowBrowsed.value = false
})

// 数据加载后同步副图指标
watch(result, () => {
  if (result.value) {
    chartComp.value?.syncSubIndicators(subIndicators.value)
  }
})

onBeforeUnmount(() => {
  if (suggestTimer !== null) {
    clearTimeout(suggestTimer)
    suggestTimer = null
  }
})
</script>

<style scoped>
.kline-page {
  display: flex;
  flex-direction: column;
  /* AppShell content 区有 topnav(52px) + content padding(24px*2)，填满剩余视口 */
  height: calc(100vh - var(--topnav-h) - var(--sp-2xl) * 2);
  min-height: 520px;
  gap: var(--sp-sm);
}

.topbar {
  display: flex;
  align-items: center;
  gap: var(--sp-md);
  height: var(--topbar-h);
  padding: 0 var(--sp-lg);
  border-bottom: 1px solid var(--border-base);
  background: var(--bg-surface);
  flex-shrink: 0;
  position: relative;
  z-index: 20;
}
.topbar .topbar__spacer { flex: 1; }

.code-field {
  width: 220px;
}
.code-field :deep(.el-autocomplete) {
  width: 100%;
}
.code-field :deep(.el-input__wrapper) {
  background: var(--bg-surface);
  box-shadow: 0 0 0 1px var(--border-base) inset;
}
.code-field :deep(.el-input__wrapper.is-focus) {
  box-shadow: 0 0 0 1px var(--accent-base) inset, 0 0 14px var(--accent-glow);
}
.code-field :deep(.el-input__inner) {
  font-family: var(--font-mono);
  font-size: 13px;
  color: var(--text-primary);
}

/* 搜索候选下拉项：code + 名称（插槽内容带本组件 scope，可直接写 scoped 样式） */
.sug-item {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  padding: 2px 0;
}
.sug-item__code {
  width: 84px;
  flex-shrink: 0;
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 12px;
  color: var(--accent-hover);
}
.sug-item__name {
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sug-item__empty {
  font-size: 12px;
  color: var(--text-disabled);
}

.period-select {
  width: 110px;
}
.period-select :deep(.el-select__wrapper) {
  background: var(--bg-surface);
  box-shadow: 0 0 0 1px var(--border-base) inset;
}
.period-select :deep(.el-select__wrapper.is-focused) {
  box-shadow: 0 0 0 1px var(--accent-base) inset, 0 0 14px var(--accent-glow);
}

/* 日期定位选择器（顶栏） */
.range-picker {
  width: 170px;
}
.range-picker :deep(.el-input__wrapper) {
  background: var(--bg-surface);
  box-shadow: 0 0 0 1px var(--border-base) inset;
}
.range-picker :deep(.el-input__wrapper.is-focus) {
  box-shadow: 0 0 0 1px var(--accent-base) inset, 0 0 14px var(--accent-glow);
}
.range-picker :deep(.el-input__inner) {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-primary);
}

/* 副图指标自定义多选触发器 */
.indicator-trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 10px;
  background: var(--bg-surface);
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  color: var(--text-primary);
  font-size: 13px;
  cursor: pointer;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
  white-space: nowrap;
}
.indicator-trigger:hover {
  border-color: var(--border-strong);
}
.indicator-trigger__label {
  color: var(--text-secondary);
}
.indicator-trigger__val {
  color: var(--accent-hover);
  font-family: var(--font-mono);
  font-size: 12px;
  max-width: 96px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.indicator-trigger__chev {
  width: 14px;
  height: 14px;
  color: var(--text-disabled);
}

.indicator-menu {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.indicator-option {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  border-radius: var(--r-sm);
  cursor: pointer;
  font-size: 13px;
  color: var(--text-primary);
  transition: background 0.12s ease;
}
.indicator-option:hover {
  background: var(--bg-surface-hover);
}

/* 顶栏快捷入口 */
.topbar-action {
  gap: 5px;
}
.topbar-action__hint {
  font-size: 10px;
  padding: 1px 4px;
  border-radius: 3px;
  color: var(--text-disabled);
  background: var(--bg-surface);
  border: 1px solid var(--border-base);
}
.topbar-action :deep(.el-icon) {
  width: 14px;
  height: 14px;
}
.panel-toggle {
  width: 28px;
  padding: 0;
}
.panel-toggle :deep(.el-icon) {
  width: 15px;
  height: 15px;
}

/* 图例 */
.legend-trigger {
  width: 32px;
  height: 32px;
  display: grid;
  place-items: center;
  border-radius: var(--r-md);
  color: var(--text-secondary);
  cursor: pointer;
  transition: all 0.15s ease;
}
.legend-trigger:hover {
  background: var(--bg-surface-hover);
  color: var(--text-primary);
}
.legend-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--text-secondary);
  padding: 3px 0;
}
.legend-row .sw {
  width: 16px;
  height: 0;
  border-top: 2px solid var(--text-secondary);
}
.legend-row .sw--seg {
  border-color: var(--accent-base);
  border-top-width: 3px;
}
/* kline-unsure-dashed：未确认笔/段示意——同色虚线（笔灰/段蓝同语义，图例统一灰虚线示意） */
.legend-row .sw--unsure {
  border-top-style: dashed;
  border-color: var(--text-secondary);
}
.legend-row .sw--box {
  width: 16px;
  height: 9px;
  border: 1px dashed var(--text-secondary);
  border-top: none;
  border-radius: 1px;
}
.legend-row .sw--box2 {
  border-color: var(--accent-base);
  border-style: solid;
  background: var(--accent-dim);
}
.legend-row .dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
}
.legend-row .dot--buy { background: var(--rise); }
.legend-row .dot--sell { background: var(--fall); }
.legend-title {
  font-size: 11px;
  color: var(--text-disabled);
  letter-spacing: 0.08em;
  margin-bottom: 4px;
}

/* 主体：左面板 + 主图 */
.kline-body {
  flex: 1;
  min-height: 0;
  display: flex;
  gap: var(--sp-sm);
}

.kline-side {
  width: 320px;
  flex-shrink: 0;
  background: var(--bg-surface);
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  overflow: hidden;
  display: flex;
  flex-direction: column;
  transition: width 0.24s cubic-bezier(0.22, 1, 0.36, 1), border-color 0.24s ease;
}
.kline-side.is-collapsed {
  width: 0;
  border-width: 0;
}

.kline-side__tabs {
  display: flex;
  gap: 2px;
  border-bottom: 1px solid var(--border-base);
  padding: 0 var(--sp-sm);
  flex-shrink: 0;
}
.kline-side__tabs .tab {
  flex: 1;
  text-align: center;
  padding: 11px 0;
}
.kline-side__tabs .tab::after {
  left: 30%;
  right: 30%;
}
.kline-side__body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}

/* 主图区 */
.main-chart {
  flex: 1;
  min-width: 0;
  min-height: 320px;
  position: relative;
  overflow: hidden;
}
.chart__tag {
  position: absolute;
  top: 10px;
  right: 14px;
  left: auto;
  font-size: 12px;
  color: var(--text-secondary);
  font-family: var(--font-mono);
  letter-spacing: 0.04em;
  pointer-events: none;
  z-index: 5;
  white-space: nowrap;
  padding: 2px 8px;
  background: color-mix(in srgb, var(--bg-chart) 88%, transparent);
  border-radius: var(--r-sm);
}
</style>
