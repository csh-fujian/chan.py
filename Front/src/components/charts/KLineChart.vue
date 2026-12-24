<template>
  <div class="kline-chart-wrap">
    <div ref="chartRef" class="kline-chart-el" />
    <div v-if="loading" class="kline-chart-loading">
      <span>加载中…</span>
    </div>
    <div v-else-if="empty" class="kline-chart-empty">
      <span>无数据</span>
    </div>
    <!-- 量均线配置按钮：pane 为 canvas 无 DOM 注入点，用 HTML 浮层贴 VOL pane 右上角（kline-chart-change D2） -->
    <button
      v-if="volBtnPos"
      class="vol-config-btn"
      type="button"
      title="量均线配置"
      :style="{ top: `${volBtnPos.top}px`, left: `${volBtnPos.left}px` }"
      @click="volDialogVisible = true"
    >
      <el-icon><Setting /></el-icon>
    </button>
    <VolConfigDialog v-model="volDialogVisible" />
    <!-- 买卖点确认阶梯 hover 说明卡（bsp-ladder-change D5）：canvas overlay 无法用
         el-tooltip 包裹，走 chan_bsp 注册期注入的 hover 钩子 + 绝对定位浮层 -->
    <div
      v-if="bspLadderTip.show"
      class="bsp-ladder-tip"
      :class="{ 'is-pinned': bspLadderTip.pinned }"
      :style="{ top: `${bspLadderTip.top}px`, left: `${bspLadderTip.left}px` }"
    >
      <!-- 关闭按钮：钉住态必须能手动关（离开图标不会自动消失） -->
      <button
        type="button"
        class="tip-close"
        :title="bspLadderTip.pinned ? '关闭固定浮窗' : '关闭'"
        @click.stop="hideBspLadderTip(true)"
      >×</button>
      <div class="bsp-ladder-tip__head">
        <span class="bsp-ladder-tip__badge" :class="`badge--${ladderBadgeClass(bspLadderTip.ladder)}`">
          {{ bspLadderTip.ladder ? bspLadderTip.ladder : '未定级' }}
        </span>
        <span class="bsp-ladder-tip__dir" :class="bspLadderTip.isBuy ? 'text-rise' : 'text-fall'">
          {{ bspLadderTip.isBuy ? '买点' : '卖点' }}
        </span>
        <span class="bsp-ladder-tip__types mono">{{ bspLadderTip.typesLabel }}</span>
      </div>

      <!-- 主结论（chan-bsp-grading）：用户扫一眼就要能判断「能不能买」。
           内部编号（L2 / P2 …）留在上一行作辅助，这里给强度分 + 白话结论。
           未确认的点必须显式说明「还不能动手」并给出卡在哪一步，
           否则用户看到买点标记就以为可以进场。 -->
      <div
        v-if="bspLadderTip.grade"
        class="bsp-tip-grade"
        :class="`is-${gradeTone(bspLadderTip.grade.score)}`"
      >
        <div class="bsp-tip-grade__score">
          <span class="bsp-tip-grade__num mono">{{ bspLadderTip.grade.score }}</span>
          <span class="bsp-tip-grade__unit">/100</span>
          <span class="bsp-tip-grade__qual">{{ bspLadderTip.grade.grade }}</span>
        </div>
        <div class="bsp-tip-grade__advice">{{ bspLadderTip.grade.advice }}</div>
        <div v-if="!bspLadderTip.grade.confirmed && bspLadderTip.grade.blocked_by" class="bsp-tip-grade__blocked">
          <span class="bsp-tip-grade__warn">⚠ {{ bspLadderTip.grade.score >= 60 ? '待确认' : '未成立' }}</span>
          <span>{{ bspLadderTip.grade.blocked_by }}</span>
        </div>
        <div v-if="bspLadderTip.grade.disclaimer" class="bsp-tip-grade__disc">
          {{ bspLadderTip.grade.disclaimer }}
        </div>
      </div>

      <!-- 介入点候选（chan-entry-point-candidate 5.4）：暂时性语义——
           随数据推进会翻转，最终可能不再命中 -->
      <div v-if="bspLadderTip.entry" class="bsp-ladder-tip__row is-entry">
        <span class="bsp-ladder-tip__lv mono">介</span>
        <span class="bsp-ladder-tip__name">
          介入点候选 · {{ bspLadderTip.entryMethod === 'qjt' ? '区间套递归' : '辅助确认'
          }}{{ bspLadderTip.entryMethod === 'qjt' && bspLadderTip.entryLevel
            ? `（${bspLadderTip.entryLevel} 层）` : '' }}
        </span>
        <span class="bsp-ladder-tip__pos">候选</span>
      </div>
      <!-- 三轴区块（chan-bsp-ladder-change）：每个已达成的轴一行，
           未达成的轴不展示（证据缺席比「明确没有」更准确）。
           轴名与档名已改为白话（小级别印证 / 反转力度 / 初步成形…），
           编号留在左侧徽章里作辅助标识。
           悬浮某行 → 在固定浮窗内继续弹出该小层级的说明（二级浮窗），
           比 title 属性的浏览器原生提示更可控、也不会被浮窗遮挡。 -->
      <div class="bsp-ladder-tip__rows">
        <div
          v-for="info in ladderInfosOf(bspLadderTip.ladder)"
          :key="info.level"
          class="bsp-ladder-tip__row is-current"
          @mouseenter="showAxisDetail(info)"
          @mouseleave="hideAxisDetail"
        >
          <span class="bsp-ladder-tip__lv mono">{{ info.level }}</span>
          <span class="bsp-ladder-tip__name">{{ info.axis }} · {{ info.name }}</span>
          <span class="bsp-ladder-tip__pos">{{ info.kind === 'confirmed' ? '已成立' : '' }}</span>
        </div>
        <div v-if="!bspLadderTip.ladder" class="bsp-ladder-tip__row is-current">
          <span class="bsp-ladder-tip__lv mono">--</span>
          <span class="bsp-ladder-tip__name">无评估数据（该类买卖点暂不做证据分级，或数据不足）</span>
          <span class="bsp-ladder-tip__pos">--</span>
        </div>
      </div>
      <!-- 二级说明浮窗：解释某一行小层级「具体确认了什么 / 还差什么」 -->
      <div v-if="axisDetail.show" class="axis-detail">
        <div class="axis-detail__head">
          <span class="axis-detail__lv mono">{{ axisDetail.level }}</span>
          <span class="axis-detail__axis">{{ axisDetail.axis }}</span>
          <span class="axis-detail__name">{{ axisDetail.name }}</span>
        </div>
        <div class="axis-detail__desc">{{ axisDetail.desc }}</div>
      </div>
      <div class="bsp-ladder-tip__note">
        {{ bspLadderTip.entry
          ? '介入点为暂时性标记：随行情推进可能翻转（最终不再命中），历史已确认段不标注。'
          : LADDER_ORDER_NOTE }}
      </div>
    </div>

    <!-- 形态信号 hover 说明卡（chan-pattern-signal）：
         canvas 标签无法挂 el-tooltip，走注入的 hover 钩子 + 绝对定位浮层。
         说明「是什么形态、为什么成立、后市逻辑、要注意什么」。 -->
    <div
      v-if="patternTip.show"
      class="pattern-tip"
      :class="[patternTip.direction === 'sell' ? 'is-sell' : 'is-buy', { 'is-pinned': patternTip.pinned }]"
      :style="{ top: `${patternTip.top}px`, left: `${patternTip.left}px` }"
    >
      <!-- 关闭按钮：钉住态必须能手动关（离开标签不会自动消失） -->
      <button
        type="button"
        class="tip-close"
        :title="patternTip.pinned ? '关闭固定浮窗' : '关闭'"
        @click.stop="hidePatternTip(true)"
      >×</button>
      <div class="pattern-tip__head">
        <span class="pattern-tip__dir">
          {{ patternTip.isPredict
            ? (OUTCOME_TITLE[patternTip.outcome] || '预测')
            : (patternTip.direction === 'sell' ? '顶部形态' : '底部形态') }}
        </span>
        <span class="pattern-tip__name">{{ patternTip.name }}</span>
        <span class="pattern-tip__score mono">
          {{ patternTip.isPredict ? patternTip.preScore : patternTip.score
          }}<span class="pattern-tip__unit">/100</span>
        </span>
        <span v-if="patternTip.isPredict" class="pattern-tip__score-note">证据分</span>
      </div>
      <div class="pattern-tip__meta">
        <span class="pattern-tip__time mono">
          {{ patternTip.isPredict ? patternTip.preTime : patternTip.confirmTime }}
        </span>
        <span v-if="patternTip.isPredict ? patternTip.preQual : patternTip.qual" class="pattern-tip__qual">
          {{ patternTip.isPredict ? patternTip.preQual : patternTip.qual }}
        </span>
        <span v-if="!patternTip.isPredict && patternTip.invalid" class="pattern-tip__invalid">已失效</span>
        <!-- 弱信号段（45~59 确认分）：质量洼地提示（买点验证报告问题 4） -->
        <span v-if="!patternTip.isPredict && patternTip.weak" class="pattern-tip__weak">弱信号</span>
        <span v-if="patternTip.isPredict && patternTip.outcomeTime" class="pattern-tip__time mono">
          → {{ patternTip.outcomeTime }}
        </span>
      </div>
      <div v-if="patternTip.brief" class="pattern-tip__brief">{{ patternTip.brief }}</div>

      <!-- 预测专属区块：两族证据 + 三态说明 + 风控（仅预测浮窗渲染） -->
      <template v-if="patternTip.isPredict">
        <div v-if="patternTip.predictEvidence.length" class="pattern-tip__section">
          <div class="pattern-tip__label">提前预判证据</div>
          <ul class="pattern-tip__list">
            <li v-for="(line, i) in patternTip.predictEvidence" :key="i">{{ line }}</li>
          </ul>
        </div>
        <div v-if="OUTCOME_LABEL[patternTip.outcome]" class="pattern-tip__section">
          <div class="pattern-tip__label">当前状态</div>
          <div class="pattern-tip__text">{{ OUTCOME_LABEL[patternTip.outcome] }}</div>
        </div>
        <div v-if="patternTip.predictLogic.length" class="pattern-tip__section">
          <div class="pattern-tip__label">预测逻辑</div>
          <ul class="pattern-tip__list">
            <li v-for="(line, i) in patternTip.predictLogic" :key="i">{{ line }}</li>
          </ul>
        </div>
        <div v-if="patternTip.predictRisk" class="pattern-tip__veto">⚠ {{ patternTip.predictRisk }}</div>
      </template>

      <div v-if="patternTip.confirmDesc" class="pattern-tip__section">
        <div class="pattern-tip__label">确认条件</div>
        <div class="pattern-tip__text">{{ patternTip.confirmDesc }}</div>
      </div>
      <div v-if="patternTip.marketLogic.length" class="pattern-tip__section">
        <div class="pattern-tip__label">形态逻辑</div>
        <ul class="pattern-tip__list">
          <li v-for="(line, i) in patternTip.marketLogic" :key="i">{{ line }}</li>
        </ul>
      </div>
      <div v-if="patternTip.cautions.length" class="pattern-tip__section is-caution">
        <div class="pattern-tip__label">注意事项</div>
        <ul class="pattern-tip__list">
          <li v-for="(line, i) in patternTip.cautions" :key="i">{{ line }}</li>
        </ul>
      </div>
      <div v-if="patternTip.divergenceText" class="pattern-tip__divergence">
        ◆ MACD{{ patternTip.divergenceText }}
      </div>
      <div v-if="patternTip.vetoText" class="pattern-tip__veto">⚠ {{ patternTip.vetoText }}</div>
      <div class="pattern-tip__disc">
        <template v-if="patternTip.isPredict">
          预测分数为证据充分度（判据成立强度），非预期收益：高分仅代表量价
          证据更完整，不等于后市涨幅更大，不构成投资建议
        </template>
        <template v-else>形态证据充分度，不构成投资建议</template>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * KLineChart.vue — K 线 + 缠论 overlay 渲染
 * design.md D6：chart 实例非响应式，onMounted init，watch 命令式重载。
 */
