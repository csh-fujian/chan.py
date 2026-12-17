// chan_bsp.ts — 买卖点覆盖层（圆角矩形框标签 + K 线外间隙 + 虚线连接）
// kline-chart-change D5 / 任务 3.1、3.2：
// - 标签画法（需求「矩形框」）：rect（圆角 + stroke_fill 半透明底）包裹 text，
//   买红系 / 卖绿系；替代旧圆点 + 裸文字。同点多类型仍合并为一个标签。
// - 间隙（需求「标记与 K 线的间隙」）：卖点标记锚定所在 K 线 high 上方、买点锚定
//   low 下方，留 BSP_MARKER_GAP（10px，spec 8~12px）可见间隙，不与实体/影线重叠。
// - 连接（需求「虚线连接」）：标记近侧边中点 → K 线 high/low 端点画 Dashed 虚线，
//   买红 / 卖绿。
// - 同 bar 同向多标记（任务 3.2）：stackIndex 沿远离 K 线方向垂直错位
//   （标记高 + STACK_GAP），全部可见且互不遮挡；多类型合并标签仍只算一个标记。
// - 共存左右排布（任务 4.3）：extendData.xOffset 按像素平移标记中心
//   （虚拟标记左移 / 缠论标记右移，由 KLineChart.rebuildBspOverlays 统一计算）。
//
// 坐标换算（沿用 chan_*.ts 模式）：overlay.points 每点 {value, timestamp} 由
// klinecharts 换算成 coordinates（timestamp→x、value→y）；所在 K 线 high/low 随
// extendData 携带，经 createPointFigures 参数的 yAxis.convertToPixel（value→y）
// 得到影线端点像素，间隙与虚线均以该端点为基准。
import { registerOverlay, utils, type OverlayFigure } from 'klinecharts'
import { bspLabels } from '@/utils/bsp'
import { getChanPalette } from './palette'

/** 买卖点 overlay 元数据（存于 extendData） */
export interface ChanBspMeta {
  isBuy: boolean
  types: string[]
  /** 在 overlay.points / coordinates 中的索引 */
  pointIndex: number
  /** 所在 K 线 high（价位，配合 yAxis.convertToPixel 换算卖点锚点） */
  high: number
  /** 所在 K 线 low（价位，配合 yAxis.convertToPixel 换算买点锚点） */
  low: number
  /** 同 bar 同向多标记的垂直堆叠序号（0 = 基准，任务 3.2） */
  stackIndex: number
  /** 共存左右排布的 x 偏移（px；0 = 居中，任务 4.3） */
  xOffset: number
  /** 确认阶梯级别（bsp-ladder-change D5）：'L1'/'L2'/'L3'/'L4'；缺省 = 未定级（tooltip 兜底） */
  ladder?: string
  /** 是否已确认（bsp-sure-annotation）：true = 已确认定型点，标签展示「定」 */
  isSure?: boolean
  /** 用户可读分级（chan-bsp-grading）：强度分 / 强弱 / 操作建议 / 卡在哪一步 */
  grade?: import('@/utils/bspLadder').BspGrade
  /** 介入点候选（chan-entry-point-candidate 5.2）：true = 命中介入（标签追加·介） */
  entry?: boolean
  /** 介入认定方法（tooltip）：'qjt' 区间套递归 / 'aux' 辅助确认 */
  entryMethod?: string | null
  /** 方法1 实际递归层数（tooltip 诊断） */
  entryLevel?: number | null
}

/** 买点颜色 — design.css --rise；卖点 — --fall；框底半透明 — 均取 palette（任务 6.3，语义色主题不变） */

/** 标记边缘与 K 线 high/low 的可见间隙（px，spec 要求 8~12） */
export const BSP_MARKER_GAP = 10
/** 同 bar 同向多标记垂直错位的附加间隙（px） */
const STACK_GAP = 4
const FONT_SIZE = 11
const FONT_WEIGHT = '600'
const FONT_FAMILY = 'JetBrains Mono, monospace'
const PAD_X = 6
const PAD_Y = 3
/** 框高 = 字号 + 上下 padding，与文本量宽无关 */
const BOX_HEIGHT = FONT_SIZE + PAD_Y * 2

/** 买卖点图上标签可选项 */
export interface ChanBspLabelOptions {
  /** 是否命中介入点候选（追加「介」） */
  entry?: boolean
  /** 是否已确认（追加「定」；已确认点不再展示分值，因后端确认分恒为 100） */
  isSure?: boolean
  /** 强度分（0~100；仅未确认点展示，如 67） */
  score?: number | null
}

