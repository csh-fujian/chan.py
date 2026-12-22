// chan_vbsp.ts — 虚拟（模拟交易）买卖点覆盖层（全圆角胶囊/圆形框标签 + K 线外间隙 + 虚线连接）
// kline-chart-change D6 / 任务 4.2：
// - 全圆角胶囊框（单字时呈圆形框，带周期简称时横向延展为胶囊）：区分缠论
//   chan_bsp 的小圆角矩形框。标签文案「买(日)」/「卖(日)」/「买(30m)」等，
//   无来源周期时退回单字「买」/「卖」。
// - 间隙 / 虚线连接规则与 chan_bsp 一致：卖点锚定所在 K 线 high 上方、买点锚定
//   low 下方（VBSP_MARKER_GAP），红/绿虚线连到 K 线 high/low 端点。
// - 同 bar 同向多点垂直错位、共存左右排布的 xOffset 平移，机制同 chan_bsp
//   （任务 3.2 / 4.3，由 KLineChart.rebuildBspOverlays 统一计算）。
//
// 坐标换算：points {value, timestamp} → coordinates（timestamp→x），
// K 线 high/low 随 extendData 携带，经 yAxis.convertToPixel（value→y）取锚点。
import { registerOverlay, utils, type OverlayFigure } from 'klinecharts'
import { getChanPalette } from './palette'

/** 虚拟买卖点 overlay 元数据（存于 extendData） */
export interface ChanVBspMeta {
  isBuy: boolean
  /** 来源周期（如 'D' / '30m' / 'K_DAY'） */
  klType?: string
  /** 在 overlay.points / coordinates 中的索引 */
  pointIndex: number
  /** 所在 K 线 high（价位，配合 yAxis.convertToPixel 换算卖点锚点） */
  high: number
  /** 所在 K 线 low（价位，配合 yAxis.convertToPixel 换算买点锚点） */
  low: number
  /** 同 bar 同向多标记的垂直堆叠序号（0 = 基准） */
  stackIndex: number
  /** 共存左右排布的 x 偏移（px；0 = 居中，任务 4.3） */
  xOffset: number
}

/** 买/卖标记色与框底 — 取 palette（任务 6.3，语义色主题不变） */

/** 胶囊边缘与 K 线 high/low 的可见间隙（px，与 chan_bsp 同规格） */
const VBSP_MARKER_GAP = 10
/** 同 bar 同向多标记垂直错位的附加间隙（px） */
const STACK_GAP = 4
const FONT_SIZE = 12
const FONT_WEIGHT = '600'
const FONT_FAMILY = 'JetBrains Mono, monospace'
/** 胶囊高度（等于旧圆框直径下限 22px，单字时宽高相等呈标准圆） */
const MIN_RADIUS = 11
const BOX_HEIGHT = MIN_RADIUS * 2
/** 文字到胶囊左右的水平内边距 */
const PAD_X = 7

/** 来源周期 → 简短展示标签（如 'D'/'1d'/'K_DAY' → '日'，'K_30M' → '30m'） */
export function vBspPeriodTag(klType?: string): string {
  const raw = klType?.trim()
  if (!raw) return ''
  switch (raw) {
    case 'D':
    case '1d':
    case 'K_DAY':
      return '日'
    case 'W':
    case '1w':
    case 'K_WEEK':
      return '周'
    case 'M':
    case '1M':
    case 'K_MON':
      return '月'
    case '60m':
    case '1h':
    case 'K_60M':
      return '60m'
    case '30m':
    case 'K_30M':
      return '30m'
    case '15m':
    case 'K_15M':
      return '15m'
    case '5m':
    case 'K_5M':
      return '5m'
    case '1m':
    case 'K_1M':
      return '1m'
    default:
      return raw
  }
}

/** 胶囊内标签文案：有来源周期时为「买(日)」/「卖(30m)」，否则为单字「买」/「卖」 */
export function vBspLabel(isBuy: boolean, klType?: string): string {
  const base = isBuy ? '买' : '卖'
  const tag = vBspPeriodTag(klType)
  return tag ? `${base}(${tag})` : base
}