import { onMounted, onActivated, onBeforeUnmount, ref, watch } from 'vue'
import {
  init,
  dispose,
  DomPosition,
  type Chart,
  type KLineData,
  type Indicator,
  type IndicatorCreate,
  type SmoothLineStyle,
  LineType,
  PolygonType,
  LoadDataType,
} from 'klinecharts'
import { Setting } from '@element-plus/icons-vue'
import type { ChanResult } from '@/api/types'
import {
  registerAllChanOverlays,
  chanBspLabel,
  bspBoxSize,
  vBspBoxSize,
  BADGE_LANES,
  setChanBspHoverHooks,
  resetChanBspHitRects,
  setChanPatternClickHooks,
  setChanSellPatternClickHooks,
  setChanPredictClickHooks,
  OUTCOME_SUFFIX,
  type ChanBspMeta,
  type ChanVBspMeta,
  type ChanBiMeta,
  type ChanSegMeta,
  type ChanPatternMeta,
  type ChanSellPatternMeta,
  type ChanPredictMeta,
  type PredictOutcome,
} from '@/components/chan'
import { getPatternMeta, type KlinePatternItem, type PatternMetaItem } from '@/api/modules/pattern'
import {
  gradeSummary,
  gradeTone,
  ladderInfos,
  ladderPosition,
  parseLadder,
  LADDER_ORDER_NOTE,
  type BspGrade,
  type LadderInfo,
} from '@/utils/bspLadder'
import {
  useVirtualBsp,
  findAnchorBarTimestamp,
} from '@/composables/useVirtualBsp'
import { registerVolIndicator } from '@/components/charts/volIndicator'
import { formatHandsAxis } from '@/utils/formatVolume'
import { createBollIndicator } from '@/components/charts/bollIndicator'
import {
  registerSubCandleOverlay,
  buildSubCandleOverlay,
} from '@/components/charts/subCandleOverlay'
import { getChartStyles } from '@/components/charts/chartStyles'
import { getChanPalette } from '@/components/chan/palette'
import { getKLine } from '@/api/modules/kline'
import { useChartConfigStore } from '@/stores/chartConfig'
import { useThemeStore } from '@/stores/theme'
import { useChartLegend } from '@/composables/useChartLegend'
import VolConfigDialog from '@/components/kline/VolConfigDialog.vue'

const props = defineProps<{
  result: ChanResult | null
  code?: string
  period?: string
}>()

const chartRef = ref<HTMLDivElement | null>(null)
const loading = ref(false)
const empty = ref(false)

// chart 实例非响应式（design.md D6）
let chart: Chart | null = null
let resizeObserver: ResizeObserver | null = null
/** 首屏数据是否已加载完毕，在此之前跳过增量加载 */
let initialLoadDone = false

/** 副图指标 pane id 前缀 */
const PANE_PREFIX = 'chan_sub_'
/** 副图总占比：默认 2 个副图合计占可用高度 20%，主图占 80% */
const SUB_PANE_TOTAL_RATIO = 0.2
/** 副图基准个数：占比按 2 个副图分摊，超过 2 个时副图高度不变、只压缩主图 */
const SUB_PANE_BASE_COUNT = 2
/** 可用高度无法测量时的副图兜底高度 */
const SUB_PANE_FALLBACK_HEIGHT = 130
/** 当前已创建的副图指标 → paneId 映射 */
const subPaneMap = new Map<string, string>()

/**
 * 计算单个副图 pane 高度：可用高度（容器 - X 轴 - 分隔线）的 10%。
 * 基准 2 个副图合计 20%（主图 80%）；超过 2 个时每个副图保持 10%，主图相应减少。
 */
function calcSubPaneHeight(): number {
  const c = chart as unknown as {
    _xAxisPane?: { getAxisComponent?: () => { getAutoSize?: () => number } }
    _separatorPanes?: Map<unknown, unknown>
    _chartStore?: { getStyles?: () => { separator?: { size?: number } } }
  } | null
  const containerHeight = chartRef.value?.clientHeight ?? 0
  if (containerHeight <= 0) return SUB_PANE_FALLBACK_HEIGHT
  const xAxisHeight = c?._xAxisPane?.getAxisComponent?.()?.getAutoSize?.() ?? 0
  const separatorSize = c?._chartStore?.getStyles?.()?.separator?.size ?? 0
  const separatorCount = c?._separatorPanes?.size ?? 0
  const usableHeight = containerHeight - xAxisHeight - separatorCount * separatorSize
  if (usableHeight <= 0) return SUB_PANE_FALLBACK_HEIGHT
  return Math.max(1, Math.floor((usableHeight * SUB_PANE_TOTAL_RATIO) / SUB_PANE_BASE_COUNT))
}

/** 按当前容器高度重设所有副图 pane 高度（保持 80/20 主副比例） */
function applySubPaneHeights(): void {
  if (!chart) return
  const height = calcSubPaneHeight()
  for (const paneId of subPaneMap.values()) {
    chart.setPaneOptions({ id: paneId, height })
  }
}

/** 红涨绿跌语义色走 palette（kline-chart-change 6.3，主题不变）；getChanPalette() 绘制时取 */

// ---------------------------------------------------------------------------
// 均线配置（kline-chart-change D1/D2）：chartConfig store 持久化，watch 后即时应用
// ---------------------------------------------------------------------------
const chartConfig = useChartConfigStore()
/** 主图 MA 挂载 pane（klinecharts 内建蜡烛 pane id） */
const MA_PANE_ID = 'candle_pane'

// ---------------------------------------------------------------------------
// 主题（kline-chart-change D3 / 任务 6.3）：theme store 驱动 setStyles +
// 覆盖层重建；overlay 绘制色经 getChanPalette()（读 <html data-theme>）实时取。
// ---------------------------------------------------------------------------
const themeStore = useThemeStore()

// ---------------------------------------------------------------------------
// 行情图例写方（kline-chart-change D7 / 任务 5.1、5.4）：
// 悬停跟随十字光标（subscribeAction onCrosshairChange），无悬停回退最新一根；
// prevClose 由 result.klines 本地推导。本组件只写共享状态（setSeries/attach），
// 展示在 StockPanel 头部（任务 5.3，主图左上角不再挂图例）。
// ---------------------------------------------------------------------------
const {
  setSeries: setLegendSeries,
  mergeSeries: mergeLegendSeries,
  attach: attachLegend,
  detach: detachLegend,
} = useChartLegend()

/** VOL 量均线配置按钮浮层位置（图表容器坐标系）；null = 不显示 */
const volBtnPos = ref<{ top: number; left: number } | null>(null)
const volDialogVisible = ref(false)
let volBtnRaf = 0

// ---------------------------------------------------------------------------
// 买卖点确认阶梯 hover 说明卡（bsp-ladder-change D5 / 任务 3.2）：
// chan_bsp overlay 注册期注入 hover 钩子（figure 命中 → meta + 鼠标坐标），
// 此处以绝对定位浮层渲染（canvas overlay 无法用 el-tooltip 包裹）。
// 缺 ladder 字段兜底「未定级」；浮层位置贴鼠标右上，右缘越界自动翻转。
// ---------------------------------------------------------------------------
interface BspLadderTip {
  show: boolean
  top: number
  left: number
  /** 是否被单击「钉住」：钉住后 onMouseLeave 不清屏，须点关闭按钮或双击图标 */
  pinned?: boolean
  /** 三轴组合串（`L2|L2-3|L3-2`）或 `L4` 或 null（未定级） */
  ladder: string | null
  /** 用户可读分级（chan-bsp-grading）：tooltip 顶部的主结论 */
  grade?: BspGrade | null
  isBuy: boolean
  typesLabel: string
  /** 介入点候选（chan-entry-point-candidate 5.4）：true 时展示暂时性语义说明行 */
  entry?: boolean
  /** 'qjt' 区间套递归 / 'aux' 辅助确认 */
  entryMethod?: string | null
  entryLevel?: number | null
}
const bspLadderTip = ref<BspLadderTip>({
  show: false, top: 0, left: 0, ladder: null, grade: null, isBuy: true, typesLabel: '',
  pinned: false,
})

/** 级别 → 徽章色（chan-bsp-ladder-change：按轴分色，与买卖点页级别列一致） */
function ladderBadgeClass(ladder: string | null): string {
  const infos = ladder ? ladderInfos(ladder) : []
  const kind = infos[0]?.kind
  if (kind === 'confirmed') return 'rise'
  if (kind === 'progress') return 'info'
  if (kind === 'corroboration') return 'success'
  if (kind === 'fractal') return 'warning'
  return 'default'
}

/** 组合串逐档展开（模板逐轴渲染；NULL/非法值返回空数组 → 未定级分支） */
function ladderInfosOf(ladder: string | null): LadderInfo[] {
  return ladder ? ladderInfos(ladder) : []
}

/**
 * 二级说明浮窗（悬浮固定浮窗里的某一行小层级）。
 *
 * 一级浮窗用一行 `轴 · 档` 概括，用户看不出「这个档具体确认了什么」。
 * 悬浮该行时在浮窗内继续展开 `LadderInfo.desc`（本就是一句白话说明），
 * 形成「买卖点 → 分层级 → 单层级含义」的逐层下钻。
 */
const axisDetail = ref<{ show: boolean; level: string; axis: string; name: string; desc: string }>({
  show: false, level: '', axis: '', name: '', desc: '',
})

function showAxisDetail(info: LadderInfo): void {
  axisDetail.value = {
    show: true,
    level: info.level,
    axis: info.axis,
    name: info.name,
    desc: info.desc,
  }
}

function hideAxisDetail(): void {
  axisDetail.value.show = false
}

/** 估算浮层尺寸（定宽 + 估算高：头部 + 4 行 + 脚注），用于越界翻转 */
const TIP_WIDTH = 300
const TIP_HEIGHT = 210
/**
 * 主结论区块（chan-bsp-grading）的额外高度：分数行 + 建议 + 卡点 + 免责 ≈ 96px。
 * 不加这一档，带 grade 的浮层在原估算高度外还有内容，越界翻转算不准，
 * 靠近图底部的买卖点会被浮层挡到屏幕外。
 */
const TIP_GRADE_EXTRA = 96
/** 浮层与鼠标的间隙 */
const TIP_GAP = 14

/**
 * 展示浮层（悬浮态）。三态语义（联动效果）：
 *  - hover 进入 → 展示，`pinned=false`
 *  - hover 离开 → 未钉住才关闭（`hideBspLadderTip`）
 *  - 单击图标 → 钉住（`pinBspLadderTip`）
 *  - 双击图标 / 点浮窗关闭按钮 → 强制关闭（`hideBspLadderTip(true)`）
 *
 * 已钉住时再 hover 其它点要「换人但保持钉住」：位置与内容跟着新点走，
 * pinned 不变 —— 否则用户钉住后滑过别的点，浮窗会被意外解钉。
 */
function showBspLadderTip(meta: ChanBspMeta, x: number, y: number): void {
  const label = chanBspLabel(meta.types, meta.isBuy, {
    entry: meta.entry,
    isSure: Boolean(meta.isSure ?? meta.grade?.confirmed),
    score: meta.grade?.score,
  })
  const tipH = TIP_HEIGHT + (meta.grade ? TIP_GRADE_EXTRA : 0)
  let left = x + TIP_GAP
  let top = y - tipH / 2
  // 容器宽高未知时用 chart DOM 兜底；右缘越界翻到鼠标左侧
  const wrapW = chartRef.value?.clientWidth ?? 0
  const wrapH = chartRef.value?.clientHeight ?? 0
  if (wrapW > 0 && left + TIP_WIDTH > wrapW) left = x - TIP_WIDTH - TIP_GAP
  if (top < 4) top = 4
  if (wrapH > 0 && top + tipH > wrapH - 4) top = Math.max(4, wrapH - tipH - 4)
  bspLadderTip.value = {
    show: true,
    top,
    left,
    // 原样传组合串：模板用 ladderInfosOf 逐轴展开（chan-bsp-ladder-change）
    ladder: meta.ladder ?? null,
    grade: meta.grade ?? null,
    isBuy: meta.isBuy,
    typesLabel: label,
    // 介入点候选（chan-entry-point-candidate 5.4）：暂时性语义说明行
    entry: meta.entry,
    entryMethod: meta.entryMethod,
    entryLevel: meta.entryLevel,
    // 换内容不动钉住态：钉住是「用户的意图」，不是「这一条的内容」
    pinned: bspLadderTip.value.pinned,
  }
}

/** 单击图标 → 钉住浮窗（离开图标也展示，须点关闭按钮或双击图标） */
function pinBspLadderTip(meta: ChanBspMeta, x: number, y: number): void {
  showBspLadderTip(meta, x, y)
  bspLadderTip.value.pinned = true
}

/**
 * 关闭浮窗。
 * @param force true = 用户显式关闭（关闭按钮 / 双击图标），钉住态也关；
 *              false = hover 离开，钉住态不关。
 */
function hideBspLadderTip(force = false): void {
  if (bspLadderTip.value.pinned && !force) return
  bspLadderTip.value.show = false
  bspLadderTip.value.pinned = false
}

// ---------------------------------------------------------------------------
// 形态信号 hover 说明卡（chan-pattern-signal 第 2 点：悬浮解释形态逻辑）
// hover 钩子由 chan_pattern / chan_sell_pattern 注册期注入，这里渲染 HTML 浮层。
// 文案来源：/api/pattern/meta（brief / confirm_desc / market_logic / cautions），
// 信号自身的分数、确认时间取自 lastResult.pattern。
// ---------------------------------------------------------------------------
interface PatternTipState {
  show: boolean
  top: number
  left: number
  /** 是否被单击「钉住」：钉住后 onMouseLeave 不清屏，须点关闭按钮或双击标签 */
  pinned: boolean
  direction: 'buy' | 'sell'
  name: string
  type: string
  score: number
  qual: string
  invalid: boolean
  /** 弱信号段（45~59 确认分）：浮窗显示质量洼地提示 */
  weak: boolean
  confirmTime: string
  brief: string
  confirmDesc: string
  marketLogic: string[]
  cautions: string[]
  vetoText: string
  /** MACD 背离附加分白话（如「顶背离 共振 +20」；无背离为空） */
  divergenceText: string

