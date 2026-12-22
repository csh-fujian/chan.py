<template>
  <div ref="el" class="profit-chart"></div>
</template>

<script setup lang="ts">
import { ref, watch, onMounted } from 'vue'
import { useEcharts } from '@/composables/useEcharts'
import { getEchartsPalette } from '@/components/charts/echartsPalette'

interface SeriesPoint {
  date: string
  value: number
}

const props = defineProps<{
  series: SeriesPoint[]
  /**
   * 收益曲线分段着色（monitor-page-change D8）：true 时按 y 值分段着色
   * —— 收益率 > 0 红（--rise）、< 0 绿（--fall），配 0 轴参考线；
   * 缺省 false 保持整条红系的既有口径（绩效等其他页面不受影响）。
   */
  splitColor?: boolean
}>()

const el = ref<HTMLElement | null>(null)
// 主题切换收口在 useEcharts：回调 render 以新调色板重建 option（任务 6.4）
const { setOption } = useEcharts(el, render)

function render() {
  if (!props.series || props.series.length === 0) return
  const p = getEchartsPalette()
  const values = props.series.map((pt) => pt.value)
  // 分段着色模式（D8）：>0 红 / <0 绿；缺省整条红系
  const split = props.splitColor === true
  const hasPos = values.some((v) => v > 0)
  const hasNeg = values.some((v) => v < 0)

  let lineStyle: Record<string, unknown> = { color: p.rise, width: 2.2 }
  let itemStyle: Record<string, unknown> = { color: p.rise, borderColor: p.symbolBorder, borderWidth: 2 }
  let areaStyle: Record<string, unknown> = {
    color: {
      type: 'linear',
      x: 0, y: 0, x2: 0, y2: 1,
      colorStops: [
        { offset: 0, color: 'rgba(246,70,93,0.22)' },
        { offset: 1, color: 'rgba(246,70,93,0)' },
      ],
    },
  }
  let visualMap: Record<string, unknown> | undefined

  if (split) {
    if (hasNeg && !hasPos) {
      // 全亏/负值：整条线与阴影统一绿色
      lineStyle = { color: p.fall, width: 2.2 }
      itemStyle = { color: p.fall, borderColor: p.symbolBorder, borderWidth: 2 }
      areaStyle = {
        origin: 'auto',
        color: {
          type: 'linear',
          x: 0, y: 0, x2: 0, y2: 1,
          colorStops: [
            { offset: 0, color: 'rgba(46,189,133,0.04)' },
            { offset: 1, color: 'rgba(46,189,133,0.22)' },
          ],
        },
      }
    } else if (hasPos && !hasNeg) {
      // 全盈/正值：整条线与阴影统一红色
      lineStyle = { color: p.rise, width: 2.2 }
      itemStyle = { color: p.rise, borderColor: p.symbolBorder, borderWidth: 2 }
      areaStyle = {
        origin: 'auto',
        color: {
          type: 'linear',
          x: 0, y: 0, x2: 0, y2: 1,
          colorStops: [
            { offset: 0, color: 'rgba(246,70,93,0.22)' },
            { offset: 1, color: 'rgba(246,70,93,0.02)' },
          ],
        },
      }
    } else if (!hasPos && !hasNeg) {
      // 全零：中性灰
      lineStyle = { color: p.axisLabelDim, width: 2.2 }
      itemStyle = { color: p.axisLabelDim, borderColor: p.symbolBorder, borderWidth: 2 }
      areaStyle = { origin: 'auto', opacity: 0.08, color: p.axisLabelDim }
    } else {
      // 正负混杂：不硬编码 color，交给 visualMap 分段着红/绿
      lineStyle = { width: 2.2 }
      itemStyle = { borderColor: p.symbolBorder, borderWidth: 2 }
      areaStyle = { origin: 'auto', opacity: 0.16 }
      // 注意：必须含一个有限 value 段（value: 0），避免 echarts 5.6 piecewise
      // getVisualGradient colorStopsInRange[0] 越界报错
      visualMap = {
        show: false,
        type: 'piecewise',
        dimension: 1,
        pieces: [
          { lt: 0, color: p.fall },
          { value: 0, color: p.fall },
          { gt: 0, color: p.rise },
        ],
      }
    }
  }

  const seriesOption: Record<string, unknown> = {
    type: 'line',
    smooth: true,
    symbol: 'circle',
    symbolSize: 6,
    showSymbol: props.series.length <= 2,
    data: values,
    lineStyle,
    itemStyle,
    emphasis: { focus: 'series' },
    areaStyle,
    markLine: {
      silent: true,
      symbol: 'none',
      lineStyle: { color: p.markLine, type: 'dashed' },
      data: [{ yAxis: 0 }],
    },
  }
  const option: Record<string, unknown> = {
    backgroundColor: 'transparent',
    grid: { left: 48, right: 20, top: 20, bottom: 32 },
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.tooltipText, fontSize: 12 },
      valueFormatter: (v: number) => `${v > 0 ? '+' : ''}${v.toFixed(2)}%`,
    },
    xAxis: {
      type: 'category',
      data: props.series.map((pt) => pt.date),
      boundaryGap: false,
      axisLine: { lineStyle: { color: p.axisLine } },
      axisLabel: { color: p.axisLabelDim, fontSize: 11, fontFamily: 'JetBrains Mono' },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: p.splitLine, type: 'dashed' } },
      axisLabel: {
        color: p.axisLabelDim,
        fontSize: 11,
        fontFamily: 'JetBrains Mono',
        formatter: '{value}%',
      },
    },
    series: [seriesOption],
  }
  if (visualMap) {
    option.visualMap = visualMap
  }
  setOption(option)
}

onMounted(render)
watch(() => props.series, render, { deep: true })
</script>

<style scoped>
.profit-chart {
  height: 280px;
  width: 100%;
}
</style>
