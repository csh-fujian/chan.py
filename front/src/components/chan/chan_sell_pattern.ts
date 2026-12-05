// chan_sell_pattern.ts — 顶部看跌形态信号覆盖层（chan-pattern-sell-signal 任务 3.1）
//
// 与买点形态 chan_pattern 完全独立的覆盖层（design D2）：独立注册、独立开关、
// 独立点击/hover 钩子、独立色系（橙红警示色）。
//
// 绘制内容（每个信号一个 overlay 实例）：
//  1. 参考线：结构起点 → 确认 K 线的低调虚线
//  2. 关键点标记：小圆圈
//  3. K 线影线端点 → 标签的虚线引出段
//  4. 标签：贴绘图区**顶部安全带**（卖向），高对比胶囊（暗亮两套主题都可读）
//  5. 新卖点圆点：is_new 时标签角上的醒目圆点
//
// 标签贴顶 + 引出线的原因同 chan_pattern：避免压低 alpha 标签遮挡 K 线柱与缠论划线。
import { registerOverlay, type OverlayFigure } from 'klinecharts'
import {
  buildBadge,
  buildCollapsedMark,
  buildKeyDots,
  buildLeader,
  layoutBadge,
  patternColor,
  badgeTheme,
} from './patternBadge'

/** 卖点形态 overlay 元数据（存于 extendData，单信号） */
export interface ChanSellPatternMeta {
  name: string
  type: string
  startIndex: number
  keyCount: number
  score: number
  qual: string
  invalid: boolean
  isNew: boolean
  label: string
  /** 安全带层级（KLineChart 创建期分配；-1/缺省 = 同屏过密，退化为小方块） */
  lane?: number
  direction?: 'buy' | 'sell'
  /** 弱信号标识（同 ChanPatternMeta.weak）：确认分 45~59 段的区分标记 */
  weak?: boolean
}

/** 标签 hover / click 的钩子（KLineChart 注入）。
 *
 *  浮窗三态（联动效果）：hover → 临时展示；单击 → 钉住（离开图标仍展示，
 *  浮窗右上角给关闭按钮）；双击 → 取消钉住并关闭。 */
export interface ChanSellPatternClickHooks {
  onSellPatternClick: (meta: ChanSellPatternMeta, x: number, y: number) => void
  onSellPatternHover?: (meta: ChanSellPatternMeta, x: number, y: number) => void
  onSellPatternLeave?: () => void
  onSellPatternDoubleClick?: (meta: ChanSellPatternMeta, x: number, y: number) => void
}

let hooks: ChanSellPatternClickHooks | null = null

/** 注入钩子（KLineChart 挂载时设置，卸载时置 null） */
export function setChanSellPatternClickHooks(h: ChanSellPatternClickHooks | null): void {
  hooks = h
}

let registered = false

function metaOf(overlay: unknown): ChanSellPatternMeta | undefined {
  return (overlay as { extendData?: ChanSellPatternMeta } | undefined)?.extendData
}

/** 注册卖点形态覆盖层（chan_sell_pattern）。幂等，重复调用安全。 */
export function registerChanSellPattern(): void {
  if (registered) return
  registered = true

  registerOverlay({
    name: 'chan_sell_pattern',
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    onMouseEnter: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks?.onSellPatternHover) {
        hooks.onSellPatternHover(meta, params?.x ?? 0, params?.y ?? 0)
        return true
      }
      return false
    },
    onMouseLeave: () => {
      hooks?.onSellPatternLeave?.()
      return false
    },
    onClick: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks) {
        hooks.onSellPatternClick(meta, params?.x ?? 0, params?.y ?? 0)
        return true
      }
      return false
    },
    // 双击标签 → 取消钉住并关闭浮窗（overlay 级回调，自带 overlay 引用）
    onDoubleClick: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks?.onSellPatternDoubleClick) {
        hooks.onSellPatternDoubleClick(meta, params?.x ?? 0, params?.y ?? 0)
        return true
      }
      return false
    },
    createPointFigures: (params): OverlayFigure[] => {
      const { overlay, coordinates, bounding } = params
      const meta = metaOf(overlay)
      if (!meta || !coordinates || coordinates.length < 2) return []

      const direction = meta.direction ?? 'sell'
      const color = patternColor(meta.type, direction)
      const figures: OverlayFigure[] = []

      const p0 = coordinates[0]
      const p1 = coordinates[1]
      if (!p0 || !p1) return []

      const bw = (bounding?.width as number | undefined) ?? 0
      const bh = (bounding?.height as number | undefined) ?? 200
      const inView = (x: number): boolean => bw <= 0 || (x >= 0 && x <= bw)
      /** 线段裁剪到可视区：结构起点常在十几年前（x 为 -60000 量级），
       *  原样连线会在图上拖出一条横穿全屏的斜线，看起来像画错了。 */
      const clipToView = (
        a: { x: number; y: number },
        b: { x: number; y: number },
      ): Array<{ x: number; y: number }> | null => {
        if (bw <= 0) return [a, b]
        const x0 = Math.min(a.x, b.x)
        const x1 = Math.max(a.x, b.x)
        if (x1 < 0 || x0 > bw) return null
        if (x0 >= 0 && x1 <= bw) return [a, b]
        const t0 = Math.max(0, (0 - a.x) / (b.x - a.x))
        const t1 = Math.min(1, (bw - a.x) / (b.x - a.x))
        const at = (t: number) => ({ x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t })
        return [at(t0), at(t1)]
      }

      // 1) 参考线（line figure 必须用 coordinates 字段，否则会打断 hover 分发）
      //    线型必须 style: 'dashed'——klinecharts 仅在 style===Dashed 时消费
      //    dashedValue，写 'stroke' 会退化为实线（dashedValue 变死配置）。
      const refSeg = clipToView(p0, p1)
      if (refSeg) {
        figures.push({
          type: 'line',
          attrs: { coordinates: refSeg },
          styles: {
            style: 'dashed',
            color,
            size: 1,
            dashedValue: [5, 4],
            smooth: false,
          },
        })
      }

      // 2) 关键点小圆圈（只画落在可视区内的）
      const keyCoords: Array<{ x: number; y: number }> = []
      for (let i = 2; i < 2 + meta.keyCount && i < coordinates.length; i++) {
        const p = coordinates[i]
        if (p && inView(p.x)) keyCoords.push({ x: p.x, y: p.y })
      }
      figures.push(...buildKeyDots(keyCoords, color))

      // 3+4) 贴顶安全带标签 + 引出虚线（卖向贴顶，与买向贴底区分）
      const badge = inView(p1.x)
        ? layoutBadge(p1.x, meta.label, 'top', bw, bh, meta.lane ?? -1)
        : null
      if (!badge) {
        if (inView(p1.x)) figures.push(...buildCollapsedMark(p1.x, p1.y, 'top', color, bh))
        return figures
      }
      const t = badgeTheme(color, meta.invalid)
      figures.push(buildLeader(p1.x, p1.y, badge, 'top', t.leader))
      figures.push(...buildBadge(badge, meta.label, color, meta.invalid, meta.isNew, `spat:${meta.type}`))

      return figures
    },
  })
}