  // --- 预测三态（XXX-预，2026-11-29）：仅预测浮窗填充，其余为空 --------
  /** 是否为预测点浮窗（模板据此切换标题与区块） */
  isPredict: boolean
  /** 预测可信度（与 score 分开：预测分永远 ≤95） */
  preScore: number
  preQual: string
  /** 预测 / 预测确认 / 预测失败 */
  outcome: 'pending' | 'confirmed' | 'failed' | ''
  preTime: string
  outcomeTime: string
  /** 两族判据的白话（缩量比 / 承接比 / MACD 求和） */
  predictEvidence: string[]
  /** 预测说明（PREDICT_META.logic + risk + outcome 白话） */
  predictLogic: string[]
  predictRisk: string
}

function emptyPatternTip(): PatternTipState {
  return {
    show: false,
    top: 0,
    left: 0,
    pinned: false,
    direction: 'buy',
    name: '',
    type: '',
    score: 0,
    qual: '',
    invalid: false,
    weak: false,
    confirmTime: '',
    brief: '',
    confirmDesc: '',
    marketLogic: [],
    cautions: [],
    vetoText: '',
    divergenceText: '',
    isPredict: false,
    preScore: 0,
    preQual: '',
    outcome: '',
    preTime: '',
    outcomeTime: '',
    predictEvidence: [],
    predictLogic: [],
    predictRisk: '',
  }
}

const patternTip = ref<PatternTipState>(emptyPatternTip())

/** 形态元数据缓存（type → 静态文案）；/api/pattern/meta 失败时留空，浮层退化为信号自身字段 */
const patternMetaMap = ref<Record<string, PatternMetaItem>>({})
/** 一票否决原因键 → 白话 */
const patternVetoText = ref<Record<string, string>>({})
let patternMetaLoaded = false

async function loadPatternMeta(): Promise<void> {
  if (patternMetaLoaded) return
  patternMetaLoaded = true
  try {
    const res = await getPatternMeta()
    patternMetaMap.value = res?.patterns ?? {}
    patternVetoText.value = res?.veto_text ?? {}
  } catch (e) {
    // 文案是锦上添花：拉不到不影响图上的标记本身，浮层只显示信号自带字段
    console.warn('[KLineChart.loadPatternMeta] 形态元数据加载失败，悬浮说明将退化为简版', {
      error: e instanceof Error ? e.message : String(e),
    })
  }
}

const PATTERN_TIP_WIDTH = 320
const PATTERN_TIP_GAP = 14

/** 组装并展示形态说明浮层（右缘/下缘越界翻转）。
 *  三态语义同 `showBspLadderTip`：hover 展示、离开未钉住才关、单击钉住、双击/关闭按钮强关。 */
function showPatternTip(
  meta: { name: string; type: string; score: number; qual: string; invalid: boolean; weak?: boolean },
  direction: 'buy' | 'sell',
  x: number,
  y: number,
): void {
  const result = lastResult
  // 同类型可能有多条信号：优先取分数、确认时间都对得上的那一条
  const hit =
    result?.pattern?.find(
      (p) => p.type === meta.type && p.score === meta.score && (p.direction ?? 'buy') === direction,
    ) ?? result?.pattern?.find((p) => p.type === meta.type)
  const md = patternMetaMap.value[meta.type]
  // 浮层高度随内容变化（有的形态 3 条逻辑、有的 5 条），故用估高做越界钳制
  const logicCount = md?.market_logic?.length ?? 0
  const cautionCount = (md?.cautions ?? hit?.cautions ?? []).length
  const estH = 132 + logicCount * 20 + cautionCount * 20 + (hit?.veto ? 22 : 0)
  let left = x + PATTERN_TIP_GAP
  let top = y - estH / 2
  const wrapW = chartRef.value?.clientWidth ?? 0
  const wrapH = chartRef.value?.clientHeight ?? 0
  if (wrapW > 0 && left + PATTERN_TIP_WIDTH > wrapW) left = x - PATTERN_TIP_WIDTH - PATTERN_TIP_GAP
  if (left < 4) left = 4
  if (top < 4) top = 4
  if (wrapH > 0 && top + estH > wrapH - 4) top = Math.max(4, wrapH - estH - 4)
  patternTip.value = {
    ...emptyPatternTip(),
    show: true,
    top,
    left,
    // 换内容不动钉住态（同 showBspLadderTip）
    pinned: patternTip.value.pinned,
    direction,
    name: md?.name || meta.name,
    type: meta.type,
    score: meta.score,
    qual: meta.qual,
    invalid: meta.invalid,
    weak: meta.weak === true,
    confirmTime: hit?.confirm_time ?? '',
    brief: md?.brief ?? '',
    confirmDesc: md?.confirm_desc ?? '',
    marketLogic: md?.market_logic ?? [],
    cautions: md?.cautions ?? hit?.cautions ?? [],
    vetoText: hit?.veto ? (patternVetoText.value[hit.veto] ?? '') : '',
    divergenceText: formatDivergenceText(hit?.divergence),
  }
}

/** MACD 背离附加分 → 浮窗白话（无背离返回空串不渲染） */
function formatDivergenceText(d?: KlinePatternItem['divergence']): string {
  if (!d) return ''
  const label = d.type === 'top' ? '顶背离' : '底背离'
  const deg = d.strength >= 1 ? '重度' : d.strength >= 0.7 ? '中度' : '轻度'
  return `${label}（${deg}）形态动能共振 +${d.bonus} 分`
}

/** 单击形态标签 → 钉住浮窗 */
function pinPatternTip(
  meta: { name: string; type: string; score: number; qual: string; invalid: boolean; weak?: boolean },
  direction: 'buy' | 'sell',
  x: number,
  y: number,
): void {
  showPatternTip(meta, direction, x, y)
  patternTip.value.pinned = true
}

/** 预测浮窗标题（三态） */
const OUTCOME_TITLE: Record<string, string> = {
  pending: '预测 · 待定',
  confirmed: '预测 · 已确认',
  failed: '预测 · 已失败',
}

/** 三态白话（与后端 PREDICT_META.outcome 同文案），模板直接用 */
const OUTCOME_LABEL: Record<string, string> = {
  pending: '预测中：已给出预判，尚未站上参考线，也未跌破保护位',
  confirmed: '预测确认：收盘站上参考线，形态进入正式确认阶段',
  failed: '预测失败：跌破结构低点保护位，预判被市场否证',
}

/** 预测证据 → 白话行（把 evidence 里的量柱求和/缩量比/承接比说成人话） */
function formatPredictEvidence(ev: Record<string, unknown> | undefined): string[] {
  if (!ev || Object.keys(ev).length === 0) return []
  const num = (k: string) => (typeof ev[k] === 'number' ? (ev[k] as number) : null)
  const out: string[] = []
  const dist = num('dist_to_ref')
  // 杯柄：四步量能节奏（下跌缩量 → 柄底极致缩量 → 底分型 → 右根放量）
  // 与 W 底模版的两族判据不是同一套证据，分开渲染
  if (ev.family === 'cup_handle_vol_rhythm') {
    const dv = num('decline_vol_ratio')
    if (dv !== null) out.push(`① 杯体下跌段量能萎缩到 ${(dv * 100).toFixed(0)}%（越小抛压越尽）`)
    const hs = num('handle_shrink')
    if (hs !== null) {
      out.push(
        `② 柄区均量缩到自身前段回落量的 ${(hs * 100).toFixed(0)}%` + '，极致缩量',
      )
    }
    out.push('③ 柄底起形成三 K 底分型')
    const vr = num('vol_ratio_vs_handle')
    if (vr !== null) out.push(`④ 底分型右根放量 ${vr.toFixed(2)} 倍于柄区均量（放量即为预测点）`)
    if (dist !== null) out.push(`距突破线（柄区高点）${(dist * 100).toFixed(1)}%`)
    return out
  }
  const shrink = num('shrink')
  const s1 = num('s1_vol')
  const s3 = num('s3_vol')
  if (shrink !== null) {
    out.push(
      `第一族 抛压衰竭：第三段量柱 ${s3?.toFixed(0) ?? '-'} vs 第一段 ${s1?.toFixed(0) ?? '-'}` +
        `（缩量 ${(shrink * 100).toFixed(0)}%，${ev.fam1_ok ? '已衰竭' : '未衰竭'}）`,
    )
  }
  const volUp = num('vol_up')
  const v4 = num('v4_avg')
  const v2 = num('v2_avg')
  if (volUp !== null) {
    out.push(
      `第二族 承接回归：本段均量 ${v4?.toFixed(0) ?? '-'} vs 前段 ${v2?.toFixed(0) ?? '-'}` +
        `（承接比 ${volUp.toFixed(2)}，${ev.fam2_ok ? '已回归' : '未回归'}）`,
    )
  }
  const mg = num('macd_gain')
  if (mg !== null && mg > 0) out.push(`MACD 柱求和收敛 ${(mg * 100).toFixed(0)}%（动能佐证）`)
  if (dist !== null) out.push(`距参考线 ${(dist * 100).toFixed(1)}%`)
  return out
}

/** 预测点悬浮/单击 → 说明浮窗（含三态与两族证据） */
function showPredictTip(meta: ChanPredictMeta, x: number, y: number): void {
  // 回查唯一键 (type, preIdx, preTime, tier)：同屏同形态同分数的多个预测点
  // 此前只按 type+score 匹配会取错证据；preIdx/preTime 是预测 K 线的全局下标
  // 与日期，分档形态再加 tier（圆弧底同一形态有 30°/60° 两个预点）。
  // 兜底链：精确 → 同形态任一（理论上不会走到，仅在 meta 与 pattern 短暂
  // 失配的竞态窗口）。
  const hit = lastResult?.pattern?.find(
    (p) =>
      p.type === meta.type &&
      p.predict &&
      (p.predict.tiers?.some(
        (t) => t.pre_idx === meta.preIdx && t.tier === meta.tier,
      ) ??
        (meta.tier == null &&
          p.predict.pre_idx === meta.preIdx &&
          p.predict.pre_time === meta.preTime)),
  ) ?? lastResult?.pattern?.find((p) => p.type === meta.type && p.predict)
  const pr = hit?.predict
  // 分档形态：浮窗展示该档自己的分数/三态/证据，不是主预测点的
  const tierRow = meta.tier != null
    ? pr?.tiers?.find((t) => t.pre_idx === meta.preIdx && t.tier === meta.tier)
    : undefined
  const md = patternMetaMap.value[meta.type]
  const evLines = formatPredictEvidence(
    (tierRow?.evidence ?? pr?.evidence) as Record<string, unknown> | undefined,
  )
  if (meta.tier != null) {
    evLines.unshift(`档位：C 点张角 ∠DCB = ${Math.round(meta.tier)}°（接近锅沿分档）`)
  }
  const estH = 150 + evLines.length * 20 + (md?.cautions?.length ?? 0) * 20
  let left = x + PATTERN_TIP_GAP
  let top = y - estH / 2
  const wrapW = chartRef.value?.clientWidth ?? 0
  const wrapH = chartRef.value?.clientHeight ?? 0
  if (wrapW > 0 && left + PATTERN_TIP_WIDTH > wrapW) left = x - PATTERN_TIP_WIDTH - PATTERN_TIP_GAP
  if (left < 4) left = 4
  if (top < 4) top = 4
  if (wrapH > 0 && top + estH > wrapH - 4) top = Math.max(4, wrapH - estH - 4)
  patternTip.value = {
    ...emptyPatternTip(),
    show: true,
    top,
    left,
    pinned: patternTip.value.pinned,
    isPredict: true,
    direction: meta.direction,
    name: md?.name || meta.name,
    type: meta.type,
    preScore: meta.score,
    preQual: meta.qual,
    outcome: meta.outcome,
    preTime: tierRow?.pre_time ?? pr?.pre_time ?? '',
    outcomeTime: tierRow?.outcome_time ?? pr?.outcome_time ?? '',
    brief: md?.brief ?? '',
    confirmDesc: md?.confirm_desc ?? '',
    cautions: md?.cautions ?? [],
    predictEvidence: evLines,
    predictLogic: meta.tier != null
      ? [
          '圆弧底按「C 点张角 ∠DCB」分档：刚刚 30° / 60° 时各触发一次预测（90° 已回锅沿，交给确认）',
          '判据：D 左侧 T1 天的量能/MACD 对比 —— 右侧（锅底→D）均量或均动能强于左侧，即认定承接回归',
          '档位越靠后（60°）离锅沿越近、恢复度越高，得分通常更高，但剩余空间更小',
        ]
      : [
          '预测点在突破之前，本质是左侧试仓：形态可能失败、突破可能无量',
          '两族判据：① 二次探底缩量/MACD 收敛（抛压衰竭）② 本段承接量能与动能强于前段',
        ],
    predictRisk: '请控制仓位；跌破结构低点保护位即预测失败，应及时止损',
  }
}

/** 预测标签单击 → 钉住浮窗 */
function onPredictFigureClick(meta: ChanPredictMeta, x: number, y: number): void {
  showPredictTip(meta, x, y)
  patternTip.value.pinned = true
}

/**
 * 关闭形态浮窗。
 * @param force true = 用户显式关闭（关闭按钮 / 双击标签），钉住态也关；
 *              false = hover 离开，钉住态不关。
 */