/** 胶囊尺寸（高度固定紧凑，带周期时仅横向延展，绘制端与布局端共用） */
export function vBspBoxSize(isBuy: boolean, klType?: string): { width: number; height: number } {
  const textWidth = utils.calcTextWidth(
    vBspLabel(isBuy, klType),
    FONT_SIZE,
    FONT_WEIGHT,
    FONT_FAMILY,
  )
  return {
    width: Math.max(BOX_HEIGHT, Math.ceil(textWidth) + PAD_X * 2),
    height: BOX_HEIGHT,
  }
}

/** 兼容旧签名：返回胶囊半宽 */
export function vBspRadius(isBuy: boolean, klType?: string): number {
  return vBspBoxSize(isBuy, klType).width / 2
}

let registered = false

/** 注册虚拟买卖点覆盖层。幂等，重复调用安全。 */
export function registerChanVBsp(): void {
  if (registered) return
  registered = true

  registerOverlay({
    name: 'chan_vbsp',
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: (params): OverlayFigure[] => {
      const { overlay, coordinates, yAxis } = params
      const meta = overlay.extendData as ChanVBspMeta[] | undefined
      if (!meta || meta.length === 0 || !coordinates || coordinates.length === 0) return []
      if (!yAxis) return []

      // 先收集虚线，再收集框体：堆叠标记的连接线从下方框体后穿过，不遮挡标签
      const lineFigures: OverlayFigure[] = []
      const boxFigures: OverlayFigure[] = []
      const pal = getChanPalette()

      meta.forEach((m) => {
        const c = coordinates[m.pointIndex]
        if (!c) return

        const color = m.isBuy ? pal.buy : pal.sell
        const fill = m.isBuy ? pal.buyFill : pal.sellFill
        const label = vBspLabel(m.isBuy, m.klType)
        const { width, height } = vBspBoxSize(m.isBuy, m.klType)

        // 值→y：所在 K 线 high/low 的像素端点
        const highY = yAxis.convertToPixel(m.high)
        const lowY = yAxis.convertToPixel(m.low)

        // 同向多标记沿远离 K 线方向错位
        const stackOffset = m.stackIndex * (height + STACK_GAP)
        // 标记中心 x：共存时按 xOffset 平移（虚拟左移，任务 4.3）
        const cx = c.x + m.xOffset

        // 卖点框底缘贴 high 上方 GAP、买点框顶缘贴 low 下方 GAP
        let boxTop: number
        if (m.isBuy) {
          boxTop = lowY + VBSP_MARKER_GAP + stackOffset
        } else {
          boxTop = highY - VBSP_MARKER_GAP - stackOffset - height
        }
        const boxBottom = boxTop + height
        const cy = boxTop + height / 2

        // 虚线连接：框近侧边缘 → K 线 high/low 端点（买红卖绿）
        const anchorY = m.isBuy ? lowY : highY
        const edgeY = m.isBuy ? boxTop : boxBottom
        lineFigures.push({
          type: 'line',
          attrs: {
            coordinates: [
              { x: cx, y: edgeY },
              { x: c.x, y: anchorY },
            ],
          },
          styles: {
            color,
            size: 1,
            style: 'dashed',
            smooth: false,
            dashedValue: [3, 3],
          },
        })

        // 全圆角胶囊框：单字时宽高相等呈圆，带周期时横向延展；与 chan_bsp 小圆角矩形区分
        boxFigures.push({
          type: 'rect',
          attrs: {
            x: cx - width / 2,
            y: boxTop,
            width,
            height,
          },
          styles: {
            style: 'stroke_fill',
            color: fill,
            borderColor: color,
            borderSize: 1,
            borderStyle: 'solid',
            borderDashedValue: [2, 2],
            borderRadius: height / 2,
          },
        })

        // 文字标签居中于胶囊框内
        boxFigures.push({
          type: 'text',
          attrs: {
            x: cx,
            y: cy,
            text: label,
            align: 'center',
            baseline: 'middle',
          },
          styles: {
            style: 'fill',
            color,
            size: FONT_SIZE,
            weight: FONT_WEIGHT,
            family: FONT_FAMILY,
            backgroundColor: 'transparent',
            borderColor: 'transparent',
            borderSize: 0,
            borderStyle: 'solid',
            borderDashedValue: [2, 2],
            borderRadius: 0,
            paddingLeft: 0,
            paddingRight: 0,
            paddingTop: 0,
            paddingBottom: 0,
          },
        })
      })
      return [...lineFigures, ...boxFigures]
    },
  })
}