/** 标签文案（多类型合并为一个标签，绘制端与布局端共用，保证框宽一致）。
 *  规则：
 *  1. 确认点追加「定」（如 `1B 定`）
 *  2. 命中介入点追加「介」
 *  3. 未确认点且存在有效分值时追加分数（如 `1B 介 67` / `1B 67`） */
export function chanBspLabel(
  types: string[],
  isBuy: boolean,
  options?: boolean | ChanBspLabelOptions,
): string {
  const labels = bspLabels(types, isBuy)
  const base = labels.length > 0 ? labels.join('/') : isBuy ? 'B' : 'S'
  const opts: ChanBspLabelOptions =
    typeof options === 'boolean' ? { entry: options } : (options ?? {})
  const parts: string[] = [base]
  if (opts.isSure) {
    parts.push('定')
  }
  if (opts.entry) {
    parts.push('介')
  }
  if (!opts.isSure && typeof opts.score === 'number' && Number.isFinite(opts.score)) {
    parts.push(String(Math.round(opts.score)))
  }
  return parts.join(' ')
}

/** 测量标签矩形框尺寸（构建期算共存 xOffset、绘制期画框共用） */
export function bspBoxSize(label: string): { width: number; height: number } {
  return {
    width: Math.ceil(utils.calcTextWidth(label, FONT_SIZE, FONT_WEIGHT, FONT_FAMILY)) + PAD_X * 2,
    height: BOX_HEIGHT,
  }
}

let registered = false

/** hover 钩子（bsp-ladder-change D5）：figure 命中 → KLineChart 注入的 tooltip 控制回调。
 *  模块级单例：chan_bsp overlay 是全图唯一的买卖点层，注册期由 KLineChart 注入
 *  实现后，绘制端 figure 的 onMouseEnter/onMouseLeave 转发到该钩子（携带 meta 与
 *  鼠标事件坐标）。图卸载/重建时置 null。
 *
 *  onClick / onDoubleClick（浮窗三态）：单击把浮窗「钉住」（离开图标不消失），
 *  双击取消钉住并关闭浮窗。overlay 级回调没有图元命中判别，这里按鼠标坐标
 *  反查最近的买卖点框，避免点空白处也触发。 */
export interface ChanBspHoverHooks {
  onEnter?: (meta: ChanBspMeta, event: { x: number; y: number }) => void
  onLeave?: () => void
  onClick?: (meta: ChanBspMeta, event: { x: number; y: number }) => void
  onDoubleClick?: (meta: ChanBspMeta, event: { x: number; y: number }) => void
}
let hoverHooks: ChanBspHoverHooks | null = null

/** 注入 hover 钩子（幂等；null = 移除） */
export function setChanBspHoverHooks(hooks: ChanBspHoverHooks | null): void {
  hoverHooks = hooks
}

/**
 * 已绘制框体位置登记表（meta 下标 → 屏幕坐标矩形）。
 *
 * overlay 级 onClick/onDoubleClick 只给鼠标坐标，不给 figureKey，无法判断点中的
 * 是哪个框。绘制时顺手把每个框的位置记下来（createPointFigures 与事件同一套
 * 坐标），点击时按矩形命中反查。重建 overlay 时由 KLineChart 清空。
 */
const boxRects = new Map<string, { x0: number; y0: number; x1: number; y1: number }>()

/** 清空框体位置登记（overlay 重建前调用，防止旧坐标残留） */
export function resetChanBspHitRects(): void {
  boxRects.clear()
}

/** 按坐标反查命中的买卖点 meta 下标（容差 4px，便于点中描边） */
function hitBoxAt(overlayId: string, x: number, y: number): number | null {
  const pad = 4
  for (const [key, r] of boxRects) {
    if (!key.startsWith(`${overlayId}:`)) continue
    if (x >= r.x0 - pad && x <= r.x1 + pad && y >= r.y0 - pad && y <= r.y1 + pad) {
      return Number(key.slice(overlayId.length + 1))
    }
  }
  return null
}

/** 框体 figure 稳定 key：`bsp:<meta 下标>`（onMouseEnter 回调的 figureKey 反查 meta） */
function bspBoxKey(metaIndex: number): string {
  return `bsp:${metaIndex}`
}