function hidePatternTip(force = false): void {
  if (patternTip.value.pinned && !force) return
  if (patternTip.value.show) patternTip.value.show = false
  patternTip.value.pinned = false
}

/** 构造 MA 指标创建/覆盖参数：calcParams 天数 + 逐线颜色 */
function mainMaIndicator(): IndicatorCreate {
  const list = chartConfig.mainMA
  return {
    name: 'MA',
    calcParams: list.map((m) => m.days),
    // lines 与 calcParams 位置对应。必须给出完整线型字段：实例 styles 会整段替换库默认值
    // （formatValue 不做逐字段合并），缺 dashedValue 会在 IndicatorView.drawImp 合并线段时崩溃
    styles: {
      lines: list.map(
        (m): SmoothLineStyle => ({
          style: LineType.Solid,
          smooth: false,
          size: 1,
          dashedValue: [2, 2],
          color: m.color,
        }),
      ),
    },
  }
}

/**
 * 应用主图均线配置：
 * - 空列表 → removeIndicator 移除 MA
 * - 已有实例 → overrideIndicator 原地更新（regenerateFigures 按新参数重建线）
 * - 缺失（初始化/被移除后）→ createIndicator 挂回 candle_pane
 * applyResult 重放走同一路径，保证切换股票/周期后配置仍生效。
 */
function applyMainMa(): void {
  if (!chart) return
  if (chartConfig.mainMA.length === 0) {
    chart.removeIndicator(MA_PANE_ID, 'MA')
    return
  }
  const existing = chart.getIndicatorByPaneId(MA_PANE_ID, 'MA') as Indicator | null
  if (existing) {
    chart.overrideIndicator(mainMaIndicator(), MA_PANE_ID)
  } else {
    chart.createIndicator(mainMaIndicator(), false, { id: MA_PANE_ID })
  }
}

/** 应用量均线配置到 VOL 副图（pane 不存在时跳过，创建时已带 calcParams） */
function applyVolMa(): void {
  if (!chart) return
  const paneId = subPaneMap.get('VOL')
  if (!paneId) return
  chart.overrideIndicator(
    { name: 'VOL', calcParams: chartConfig.volMA.map((v) => v.days) },
    paneId,
  )
}

/** 重算 VOL 配置按钮浮层位置（pane 布局在 resize/增删副图后变化，rAF 等布局落定） */
function scheduleVolBtnUpdate(): void {
  if (volBtnRaf) cancelAnimationFrame(volBtnRaf)
  volBtnRaf = requestAnimationFrame(() => {
    volBtnRaf = 0
    updateVolConfigBtn()
  })
}

function updateVolConfigBtn(): void {
  if (!chart) {
    volBtnPos.value = null
    return
  }
  const paneId = subPaneMap.get('VOL')
  if (!paneId) {
    volBtnPos.value = null
    return
  }
  // Main 区域（不含右侧 y 轴）bounding：按钮贴 VOL pane 绘图区右上角
  const b = chart.getSize(paneId, DomPosition.Main)
  if (!b || b.width <= 0) {
    volBtnPos.value = null
    return
  }
  volBtnPos.value = { top: b.top + 3, left: b.left + b.width - 25 }
}

/** 移除全部缠论覆盖层（按 name 匹配；切周期/股票、加载失败、主题切换时调用） */
function clearChanOverlays(): void {
  if (!chart) return
  // chan_sell_pattern：顶部形态信号（chan-pattern-sell-signal 任务 3.2）
  const names = ['chan_bi', 'chan_seg', 'chan_zs', 'chan_bsp', 'chan_vbsp', 'chan_pattern', 'chan_sell_pattern'] as const
  for (const name of names) {
    chart.removeOverlay({ name })
  }
}

/** 移除 BOLL 副图 sub_candle 蜡烛柱（按 name 匹配） */
function clearSubCandle(): void {
  if (!chart) return
  chart.removeOverlay({ name: 'sub_candle' })
}

// ---------------------------------------------------------------------------
// 买卖点标记重建（kline-chart-change D5/D6 / 任务 3.x、4.3）
// ---------------------------------------------------------------------------
/** 最近一次 applyResult 的数据（虚拟买卖点异步到达后据此重建 bsp overlay） */
let lastResult: ChanResult | null = null
/** lastResult 对应的股票 code（虚拟买卖点数据防串号比对用） */
let appliedCode = ''

/** 监控数据 → 虚拟买卖点（任务 4.1）：code 变化时拉取，数据到达后触发重建 */
const { state: virtualBsp, load: loadVirtualBsp } = useVirtualBsp()

/**
 * 重建 chan_bsp / chan_vbsp 买卖点覆盖层。两个 overlay 须同批重建：
 * 共存左右排布（虚拟左移 / 缠论右移）需要同时拿到双方标记，且双方都按
 * 「本地日历日吸附到 bar」后的 bar 时间戳判定同 bar。
 * 触发点：applyResult（新数据）与虚拟买卖点数据到达（异步，不阻塞渲染）。
 */
function rebuildBspOverlays(): void {
  if (!chart) return
  // removeOverlay 按 name 匹配（见 clearChanOverlays 注释）
  chart.removeOverlay({ name: 'chan_bsp' })
  chart.removeOverlay({ name: 'chan_vbsp' })
  // 旧框体的屏幕坐标随 overlay 一起作废（否则点击会命中已不存在的点）
  resetChanBspHitRects()
  // 技术选项「缠论」关闭 → 买卖点标记一并隐藏（虚拟买卖点仍属缠论结构体系）
  if (!chartConfig.showChan) return
  const result = lastResult
  if (!result) return

  // bar 时间戳 → high/low（写入 extendData，绘制端 yAxis.convertToPixel 换算锚点）
  const barByTs = new Map<number, { high: number; low: number }>()
  for (const k of result.klines) {
    barByTs.set(k.timestamp, { high: k.high, low: k.low })
  }

  // —— 缠论买卖点：吸附到所在 bar（time_key 可能含时分，按日取 bar）——
  interface BspMark {
    isBuy: boolean
    types: string[]
    v: number
    barTs: number
    high: number
    low: number
    /** 确认阶梯级别（bsp-ladder-change 3.1）：保留不再丢弃；缺失 = 未定级 */
    ladder?: string
    /** 是否已确认（bsp-sure-annotation）：依托线段已确认为 true */
    isSure: boolean
    /** 用户可读分级（chan-bsp-grading）：强度分 / 强弱 / 操作建议 / 卡在哪 */
    grade?: BspGrade
    /** 介入点候选（chan-entry-point-candidate 5.2）：三字段透传（tooltip 用） */
    entry?: boolean
    entryMethod?: string | null
    entryLevel?: number | null
  }
  const chanMarks: BspMark[] = []
  let chanDropped = 0
  for (const b of result.bsp) {
    const barTs = findAnchorBarTimestamp(result.klines, b.t)
    const bar = barTs !== null ? barByTs.get(barTs) : undefined
    if (barTs === null || !bar) {
      chanDropped++
      continue
    }
    chanMarks.push({
      isBuy: b.is_buy,
      types: b.types,
      v: b.v,
      barTs,
      high: bar.high,
      low: bar.low,
      // 组合串原样透传（chan-bsp-ladder-change）；非法值置 undefined → 未定级兜底
      ladder: b.ladder && ladderInfos(b.ladder).length ? b.ladder : undefined,
      isSure: Boolean(b.is_sure || b.grade?.confirmed),
      grade: b.grade ?? undefined,
      entry: b.entry ?? false,
      entryMethod: b.entry_method,
      entryLevel: b.entry_level,
    })
  }

  // —— 虚拟买卖点：仅当 monitor 数据的 code 与当前图表一致（异步数据防串号）——
  interface VBspMark {
    isBuy: boolean
    klType?: string
    v: number
    barTs: number
    high: number
    low: number
  }
  const vMarks: VBspMark[] = []
  let vDropped = 0
  const vb = virtualBsp.value
  if (vb.code === appliedCode) {
    for (const p of vb.items) {
      const barTs = findAnchorBarTimestamp(result.klines, p.t)
      const bar = barTs !== null ? barByTs.get(barTs) : undefined
      if (barTs === null || !bar) {
        vDropped++
        continue
      }
      vMarks.push({ isBuy: p.isBuy, klType: p.klType, v: p.v, barTs, high: bar.high, low: bar.low })
    }
  }
  if (chanDropped > 0 || vDropped > 0) {
    console.warn('[KLineChart.rebuildBspOverlays] 部分买卖点未吸附到 K 线 bar，已跳过', {
      chanDropped,
      vDropped,
      code: appliedCode,
    })
  }

  // —— 同 bar 双方共存 → 左右排布（任务 4.3）：虚拟左移、缠论右移 ——
  const chanBars = new Set(chanMarks.map((m) => m.barTs))
  const coexistBars = new Set<number>()
  for (const m of vMarks) {
    if (chanBars.has(m.barTs)) coexistBars.add(m.barTs)
  }

  // —— 缠论买卖点 overlay（矩形框，任务 3.1/3.2/4.3）——
  if (chanMarks.length > 0) {
    const bspPoints: Array<{ timestamp: number; value: number }> = []
    const bspMeta: ChanBspMeta[] = []
    const stackCnt = new Map<string, number>()
    for (const m of chanMarks) {
      // 同 bar 同向多标记 → 垂直堆叠序号（任务 3.2）
      const key = `${m.barTs}_${m.isBuy ? 'b' : 's'}`
      const stackIndex = stackCnt.get(key) ?? 0
      stackCnt.set(key, stackIndex + 1)
      // 共存时右移半个框宽 + 2px，与虚拟标记并排（任务 4.3）
      const { width } = bspBoxSize(
        chanBspLabel(m.types, m.isBuy, {
          entry: m.entry,
          isSure: m.isSure,
          score: m.grade?.score,
        }),
      )
      const xOffset = coexistBars.has(m.barTs) ? width / 2 + 2 : 0
      bspPoints.push({ timestamp: m.barTs, value: m.v })
      bspMeta.push({
        isBuy: m.isBuy,
        types: m.types,
        pointIndex: bspPoints.length - 1,
        high: m.high,
        low: m.low,
        stackIndex,
        xOffset,
        ladder: m.ladder,
        isSure: m.isSure,
        grade: m.grade,
        entry: m.entry,
        entryMethod: m.entryMethod,
        entryLevel: m.entryLevel,
      })
    }
    chart.createOverlay({
      name: 'chan_bsp',
      lock: true,
      points: bspPoints,
      extendData: bspMeta,
    })
  }

  // —— 虚拟买卖点 overlay（圆形框，任务 4.2/4.3）——
  if (vMarks.length > 0) {
    const vPoints: Array<{ timestamp: number; value: number }> = []
    const vMeta: ChanVBspMeta[] = []
    const stackCnt = new Map<string, number>()
    for (const m of vMarks) {
      const key = `${m.barTs}_${m.isBuy ? 'b' : 's'}`
      const stackIndex = stackCnt.get(key) ?? 0
      stackCnt.set(key, stackIndex + 1)
      // 共存时左移半个胶囊宽 + 2px，与缠论标记并排（任务 4.3）
      const xOffset = coexistBars.has(m.barTs)
        ? -(vBspBoxSize(m.isBuy, m.klType).width / 2 + 2)
        : 0
      vPoints.push({ timestamp: m.barTs, value: m.v })
      vMeta.push({
        isBuy: m.isBuy,
        klType: m.klType,
        pointIndex: vPoints.length - 1,
        high: m.high,
        low: m.low,
        stackIndex,
        xOffset,
      })
    }
    chart.createOverlay({
      name: 'chan_vbsp',
      lock: true,
      points: vPoints,
      extendData: vMeta,
    })
  }
}

// ---------------------------------------------------------------------------
// 形态信号覆盖层（chan-pattern-buy-signal 任务 5.2/5.3）
// ---------------------------------------------------------------------------

/** 最近一次 rebuild 的形态弹窗上下文（点击标签 → 弹注意事项） */
export interface PatternTipItem {
  name: string
  type: string
  score: number
  qual: string
  invalid: boolean
  cautions: string[]
  confirmTime: string
  volumeRatio: number
}

/** 模式匹配完的形态标记（吸附到 bar 时间戳） */
interface PatternMark {
  item: KlinePatternItem
  beginTs: number
  confirmTs: number
  keyPts: { timestamp: number; value: number }[]
  /** 安全带层级（创建期分配；-1 = 同屏过密，退化为小方块标记） */
  lane?: number
  /** 弱信号段标记（确认分 45~59）：标签带「弱」后缀、浮窗提示 */
  weak?: boolean
}

/** 形态点击回调 → 父组件弹注意事项弹窗（任务 5.3） */
const emitPatternClick = defineEmits<{ patternClick: [tip: PatternTipItem] }>()

function rebuildPatternOverlay(): void {
  if (!chart) return
  chart.removeOverlay({ name: 'chan_pattern' })
  chart.removeOverlay({ name: 'chan_sell_pattern' })
  chart.removeOverlay({ name: 'chan_predict' })
  hidePatternTip(true)
  // 技术选项「买卖形态」关闭 → 只清不建
  if (!chartConfig.showPattern) return
  const result = lastResult
  const patterns = result?.pattern
  if (!result || !patterns || patterns.length === 0) return

  const idxByTs = new Map<number, number>()
  result.klines.forEach((k, i) => idxByTs.set(k.timestamp, i))
  const tsByIdx = result.klines.map((k) => k.timestamp)

  // 按 direction 分流（chan-pattern-sell-signal 任务 3.3）：
  // buy → chan_pattern（买点形态 overlay），sell → chan_sell_pattern（独立卖点 overlay）
  const buyMarks: PatternMark[] = []
  const sellMarks: PatternMark[] = []
  for (const p of patterns) {
    // 未确认的 pending 预测行（confirmed=false）不画确认标签 —— 它的
    // confirm_* 字段只是锚点兜底（=预测 K 线），画出来就成了「未确认形态
    // 挂确认标签」的错位；预测标识由 buildPredictOverlay 独立绘制。
    // 买/卖两向同规：卖向顶部形态同样有 pending 行（2026-11-29 十二种逃顶扩展）。
    if (p.predict?.outcome === 'pending' && p.confirmed === false) {
      continue
    }
    // 弱信号分级（买点验证报告 2026-12-01 结论，问题 4）：
    //   - 确认点 score < 45：20 根胜率 21%（低于随机基线 30~40%），默认
    //     隐藏，用户在「技术选项」里开「弱信号」才显示；
    //   - 预测点不按分数过滤（预分 45-59 段胜率反而最高 66%，低分预点是
    //     左侧低位介入的红利），按三态过滤 failed 隐藏（引擎 failed 判定
    //     胜率仅 2%，区分度极强）—— 在 buildPredictOverlay 内处理。
    //   - 45~59 的确认点是「质量洼地」（胜率 30%）但不至于负信息：保留
    //     展示，标签带「弱」后缀 + 浮窗提示，不与高分混排。
    if (!chartConfig.showWeakSignal && p.confirmed !== false && p.score < 45) {
      continue
    }
    const isWeakBand = p.confirmed !== false && p.score >= 45 && p.score < 60
    // key_points/struct 端点用原始 K 线下标 → 时间戳（越界丢弃该点）
    const beginTs = tsByIdx[p.struct_begin_idx]
    const confirmTs = tsByIdx[p.confirm_idx]
    if (beginTs === undefined || confirmTs === undefined) continue
    const keyPts: { timestamp: number; value: number }[] = []
    for (const kp of p.key_points ?? []) {
      const ts = tsByIdx[kp.idx]
      if (ts !== undefined) keyPts.push({ timestamp: ts, value: kp.price })
    }
    const mark: PatternMark = { item: p, beginTs, confirmTs, keyPts }
    if (p.direction === 'sell') sellMarks.push(mark)
    else buyMarks.push(mark)
    // 弱信号段（45~59 确认分）：标签带「弱」后缀，浮窗提示（见 showPatternTip）
    if (isWeakBand) mark.weak = true
  }

  // 每个形态信号独立创建一个 overlay 实例：chan_pattern/chan_sell_pattern 的
  // createPointFigures/onClick 都是单 meta 语义（extendData=单个 meta，只画
  // coordinates[0..1+keyCount)）。此前把全部信号合并进一个实例（points 数组 +
  // extendData 数组），createPointFigures 只消费 coordinates[0..1]——整份信号
  // 只画出了第一个（1990 年的画面外），图上完全看不到任何形态标识。
  // klinecharts 的 overlay points 是「该实例自己的点列」，不存在跨实例共享偏移。
  //
  // 标签层级（lane）在**创建期**按信号密度一次性算好：各 overlay 实例的
  // createPointFigures 看不到彼此，绘制期无法就地避让（用时间窗共享表会随
  // 重绘帧率抖动）。这里按「同向、确认 bar 相距 ≤ LANE_WINDOW_BARS 根」聚簇，
  // 每簇只给分数最高的几个信号分配标签层，其余退化为小方块标记 ——
  // 否则一屏几十上百个卖点信号会糊成一堵文字墙，比不标更难看。
  // 判据只看 bar 下标，与缩放无关，缩放/平移时层级保持稳定。
  const LANE_WINDOW_BARS = 8
  const assignLanes = (marks: PatternMark[]): void => {
    const sorted = [...marks].sort(
      (a, b) => (idxByTs.get(a.confirmTs) ?? 0) - (idxByTs.get(b.confirmTs) ?? 0),
    )
    const clusters: PatternMark[][] = []
    for (const m of sorted) {
      const idx = idxByTs.get(m.confirmTs) ?? 0
      const last = clusters[clusters.length - 1]
      const lastIdx = last ? (idxByTs.get(last[last.length - 1].confirmTs) ?? 0) : -Infinity
      if (last && idx - lastIdx <= LANE_WINDOW_BARS) last.push(m)
      else clusters.push([m])
    }
    for (const c of clusters) {
      // 簇内按证据强度降序：让最值得看的信号优先拿到贴边标签
      c.sort((a, b) => b.item.score - a.item.score)
      c.forEach((m, i) => {
        m.lane = i < BADGE_LANES ? i : -1
      })
    }
  }

  const build = (marks: PatternMark[], overlayName: string) => {
    assignLanes(marks)
    for (const m of marks) {
      const pts: Array<{ timestamp: number; value: number }> = [
        { timestamp: m.beginTs, value: m.item.ref_line_low },
        { timestamp: m.confirmTs, value: m.item.ref_line_high },
        ...m.keyPts,
      ]
      const meta: ChanPatternMeta & ChanSellPatternMeta = {
        name: m.item.name,
        type: m.item.type,
        startIndex: 0,
        keyCount: m.keyPts.length,
        score: m.item.score,
        qual: m.item.qual,
        invalid: m.item.invalid,
        isNew: m.item.is_new,
        // 弱信号段（45~59 确认分）标签带「弱」后缀：质量洼地与高分信号
        // 视觉区分，不混排（买点验证报告问题 4 的分级处理）
        label: `${m.item.name}${m.weak ? '·弱' : ''} ${m.item.score}`,
        lane: m.lane,
        weak: m.weak,
        direction: m.item.direction,
      }
      chart!.createOverlay({
        name: overlayName,
        lock: true,
        points: pts,
        extendData: meta,
      })
    }
  }
  build(buyMarks, 'chan_pattern')
  build(sellMarks, 'chan_sell_pattern')
  buildPredictOverlay(patterns, tsByIdx, idxByTs)
}

/**
 * 预测三态覆盖层（XXX-预，2026-11-29）。
 *
 * 每个 `predict` 非空的形态信号在**预测 K 线**上打一个标识，文字带三态后缀：
 *   待定   「W底（双重底）-预 62」
 *   确认   「W底（双重底）-预✓ 62」
 *   失败   「W底（双重底）-预✕ 62」（灰色弱化）
 * 三态与确认标签分开成独立的 overlay，避免与确认标签抢同一行安全带；
 * 预测标签固定压在内侧一层（lane + 1），确认标签优先占外层。
 *
 * 分档形态（圆弧底，2026-11-29 用户方案）：`predict.tiers` 的每一档各画一个
 * 标识，标签带角度后缀（「圆弧底-预30° 62」），让两个档位在图上可区分。
 */
function buildPredictOverlay(
  patterns: KlinePatternItem[],
  tsByIdx: number[],
  idxByTs: Map<number, number>,
): void {
  if (!chart) return
  const marks: Array<{
    preTs: number
    refTs: number
    item: KlinePatternItem
    preIdx: number
    preTime: string
    score: number
    qual: string
    outcome: PredictOutcome
    tier: number | null
  }> = []
  for (const p of patterns) {
    const pr = p.predict
    if (!pr) continue
    const refTs = tsByIdx[p.confirm_idx]
    if (refTs === undefined) continue
    // 按三态过滤（买点验证报告问题 4 结论，2026-12-01）：
    //   failed 的预测点不画——引擎 failed 判定的外部胜率仅 2%（45 个样本
    //   0 个大涨），画出来是负信息；且被否证的预点在确认标签上已有
    //   invalid 灰化兜底。confirmed / pending 照常展示（**不按分数过滤**：
    //   预分 45-59 段胜率反而最高 66%，低分预点是左侧低位介入的红利）。
    if (pr.outcome === 'failed') continue
    // 分档预测（圆弧底 30°/60°）：每档各一个标识；缺省走单预测点。
    const tiers = pr.tiers && pr.tiers.length ? pr.tiers : []
    if (tiers.length) {
      for (const t of tiers) {
        if (t.outcome === 'failed') continue   // 同上：失败档不画
        const preTs = tsByIdx[t.pre_idx]
        if (preTs === undefined) continue
        marks.push({
          preTs, refTs, item: p, preIdx: t.pre_idx, preTime: t.pre_time,
          score: t.pre_score, qual: t.pre_qual, outcome: t.outcome, tier: t.tier,
        })
      }
      continue
    }
    const preTs = tsByIdx[pr.pre_idx]
    if (preTs === undefined) continue
    marks.push({
      preTs, refTs, item: p, preIdx: pr.pre_idx, preTime: pr.pre_time,
      score: pr.pre_score, qual: pr.pre_qual, outcome: pr.outcome, tier: null,
    })
  }
  if (!marks.length) return

  // 同屏过密时同样退化为小方块：按预测 bar 相距 ≤ LANE_WINDOW_BARS 聚簇，
  // 每簇按预测可信度降序分配层级（与确认标签同一套规则）
  const LANE_WINDOW_BARS = 8
  const sorted = [...marks].sort(
    (a, b) => (idxByTs.get(a.preTs) ?? 0) - (idxByTs.get(b.preTs) ?? 0),
  )
  const clusters: typeof sorted[] = []
  for (const m of sorted) {
    const idx = idxByTs.get(m.preTs) ?? 0
    const last = clusters[clusters.length - 1]
    const lastIdx = last ? (idxByTs.get(last[last.length - 1].preTs) ?? 0) : -Infinity
    if (last && idx - lastIdx <= LANE_WINDOW_BARS) last.push(m)
    else clusters.push([m])
  }
  for (const c of clusters) {
    c.sort((a, b) => b.score - a.score)
    c.forEach((m, i) => {
      const lane = i < BADGE_LANES ? Math.min(BADGE_LANES - 1, i + 1) : -1
      const pr = m.item.predict!
      // 分档形态（圆弧底）的档位后缀：让同屏两个档位可区分「-预30°」「-预60°」
      const tierSuffix = m.tier != null ? `${Math.round(m.tier)}°` : ''
      const meta: ChanPredictMeta = {
        name: m.item.name,
        type: m.item.type,
        direction: m.item.direction,
        score: m.score,
        qual: m.qual,
        outcome: m.outcome,
        // 回查唯一键：同屏同形态同分数的多个预测点靠 (preIdx, preTime, tier)
        // 区分，避免 hover 卡取错证据数据
        preIdx: m.preIdx,
        preTime: m.preTime,
        tier: m.tier,
        label: `${m.item.name}${OUTCOME_SUFFIX[m.outcome]}${tierSuffix} ${m.score}`,
        lane,
      }
      chart!.createOverlay({
        name: 'chan_predict',
        lock: true,
        // [0]=预测 K 线（影线端点），[1]=参考线价位（竖向目标 + 向右延伸的水平段）
        // 目标位取后端算预测时实际用的参考价（structure=颈线下沿 /
        // 蜡烛类=形态日最低价）。不能用 ref_line 反推：蜡烛类的 ref_line
        // 是前阳实体上下沿，与真实跌破位差一整段实体。
        // 水平段终点取确认 K 线：pending 行的 confirm_idx 锚在预测 K 线本身
        // （兼容旧数据），confirmed 行则从预点一直画到确认点，表达「目标位到达」。
        // 分档预测点用该档自己的预测价（不是主预测点），否则两个档位会画在同一高度。
        points: [
          {
            timestamp: m.preTs,
            value: m.tier != null
              ? (pr.tiers?.find((t) => t.pre_idx === m.preIdx)?.pre_price ?? pr.pre_price)
              : pr.pre_price,
          },
          {
            timestamp: m.refTs,
            value: pr.pre_ref_price
              ?? (m.item.direction === 'sell' ? m.item.ref_line_low : m.item.ref_line_high),
          },
        ],
        extendData: meta,
      })
    })
  }
}

/**
 * 形态标签点击（chan_pattern onClick 钩子）。
 *
 * 三态语义（联动效果）：单击钉住浮窗（离开标签也展示），不再走父组件的
 * 注意事项弹窗 —— 弹窗会盖住图表且需要手动关，与「钉住浮窗」重复。
 * 说明卡内容已包含注意事项与形态逻辑，信息量覆盖原弹窗。
 */
function onPatternFigureClick(meta: ChanPatternMeta, x: number, y: number): void {
  pinPatternTip(meta, meta.direction ?? 'buy', x, y)
}

/** 卖点形态标签点击（chan_sell_pattern onClick 钩子）→ 同样钉住浮窗 */
function onSellPatternFigureClick(meta: ChanSellPatternMeta, x: number, y: number): void {
  pinPatternTip(meta, 'sell', x, y)
}