/** 注册买卖点覆盖层。幂等，重复调用安全。 */
export function registerChanBsp(): void {
  if (registered) return
  registered = true

  registerOverlay({
    name: 'chan_bsp',
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    onMouseEnter: (event) => {
      // figureKey = bspBoxKey(meta 下标)；仅框体/文字命中（虚线不挂 key）
      const key = event.figureKey ?? ''
      const x = typeof event.x === 'number' ? event.x : 0
      const y = typeof event.y === 'number' ? event.y : 0
      if (!key.startsWith('bsp:') || !hoverHooks?.onEnter) return false
      const meta = (event.overlay.extendData as ChanBspMeta[] | undefined) ?? []
      const m = meta[Number(key.slice(4))]
      if (!m) return false
      hoverHooks.onEnter(m, { x, y })
      return true
    },
    onMouseLeave: (_event) => {
      hoverHooks?.onLeave?.()
      return false
    },
    // 单击框体 → 钉住浮窗（离开图标也展示，直到点关闭按钮或双击）
    onClick: (event) => {
      const overlay = event?.overlay
      if (!overlay || !hoverHooks?.onClick) return false
      const x = typeof event.x === 'number' ? event.x : 0
      const y = typeof event.y === 'number' ? event.y : 0
      const idx = hitBoxAt(overlay.id, x, y)
      if (idx === null) return false
      const m = (overlay.extendData as ChanBspMeta[] | undefined)?.[idx]
      if (!m) return false
      hoverHooks.onClick(m, { x, y })
      return true
    },
    // 双击框体 → 取消钉住并关闭浮窗
    onDoubleClick: (event) => {
      const overlay = event?.overlay
      if (!overlay || !hoverHooks?.onDoubleClick) return false
      const x = typeof event.x === 'number' ? event.x : 0
      const y = typeof event.y === 'number' ? event.y : 0
      const idx = hitBoxAt(overlay.id, x, y)
      if (idx === null) return false
      const m = (overlay.extendData as ChanBspMeta[] | undefined)?.[idx]
      if (!m) return false
      hoverHooks.onDoubleClick(m, { x, y })
      return true
    },
    createPointFigures: (params): OverlayFigure[] => {
      const { overlay, coordinates, yAxis } = params
      const meta = overlay.extendData as ChanBspMeta[] | undefined
      if (!meta || meta.length === 0 || !coordinates || coordinates.length === 0) return []
      if (!yAxis) return []

      // 先收集虚线，再收集框体：堆叠标记的连接线从下方框体后穿过，不遮挡标签
      const lineFigures: OverlayFigure[] = []
      const boxFigures: OverlayFigure[] = []
      const pal = getChanPalette()

      meta.forEach((m, metaIndex) => {
        const c = coordinates[m.pointIndex]
        if (!c) return

        const color = m.isBuy ? pal.buy : pal.sell
        const fill = m.isBuy ? pal.buyFill : pal.sellFill
        const isSure = Boolean(m.isSure ?? m.grade?.confirmed)
        const label = chanBspLabel(m.types, m.isBuy, {
          entry: m.entry,
          isSure,
          score: m.grade?.score,
        })
        const { width, height } = bspBoxSize(label)

        // 值→y：所在 K 线 high/low 的像素端点（y 轴向下增长，high 的 y 更小）
        const highY = yAxis.convertToPixel(m.high)
        const lowY = yAxis.convertToPixel(m.low)

        // 同向多标记沿远离 K 线方向错位（任务 3.2）
        const stackOffset = m.stackIndex * (height + STACK_GAP)
        // 标记中心 x：共存时按 xOffset 平移（任务 4.3）
        const cx = c.x + m.xOffset

        // 卖点锚定 high 上方、买点锚定 low 下方，与影线端点留出 GAP 间隙
        let boxTop: number
        if (m.isBuy) {
          boxTop = lowY + BSP_MARKER_GAP + stackOffset
        } else {
          boxTop = highY - BSP_MARKER_GAP - stackOffset - height
        }
        const boxBottom = boxTop + height

        // 虚线连接：标记近侧边中点 → K 线 high/low 端点（买红卖绿）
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

        // 圆角矩形框：stroke_fill 半透明底 + 同色描边
        // key = 稳定 meta 下标（bsp-ladder-change D5：hover figureKey 反查 meta）
        boxFigures.push({
          type: 'rect',
          key: bspBoxKey(metaIndex),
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
            borderRadius: 3,
          },
        })
        // 登记框体屏幕坐标：overlay 级 onClick/onDoubleClick 只给鼠标位置，
        // 需要按矩形命中反查是哪个买卖点（见 hitBoxAt）
        boxRects.set(`${overlay.id}:${metaIndex}`, {
          x0: cx - width / 2,
          y0: boxTop,
          x1: cx + width / 2,
          y1: boxBottom,
        })

        // 文字标签居中于框内（事件转发给框体 rect：同 key 命中，免逐字命中抖动）
        boxFigures.push({
          type: 'text',
          key: bspBoxKey(metaIndex),
          attrs: {
            x: cx,
            y: boxTop + height / 2,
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