/** 形态标签双击 → 取消钉住并关闭浮窗 */
function onPatternFigureDoubleClick(_meta: ChanPatternMeta): void {
  hidePatternTip(true)
}

function onSellPatternFigureDoubleClick(_meta: ChanSellPatternMeta): void {
  hidePatternTip(true)
}

/**
 * 同步 BOLL 副图的 sub_candle 蜡烛覆盖层（kline-chart-change D4 / 任务 2.3）。
 * BOLL 副图存在时按当前图表数据重建蜡烛柱，否则移除 —— 与 BOLL pane 生命周期
 * （syncSubIndicators 的增删 / applyResult 重放）保持一致。
 */
function syncSubCandle(): void {
  if (!chart) return
  // 先清旧实例（removeOverlay 按 name 匹配，见 clearChanOverlays 注释）
  chart.removeOverlay({ name: 'sub_candle' })
  const paneId = subPaneMap.get('BOLL')
  if (!paneId) return
  const klines = chart.getDataList()
  if (klines.length === 0) return
  chart.createOverlay(buildSubCandleOverlay(klines), paneId)
}

/**
 * 清除并重建全部覆盖层：笔 / 线段 / 中枢 / 买卖点 + 虚拟买卖点 / BOLL 副图蜡烛。
 * 两条路径共用（任务 6.3）：
 * - applyResult（新数据载入后）；
 * - 主题切换（overlay 绘制色在 createPointFigures 取 palette，重建保证立即重绘）。
 * 数据基线 = lastResult（主题切换不重放 K 线，保留当前视野；无数据则只清不建）。
 */
function rebuildAllOverlays(): void {
  if (!chart) return
  const result = lastResult

  // 先移除旧覆盖层，再重建
  // 注意：klinecharts 的 removeOverlay(string) 按 overlay id 匹配，而 createOverlay
  // 未显式传 id 时 id 为自动生成，字符串传参删不掉旧实例 → 必须按 name 移除
  clearChanOverlays()

  // 技术选项「缠论」关闭 → 笔/段/中枢整体不建（买卖点在 rebuildBspOverlays 内同样门控）
  if (result && chartConfig.showChan) {
    // 笔覆盖层：points 按 [begin, end, begin, end, ...] 顺序；lock=true 禁止拖动
    // kline-unsure-dashed：extendData 挂与 points 顺序对齐的元数据数组（每条笔一项：
    // startIndex 对齐 points 起始索引 + isSure 确认状态），绘制端按 meta 取线型
    //（isSure=false 虚笔 → 同色虚线）。meta 数组下标 = 笔序号，startIndex = 笔序号 * 2。
    if (result.bi.length > 0) {
      const biPoints: Array<{ timestamp: number; value: number }> = []
      const biMeta: ChanBiMeta[] = []
      for (const b of result.bi) {
        biMeta.push({ startIndex: biPoints.length, isSure: b.is_sure, isDivergence: b.is_divergence })
        biPoints.push({ timestamp: b.begin.t, value: b.begin.v })
        biPoints.push({ timestamp: b.end.t, value: b.end.v })
      }
      chart.createOverlay({
        name: 'chan_bi',
        lock: true,
        points: biPoints,
        extendData: biMeta,
      })
    }

    // 线段覆盖层：同笔结构；lock=true 禁止拖动
    // kline-unsure-dashed：extendData 元数据同 chan_bi（每条段一项：startIndex + isSure），
    // isSure=false 虚段 → 同色虚线 + 减细线宽。meta 数组下标 = 段序号，startIndex = 段序号 * 2。
    if (result.seg.length > 0) {
      const segPoints: Array<{ timestamp: number; value: number }> = []
      const segMeta: ChanSegMeta[] = []
      for (const s of result.seg) {
        segMeta.push({ startIndex: segPoints.length, isSure: s.is_sure, isDivergence: s.is_divergence })
        segPoints.push({ timestamp: s.begin.t, value: s.begin.v })
        segPoints.push({ timestamp: s.end.t, value: s.end.v })
      }
      chart.createOverlay({
        name: 'chan_seg',
        lock: true,
        points: segPoints,
        extendData: segMeta,
      })
    }

    // 中枢覆盖层：每个中枢 4 个角点，extendData 存 meta；lock=true 禁止拖动
    const allZs = [
      ...result.zs.map((z) => ({ z, level: 'bi' as const })),
      ...result.seg_zs.map((z) => ({ z, level: 'seg' as const })),
    ]
    if (allZs.length > 0) {
      const zsPoints: Array<{ timestamp: number; value: number }> = []
      const zsMeta: Array<{ level: 'bi' | 'seg'; startIndex: number }> = []
      allZs.forEach(({ z, level }) => {
        const startIndex = zsPoints.length
        // 4 角：左上(begin,high) 右上(end,high) 右下(end,low) 左下(begin,low)
        zsPoints.push({ timestamp: z.begin_t, value: z.high })
        zsPoints.push({ timestamp: z.end_t, value: z.high })
        zsPoints.push({ timestamp: z.end_t, value: z.low })
        zsPoints.push({ timestamp: z.begin_t, value: z.low })
        zsMeta.push({ level, startIndex })
      })
      chart.createOverlay({
        name: 'chan_zs',
        lock: true,
        points: zsPoints,
        extendData: zsMeta,
      })
    }
  }

  // 买卖点 + 虚拟买卖点覆盖层（kline-chart-change D5/D6）：同批重建
  //（共存左右排布需要同时拿到双方标记），meta 携带所在 K 线 key_points/确认时间戳
  rebuildBspOverlays()

  // 形态信号覆盖层（chan-pattern-buy-signal 任务 5.2）：参考线/关键点/标签/新信号徽标
  rebuildPatternOverlay()

  // BOLL 副图蜡烛柱（sub_candle）同步重建（syncSubCandle 内部先清后建）
  syncSubCandle()
}

/**
 * 主题切换应用（任务 6.3）：全局样式 + 全部覆盖层重建 + 副图指标样式重放。
 * - setStyles：网格/轴/十字光标/蜡烛语义色（涨跌不变，主题色随换）；
 * - rebuildAllOverlays：笔/段/中枢/买卖点/sub_candle 按新 palette 重绘；
 * - applySubIndicatorStyles：MACD 平盘中性灰等随主题色重新 override
 *   （MA 线色是用户配置，刻意不在此重放，主题不得覆盖用户色）。
 */
function applyThemeToChart(): void {
  if (!chart) return
  chart.setStyles(getChartStyles(themeStore.theme))
  rebuildAllOverlays()
  applySubIndicatorStyles()
}

/** 重放副图指标样式（仅主题相关色，如 MACD noChangeColor 中性灰） */
function applySubIndicatorStyles(): void {
  if (!chart) return
  for (const [name, paneId] of subPaneMap) {
    const create = indicatorCreate(name)
    chart.overrideIndicator(typeof create === 'string' ? { name: create } : create, paneId)
  }
}

/** 应用 K 线数据 + 缠论覆盖层 */
function applyResult(result: ChanResult): void {
  if (!chart) return

  // 记录当前数据与 code（虚拟买卖点异步到达后据此重建 bsp overlay，防串号）
  lastResult = result
  appliedCode = props.code ?? ''

  // 标记首屏加载中，阻止 applyNewData 触发的 Backward 增量回调
  initialLoadDone = false

  const klines: KLineData[] = result.klines.map((k) => ({
    timestamp: k.timestamp,
    open: k.open,
    high: k.high,
    low: k.low,
    close: k.close,
    volume: k.volume,
  }))
  chart.applyNewData(klines)

  // 图例数据源：result.klines 全量喂入（prevClose 本地推导基线；kline-chart-change 5.1）
  setLegendSeries(result.klines)

  // applyNewData 后首屏加载完成，后续增量加载可正常触发
  initialLoadDone = true

  // 覆盖层统一重建路径（笔/段/中枢/买卖点/虚拟买卖点/sub_candle，任务 6.3）
  rebuildAllOverlays()

  // 重放均线配置：applyNewData/pane 重建后保持主图 MA 与量均线为当前配置（kline-chart-change 1.2）
  applyMainMa()
  applyVolMa()
  scheduleVolBtnUpdate()
}

/** 初始化 chart 实例 */
function initChart(): void {
  if (!chartRef.value) return
  // 注册覆盖层（须在 init 之前）
  registerAllChanOverlays()
  // 自定义 VOL（同名覆盖内置，量柱红空心绿实心）与 sub_candle（BOLL 副图蜡烛）注册，
  // 须在 init 之前（kline-chart-change D4 / 任务 2.2、2.3）
  registerVolIndicator()
  registerSubCandleOverlay()
  chart = init(chartRef.value, {
    customApi: {
      formatBigNumber: formatHandsAxis,
    },
  })
  if (!chart) return

  // 主题样式工厂（kline-chart-change 6.3）：暗色 = 原硬编码 setStyles 逐字段迁移，
  // 明亮 = 浅底/深轴字/浅网格；涨跌语义色两套不变。主题切换走 theme watch 重设。
  chart.setStyles(getChartStyles(themeStore.theme))

  // 增量加载 data loader（任务5.3：拖到最早端触发 getBars('backward')）
  // design.md D4: 缠论全量返回，增量加载只针对 K 线
  chart.setLoadDataCallback(async ({ type, data, callback }) => {
    // 首屏加载期间不触发增量加载，避免 applyNewData 导致的重复请求
    if (!initialLoadDone) return
    // 只有向前/向后滚动才触发增量加载，初始化时不触发
    if (type === LoadDataType.Init) return
    if (!props.code || !props.period || !chart) return
    try {
      // 使用当前数据中最早的 timestamp 作为分页游标
      const earliest = data?.timestamp ?? 0
      const result = await getKLine(props.code, props.period, earliest)
      if (!result.klines || result.klines.length === 0) {
        callback([])
        return
      }
      // 去除图中已有时间戳（防重复灌入导致 overlay 划线与蜡烛错位）：
      // klinecharts addData 的 Forward/Backward 分支是 concat 不去重，后端
      // end 游标返回「<= end」的区间与图中已有数据重叠；重复时间戳会破坏
      // overlay 端点 binarySearchNearest(timestamp) 定位与蜡烛下标的一致性，
      // 造成缠论划线整体偏移（每触发一次加载偏移累积一次）。Backward 时
      // 后端可能连最新一根都一并返回，同样必须过滤。
      const existing = new Set(chart.getDataList().map((k) => k.timestamp))
      const extra: KLineData[] = result.klines
        .filter((k) => !existing.has(k.timestamp))
        .map((k) => ({
          timestamp: k.timestamp,
          open: k.open,
          high: k.high,
          low: k.low,
          close: k.close,
          volume: k.volume,
        }))
      callback(extra)
      // 增量加载的更早 K 线并入图例序列（悬停读数/前收覆盖扩展后的数据，kline-chart-change 5.1）
      mergeLegendSeries(result.klines.filter((k) => !existing.has(k.timestamp)))
      // 增量加载后重建 BOLL 副图蜡烛柱（BOLL 指标会随数据自动重算，蜡烛需同步）
      syncSubCandle()
    } catch {
      callback([])
    }
  })

  // 主图均线：按 chartConfig 配置挂 candle_pane（默认 5/10/20/60，kline-chart-change 1.2）
  applyMainMa()

  // 买卖点浮窗钩子注入（bsp-ladder-change D5 + 浮窗三态联动）：
  // hover → 临时展示；离开 → 未钉住才关；单击 → 钉住；双击 → 取消钉住并关闭
  setChanBspHoverHooks({
    onEnter: (meta, pos) => showBspLadderTip(meta, pos.x, pos.y),
    onLeave: () => hideBspLadderTip(),
    onClick: (meta, pos) => pinBspLadderTip(meta, pos.x, pos.y),
    onDoubleClick: () => hideBspLadderTip(true),
  })

  // 形态标签钩子注入（chan-pattern-buy-signal 任务 5.3）：
  // hover → 说明卡；单击 → 钉住；双击 → 取消钉住并关闭
  setChanPatternClickHooks({
    onPatternClick: onPatternFigureClick,
    onPatternHover: (meta: ChanPatternMeta, x: number, y: number) => showPatternTip(meta, 'buy', x, y),
    onPatternLeave: () => hidePatternTip(),
    onPatternDoubleClick: onPatternFigureDoubleClick,
  })
  // 卖点形态钩子注入（chan-pattern-sell-signal 任务 3.2）：独立 hooks
  setChanSellPatternClickHooks({
    onSellPatternClick: onSellPatternFigureClick,
    onSellPatternHover: (meta: ChanSellPatternMeta, x: number, y: number) =>
      showPatternTip(meta, 'sell', x, y),
    onSellPatternLeave: () => hidePatternTip(),
    onSellPatternDoubleClick: onSellPatternFigureDoubleClick,
  })
  // 预测三态钩子注入（2026-11-29）：hover/单击弹出含预测证据的说明卡
  setChanPredictClickHooks({
    onPredictClick: onPredictFigureClick,
    onPredictHover: (meta: ChanPredictMeta, x: number, y: number) =>
      showPredictTip(meta, x, y),
    onPredictLeave: () => hidePatternTip(),
    onPredictDoubleClick: onPredictFigureClick,
  })
  // 形态说明文案（market_logic / confirm_desc / cautions）一次性拉取后缓存
  void loadPatternMeta()

  // 图例订阅：onCrosshairChange + 容器 mouseleave（悬停/回退最新，kline-chart-change 5.1）
  if (chartRef.value) {
    attachLegend(chart, chartRef.value)
  }
}

/**
 * 副图指标创建参数：MACD 柱体覆盖为「0 轴上红（涨）、0 轴下绿（跌）」，
 * 与主图红涨绿跌一致——klinecharts 内置 MACD 默认绿涨红跌（0 轴下是红色）。
 * VOL 创建时携带量均线天数配置（kline-chart-change 1.3，避开 create/override 的异步竞态），
 * 柱体样式由自定义 VOL 注册（volIndicator.ts）承担；BOLL 走 create-time 包装。
 * 其余指标（RSI/KDJ 等）直接用注册名，走默认样式。
 */
function indicatorCreate(name: string): string | IndicatorCreate {
  if (name === 'MACD') {
    // 涨跌语义色 + 平盘中性色取 palette（任务 6.3）；主题切换后经
    // applySubIndicatorStyles 重新 override，中性灰随主题更新
    const pal = getChanPalette()
    return {
      name,
      styles: {
        bars: [
          {
            style: PolygonType.Fill,
            borderStyle: LineType.Solid,
            borderSize: 1,
            borderDashedValue: [2, 2],
            upColor: pal.rise,
            downColor: pal.fall,
            noChangeColor: pal.neutral,
          },
        ],
      },
    }
  }
  if (name === 'VOL') {
    return { name, calcParams: chartConfig.volMA.map((v) => v.days) }
  }
  if (name === 'BOLL') {
    // create-time 包装：shouldOhlc=false 关闭库内置 OHLC 标记（避免与 sub_candle
    // 双重蜡烛），并以不可见 hi/lo 极值线撑开量程（kline-chart-change D4 / 任务 2.3）
    return createBollIndicator()
  }
  return name
}

/** 添加副图指标（VOL/MACD/BOLL/RSI/KDJ） */
function addSubIndicator(name: string): void {
  if (!chart) return
  if (subPaneMap.has(name)) return
  const paneId = `${PANE_PREFIX}${name.toLowerCase()}`
  chart.createIndicator(indicatorCreate(name), false, { id: paneId, height: calcSubPaneHeight() })
  subPaneMap.set(name, paneId)
  // BOLL 副图创建后挂 sub_candle 蜡烛柱（kline-chart-change 2.3）
  if (name === 'BOLL') syncSubCandle()
  scheduleVolBtnUpdate()
}

/** 移除副图指标 */
function removeSubIndicator(name: string): void {
  if (!chart) return
  const paneId = subPaneMap.get(name)
  if (!paneId) return
  chart.removeIndicator(paneId)
  subPaneMap.delete(name)
  // BOLL 副图移除后清掉 sub_candle 蜡烛柱（kline-chart-change 2.3）
  if (name === 'BOLL') syncSubCandle()
  scheduleVolBtnUpdate()
}

/** 同步副图指标列表（增删） */
function syncSubIndicators(names: string[]): void {
  // 移除不在新列表中的
  for (const key of Array.from(subPaneMap.keys())) {
    if (!names.includes(key)) removeSubIndicator(key)
  }
  // 添加新出现的
  for (const name of names) {
    if (!subPaneMap.has(name)) addSubIndicator(name)
  }
  scheduleVolBtnUpdate()
}

onMounted(() => {
  initChart()
  if (props.result) {
    applyResult(props.result)
  }
  // 容器尺寸变化时自动重绘（折叠左侧面板 / 窗口缩放）
  // 页面缓存（design.md D10）：KeepAlive 失活时容器被移入 display:none 区域，
  // 观察到 0×0——此时 resize() 会经 _measurePaneHeight 把副图 pane 的固定高度
  // 永久改写为 0，复活后只能钳回 minHeight(30px)、主图吞掉差值 → 排版错乱。
  // 故 0 尺寸事件一律忽略；隐藏期间图表保持失活前的尺寸与布局。
  if (chartRef.value && typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect
      if (!rect || rect.width === 0 || rect.height === 0) return
      chart?.resize()
      applySubPaneHeights()
      scheduleVolBtnUpdate()
      // canvas 物理尺寸守护（见 fixCanvasBackingStore）：RO 回调时序竞争下
      // overlay canvas 的 backing store 可能停在旧尺寸，需延迟到 RO 交付后再校验
      scheduleCanvasGuard()
    })
    resizeObserver.observe(chartRef.value)
  }
})

/**
 * klinecharts 9.8.12 canvas backing store 竞争兜底（dpr≠1 环境必现）。
 *
 * klinecharts 的 Canvas 类在支持 device-pixel-content-box 的浏览器上把物理
 * 尺寸交给内部 ResizeObserver 维护：RO 回调把新尺寸写入 _nextPixelWidth/Height
 * 后经 _executeListener 的 requestAnimationFrame 去重执行 _resetPixelRatio。
 * 容器缩放时两次 RO 回调相邻到达，第二次的修正会被 pending 的 RAF 吞掉，且
 * 事后不再有 resize 事件补救 → overlay canvas 的 element.height 锁死在旧值，
 * 内容被垂直压扁/拉伸 → 缠论划线与 K 线柱错位、悬浮命中区失效。
 * （实测仅 overlay 高频重建的 candle pane 中招，vol/macd pane 正常。）
 *
 * 这里在容器 resize / 页面复活后延迟校验每个 pane canvas 的物理尺寸与
 * CSS×dpr 是否一致，不一致强制写入正确尺寸并触发重绘。
 */
function scheduleCanvasGuard(): void {
  // 双 rAF 覆盖 RO 交付时机 + 60ms 兜底（部分浏览器 RO 交付晚于两帧）
  requestAnimationFrame(() => requestAnimationFrame(fixCanvasBackingStore))
  window.setTimeout(fixCanvasBackingStore, 60)
}

function fixCanvasBackingStore(): void {
  const c = chart as unknown as {
    _drawPanes?: unknown[]
    _candlePane?: unknown
    _xAxisPane?: unknown
  } | null
  if (!c) return
  const dpr = window.devicePixelRatio || 1
  const panes = [...(c._drawPanes ?? []), c._candlePane, c._xAxisPane]
  for (const pane of panes) {
    const mw = (pane as { _mainWidget?: { _mainCanvas?: any; _overlayCanvas?: any } | null })?._mainWidget
    for (const canvas of [mw?._mainCanvas, mw?._overlayCanvas]) {
      const el = canvas?._element as HTMLCanvasElement | undefined
      if (!el) continue
      const rect = el.getBoundingClientRect()
      if (rect.width === 0 || rect.height === 0) continue // display:none（KeepAlive 隐藏）跳过
      const expW = Math.round(rect.width * dpr)
      const expH = Math.round(rect.height * dpr)
      if (el.width !== expW || el.height !== expH) {
        canvas._nextPixelWidth = expW
        canvas._nextPixelHeight = expH
        canvas._resetPixelRatio()
      }
    }
  }
}

// 页面缓存复活（design.md D10）：按当前可见尺寸重排，并重设副图 pane 高度
// （隐藏期测量路径可能把高度压扁，这里一并恢复 80/20 主副比例）
onActivated(() => {
  if (!chart) return
  chart.resize()
  applySubPaneHeights()
  scheduleVolBtnUpdate()
  scheduleCanvasGuard()
})

watch(
  () => props.result,
  (result) => {
    if (!chart) return
    if (!result) {
      empty.value = true
      loading.value = false
      initialLoadDone = false // 切换股票期间禁止增量加载
      lastResult = null // 虚拟买卖点重建的数据基线一并清空
      appliedCode = ''
      setLegendSeries([]) // 图例数据源清空（字段行隐藏、现价行回退报价，kline-chart-change 5.4）
      clearChanOverlays() // 加载失败/无数据时清掉上一周期的缠论标注（含 chan_vbsp）
      clearSubCandle() // 同步清掉 BOLL 副图蜡烛柱（任务 2.3）
      return
    }
    loading.value = false
    empty.value = result.klines.length === 0
    applyResult(result)
  },
)

// 均线配置变更 → 即时应用到图表（弹窗确认写 store 后触发；kline-chart-change 1.2/1.3）
watch(
  () => chartConfig.mainMA,
  () => applyMainMa(),
  { deep: true },
)
watch(
  () => chartConfig.volMA,
  () => applyVolMa(),
  { deep: true },
)

// 主题切换 → 全局样式 + 覆盖层重建 + 副图指标样式重放（kline-chart-change 6.3）。
// Topnav toggle() 写 store 后同步 <html data-theme>，overlay palette 绘制时读同一属性。
watch(
  () => themeStore.theme,
  () => applyThemeToChart(),
)

// 技术选项（缠论 / 买卖形态 / 弱信号）变更 → 全量重建 overlay（清除 + 按开关重建）
// 弱信号开关只影响形态标签层（rebuildPatternOverlay 的 <45 过滤），但走同一
// 重建入口保持行为简单一致
watch(
  () => [chartConfig.showChan, chartConfig.showPattern, chartConfig.showWeakSignal],
  () => rebuildAllOverlays(),
)

// 监控数据接入（kline-chart-change D6 / 任务 4.1）：code 变化时异步拉取虚拟买卖点，
// 不阻塞图表渲染；数据到达后仅重建买卖点 overlay（不重放整图）
watch(
  () => props.code,
  (code) => {
    // fire-and-forget：load() 内部消化异常并做竞态防护（快速切 code 丢弃过期响应）
    void loadVirtualBsp(code ?? '')
  },
  { immediate: true },
)
watch(virtualBsp, () => {
  rebuildBspOverlays()
})

onBeforeUnmount(() => {
  // 阶梯 hover 钩子移除（bsp-ladder-change D5）
  setChanBspHoverHooks(null)
  // 形态点击钩子移除（chan-pattern-buy-signal 任务 5.3）
  setChanPatternClickHooks(null)
  setChanSellPatternClickHooks(null)
  setChanPredictClickHooks(null)
  // 卸载时强制清屏（含钉住态），并收起二级说明
  hideBspLadderTip(true)
  hidePatternTip(true)
  hideAxisDetail()
  // 图例订阅清理（subscribeAction / mouseleave；kline-chart-change 5.1）
  detachLegend()
  resizeObserver?.disconnect()
  resizeObserver = null
  if (chart) {
    dispose(chart)
    chart = null
  }
})

/**
 * 日期定位（不改数据，只滚视口）：K 线始终加载至最新，选完日期后把
 * 该日期对应的 K 线滚到视口**中央**，前后各展开约半屏，便于查看该日
 * 前后走势。
 *
 * klinecharts 的 scrollToDataIndex(i) 语义是把第 i 根 bar 放到**右缘**，
 * 故目标索引 = dateIdx + floor(visibleBars / 2)，让 dateIdx 落在视口中心。
 * 日期不在数据范围时由 nearestIndexByTimestamp 吸附最近一根（非交易日
 * 自动吸附到相邻交易日），不报错。日期在最后半屏内无法居中时，滚到最新。
 */
function scrollToDate(ts: number): void {
  if (!chart) return
  const klines = chart.getDataList()
  if (klines.length === 0) return
  if (ts > klines[klines.length - 1].timestamp) {
    chart.scrollToRealTime()
    return
  }
  // 可视 bar 数：Main 区宽 / 单 bar 宽（barSpace 随当前缩放级别变化）
  const size = chart.getSize(undefined, DomPosition.Main)
  const bar = chart.getBarSpace()
  const visibleBars = size && bar > 0 ? Math.floor(size.width / bar) : 80
  const dateIdx = nearestIndexByTimestamp(klines, ts)
  const target = dateIdx + Math.floor(visibleBars / 2) // dateIdx 居中
  if (target >= klines.length - 1) {
    chart.scrollToRealTime()
    return
  }
  chart.scrollToDataIndex(target)
}

/** 按时间戳找最近 K 线下标（手写二分，klinecharts 内部 binarySearchNearest 未导出） */
function nearestIndexByTimestamp(
  klines: Array<{ timestamp: number }>,
  ts: number,
): number {
  let lo = 0
  let hi = klines.length - 1
  if (ts <= klines[0].timestamp) return 0
  if (ts >= klines[hi].timestamp) return hi
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1
    if (klines[mid].timestamp < ts) lo = mid
    else hi = mid
  }
  // 取与 ts 更近的一侧
  return Math.abs(klines[hi].timestamp - ts) < Math.abs(ts - klines[lo].timestamp)
    ? hi
    : lo
}

defineExpose({
  resize: () => chart?.resize(),
  addSubIndicator,
  removeSubIndicator,
  syncSubIndicators,
  scrollToDate,
})
</script>

<style scoped>
.kline-chart-wrap {
  position: relative;
  width: 100%;
  height: 100%;
  background: var(--bg-chart);
  border-radius: var(--r-md);
  overflow: hidden;
}
.kline-chart-el {
  width: 100%;
  height: 100%;
}
.kline-chart-loading,
.kline-chart-empty {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--text-disabled);
  font-size: 13px;
  background: var(--bg-chart);
  z-index: 2;
}

/* 量均线配置按钮：绝对定位浮层，贴 VOL 副图绘图区右上角（kline-chart-change D2） */
.vol-config-btn {
  position: absolute;
  z-index: 3;
  width: 22px;
  height: 22px;
  display: grid;
  place-items: center;
  border-radius: var(--r-sm);
  border: 1px solid var(--border-base);
  background: color-mix(in srgb, var(--bg-surface) 82%, transparent);
  color: var(--text-secondary);
  cursor: pointer;
  transition: all 0.15s ease;
}
.vol-config-btn:hover {
  color: var(--accent-hover);
  border-color: var(--accent-base);
  background: var(--bg-surface-hover);
}
.vol-config-btn :deep(.el-icon) {
  width: 13px;
  height: 13px;
}

/* 买卖点确认阶梯 hover 说明卡（bsp-ladder-change D5 / 任务 3.4）：
   全部走 design.css 令牌，明暗主题随 <html data-theme> 自动切换。
   pointer-events:
     - 未钉住 → none：浮层跟着鼠标走，若接收事件会在鼠标经过时抖动并
       打断 overlay 的 onMouseLeave 判定；
     - 已钉住 → auto：用户要能点关闭按钮、悬浮小层级看二级说明。 */
.bsp-ladder-tip {
  position: absolute;
  z-index: 4;
  width: 300px;
  padding: 10px 12px;
  border-radius: var(--r-md);
  border: 1px solid var(--border-strong);
  background: color-mix(in srgb, var(--bg-surface) 96%, transparent);
  box-shadow: var(--shadow-popover);
  pointer-events: none;
  font-size: 12px;
  line-height: 1.5;
}
.bsp-ladder-tip.is-pinned {
  pointer-events: auto;
}
.bsp-ladder-tip__head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-bottom: 6px;
  border-bottom: 1px solid var(--border-base);
}
.bsp-ladder-tip__badge {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 8px;
  border-radius: var(--r-full);
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}
.bsp-ladder-tip__badge.badge--rise { background: var(--rise-dim); color: var(--rise); }
.bsp-ladder-tip__badge.badge--warning { background: var(--warning-dim); color: var(--warning); }
.bsp-ladder-tip__badge.badge--info { background: var(--accent-dim); color: var(--accent-hover); }
.bsp-ladder-tip__badge.badge--default { background: var(--bg-surface-hover); color: var(--text-secondary); }
.bsp-ladder-tip__dir {
  font-size: 12px;
  font-weight: 600;
}
.bsp-ladder-tip__types {
  margin-left: auto;
  color: var(--text-secondary);
  font-size: 11px;
}
.bsp-ladder-tip__rows {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 0;
}
.bsp-ladder-tip__row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 2px 6px;
  border-radius: var(--r-sm);
  color: var(--text-secondary);
}
.bsp-ladder-tip__row.is-current {
  background: var(--accent-dim);
  color: var(--text-primary);
  font-weight: 600;
}
.bsp-ladder-tip__lv {
  width: 22px;
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
}
.bsp-ladder-tip__name {
  flex: 1;
}
.bsp-ladder-tip__pos {
  flex-shrink: 0;
  color: var(--text-secondary);
  font-size: 11px;
}
.bsp-ladder-tip__row.is-current .bsp-ladder-tip__pos {
  color: var(--text-primary);
}
/* 介入点候选行（chan-entry-point-candidate 5.4）：警示色区分暂时性标记 */
.bsp-ladder-tip__row.is-entry {
  background: color-mix(in srgb, var(--warning) 14%, transparent);
  color: var(--text-primary);
  font-weight: 600;
}
.bsp-ladder-tip__row.is-entry .bsp-ladder-tip__lv {
  color: var(--warning);
}
.bsp-ladder-tip__row.is-entry .bsp-ladder-tip__pos {
  color: var(--warning);
}
.bsp-ladder-tip__sub {
  padding: 4px 6px;
  color: var(--warning);
  font-size: 11px;
}
.bsp-ladder-tip__note {
  padding-top: 6px;
  border-top: 1px solid var(--border-base);
  color: var(--text-disabled);
  font-size: 11px;
}

/* ---- 主结论区块（chan-bsp-grading）--------------------------------------
   放在编号行与轴明细之间：用户先读「几分 / 能不能买 / 卡在哪」，再往下看
   具体哪些证据成立。左侧色条按强度分档，扫一眼就能分流。 */
.bsp-tip-grade {
  margin: 8px 0 2px;
  padding: 7px 9px 8px;
  border-radius: 6px;
  border-left: 3px solid var(--border-strong);
  background: var(--bg-surface-hover);
}
/* 分档色条：与 gradeTone() 的五档一一对应 */
.bsp-tip-grade.is-strong { border-left-color: var(--rise); }
.bsp-tip-grade.is-good   { border-left-color: color-mix(in srgb, var(--rise) 62%, var(--warning)); }
.bsp-tip-grade.is-mid    { border-left-color: var(--warning); }
.bsp-tip-grade.is-weak   { border-left-color: color-mix(in srgb, var(--warning) 55%, var(--fall)); }
.bsp-tip-grade.is-poor   { border-left-color: var(--fall); }

.bsp-tip-grade__score {
  display: flex;
  align-items: baseline;
  gap: 4px;
  margin-bottom: 3px;
}
.bsp-tip-grade__num {
  font-size: 19px;
  font-weight: 700;
  line-height: 1;
  color: var(--text-primary);
}
.bsp-tip-grade__unit {
  font-size: 10.5px;
  color: var(--text-secondary);
}
.bsp-tip-grade__qual {
  margin-left: auto;
  padding: 1px 6px;
  border-radius: 3px;
  font-size: 11px;
  font-weight: 600;
  color: var(--text-primary);
  background: var(--bg-base);
}

.bsp-tip-grade__advice {
  color: var(--text-primary);
  font-size: 12px;
  line-height: 1.5;
}

/* 未成立时显式警告：用户看到买点标记最容易误以为可以进场 */
.bsp-tip-grade__blocked {
  display: flex;
  gap: 5px;
  margin-top: 5px;
  padding-top: 5px;
  border-top: 1px dashed var(--border-base);
  color: var(--text-secondary);
  font-size: 11px;
  line-height: 1.45;
}
.bsp-tip-grade__warn {
  flex: 0 0 auto;
  color: var(--warning);
  font-weight: 600;
}

.bsp-tip-grade__disc {
  margin-top: 4px;
  color: var(--text-disabled);
  font-size: 10px;
}

/* ---- 浮窗关闭按钮（单击图标钉住后必须能手动关）---------------------------
   未钉住时浮层 pointer-events:none，按钮不可达；钉住后 .is-pinned 打开
   事件接收，按钮才可点。 */
.tip-close {
  position: absolute;
  top: 4px;
  right: 4px;
  z-index: 2;
  width: 18px;
  height: 18px;
  display: grid;
  place-items: center;
  padding: 0;
  border: none;
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--text-secondary);
  font-size: 15px;
  line-height: 1;
  cursor: pointer;
  transition: background 0.12s ease, color 0.12s ease;
}
.tip-close:hover {
  background: var(--bg-surface-hover);
  color: var(--text-primary);
}

/* 钉住态视觉标识：左侧色条加粗 + 顶栏一条细线，让用户知道「这个浮窗不会自己消失」 */
.bsp-ladder-tip.is-pinned {
  border-color: var(--accent-base);
  box-shadow: var(--shadow-popover), 0 0 0 1px var(--accent-base);
}
.pattern-tip.is-pinned {
  border-color: var(--accent-base);
}

/* ---- 二级说明浮窗（悬浮一级浮窗里的小层级）-------------------------------
   贴在该浮窗底部内侧，用虚线分隔，视觉上是「继续展开」而不是另一个卡片。 */
.axis-detail {
  margin-top: 7px;
  padding: 7px 9px;
  border-radius: var(--r-sm);
  border-left: 2px solid var(--accent-base);
  background: var(--bg-surface-hover);
}
.axis-detail__head {
  display: flex;
  align-items: baseline;
  gap: 6px;
  margin-bottom: 3px;
}
.axis-detail__lv {
  flex-shrink: 0;
  padding: 0 5px;
  border-radius: 3px;
  font-size: 10px;
  font-weight: 600;
  color: var(--text-on-accent);
  background: var(--accent-base);
}
.axis-detail__axis {
  flex-shrink: 0;
  color: var(--text-secondary);
  font-size: 11px;
}
.axis-detail__name {
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 600;
}
.axis-detail__desc {
  color: var(--text-secondary);
  font-size: 11px;
  line-height: 1.55;
}

/* ---- 形态信号悬浮说明卡（chan-pattern-signal）----------------------------
   全部走 design.css 令牌，明暗主题随 <html data-theme> 自动切换；
   顶部左侧色条按买/卖区分（买=涨色、卖=跌/警示色）。 */
.pattern-tip {
  position: absolute;
  z-index: 4;
  width: 320px;
  max-height: 70vh;
  overflow-y: auto;
  padding: 10px 12px 9px;
  border-radius: var(--r-md);
  border: 1px solid var(--border-strong);
  border-left: 3px solid var(--border-strong);
  background: color-mix(in srgb, var(--bg-surface) 97%, transparent);
  box-shadow: var(--shadow-popover);
  pointer-events: none;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-primary);
}
/* 钉住后才接收事件（关闭按钮可点）；未钉住时不拦截，避免挡住 overlay hover */
.pattern-tip.is-pinned {
  pointer-events: auto;
}
.pattern-tip.is-buy { border-left-color: var(--rise); }
.pattern-tip.is-sell { border-left-color: var(--fall); }

.pattern-tip__head {
  display: flex;
  align-items: baseline;
  gap: 7px;
  padding-bottom: 6px;
  border-bottom: 1px solid var(--border-base);
}
.pattern-tip__dir {
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: var(--r-sm);
  font-size: 10.5px;
  font-weight: 600;
  line-height: 17px;
  color: var(--text-on-accent);
  background: var(--text-secondary);
}
/* 买/卖方向徽章：用实色底 + 反白字，明暗两主题下对比度都足够 */
.pattern-tip.is-buy .pattern-tip__dir { color: #FFFFFF; background: var(--rise); }
.pattern-tip.is-sell .pattern-tip__dir { color: #FFFFFF; background: var(--fall); }
.pattern-tip__name {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  font-weight: 700;
  color: var(--text-primary);
}
.pattern-tip__score {
  flex-shrink: 0;
  /* 给右上角关闭按钮让位 */
  margin-right: 12px;
  font-size: 16px;
  font-weight: 700;
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}
.pattern-tip__unit {
  margin-left: 1px;
  font-size: 10px;
  font-weight: 400;
  color: var(--text-secondary);
}
/* 预测浮窗的分数语义标注：预测分排序的是证据充分度而非预期收益 */
.pattern-tip__score-note {
  flex-shrink: 0;
  margin-right: 12px;
  font-size: 10px;
  color: var(--text-secondary);
}

.pattern-tip__meta {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 0 0;
  color: var(--text-secondary);
  font-size: 11px;
}
.pattern-tip__qual {
  padding: 0 5px;
  border-radius: 3px;
  font-weight: 600;
  color: var(--text-primary);
  background: var(--bg-base);
}
.pattern-tip__invalid {
  margin-left: auto;
  color: var(--text-disabled);
  text-decoration: line-through;
}

/* 弱信号段（45~59 确认分）标记：弱黄警示，与「已失效」灰化区分 */
.pattern-tip__weak {
  margin-left: auto;
  color: var(--warning, #F0B90B);
  font-size: 10px;
  border: 1px solid currentColor;
  border-radius: 3px;
  padding: 0 4px;
}

.pattern-tip__brief {
  margin-top: 6px;
  color: var(--text-secondary);
}

.pattern-tip__section {
  margin-top: 7px;
  padding-top: 6px;
  border-top: 1px dashed var(--border-base);
}
.pattern-tip__label {
  margin-bottom: 3px;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--text-secondary);
}
.pattern-tip__text {
  color: var(--text-primary);
}
.pattern-tip__list {
  margin: 0;
  padding-left: 15px;
  color: var(--text-primary);
}
.pattern-tip__list li { margin: 1px 0; }
.pattern-tip__list li::marker { color: var(--text-disabled); }
.pattern-tip__section.is-caution .pattern-tip__label { color: var(--warning); }
.pattern-tip__section.is-caution .pattern-tip__list { color: var(--text-secondary); }

.pattern-tip__veto {
  margin-top: 7px;
  padding: 4px 7px;
  border-radius: var(--r-sm);
  color: var(--warning);
  background: var(--warning-dim);
  font-size: 11px;
}

/* MACD 背离共振：正向证据（区别于 veto 的警示色调） */
.pattern-tip__divergence {
  margin-top: 7px;
  padding: 4px 7px;
  border-radius: var(--r-sm);
  color: var(--rise);
  background: color-mix(in srgb, var(--rise) 12%, transparent);
  font-size: 11px;
  font-weight: 600;
}
.pattern-tip__disc {
  margin-top: 6px;
  color: var(--text-disabled);
  font-size: 10px;
}
</style>
