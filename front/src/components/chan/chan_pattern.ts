// chan_pattern.ts — 底部形态信号覆盖层（chan-pattern-buy-signal 任务 5.2/5.3）
//
// 绘制内容（每个信号一个 overlay 实例）：
//  1. 参考线：结构起点 → 确认 K 线的虚线（形态色的低调辅助线）
//  2. 关键点标记：小圆圈（左底 / 颈线 / 右底等枢轴点）
//  3. K 线影线端点 → 标签的虚线引出段
//  4. 标签：贴绘图区**底部安全带**（买向），高对比胶囊（暗亮两套主题都可读）
//  5. 新信号圆点：is_new 时标签角上的醒目圆点
//
// 为什么标签要贴边 + 引出线：早先版本把标签直接压在确认 K 线上，密集信号区
// 会糊住 K 线柱与笔/段划线，暗色主题下低 alpha 黑底也几乎看不清（用户反馈）。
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

/** 形态 overlay 元数据（存于 extendData，单信号） */
export interface ChanPatternMeta {
  /** 形态中文名（标签显示用） */
  name: string
  /** 形态类型键（点击回调透传） */
  type: string
  /** [0]=结构起点 [1]=确认 K 线 [2..]=关键点（单信号实例恒为 0） */
  startIndex: number
  keyCount: number
  score: number
  qual: string
  invalid: boolean
  isNew: boolean
  /** 标签文本（如「W底（双重底） 88」） */
  label: string
  /** 安全带层级（KLineChart 创建期分配；-1/缺省 = 同屏过密，退化为小方块） */
  lane?: number
  /** 信号方向（hover 弹窗据此取 market_logic） */
  direction?: 'buy' | 'sell'
  /** 弱信号标识（2026-12-01 买点验证报告问题 4）：确认分 45~59 的「质量
   *  洼地」段——胜率 30% 但不低于随机基线，保留展示但与高分区分：
   *  标签带「弱」后缀 + 浮窗提示。false/缺省 = 正常信号。 */
  weak?: boolean
}

/** 标签 hover / click 的钩子（KLineChart 注入）。
 *
 *  浮窗三态（联动效果）：hover → 临时展示；单击 → 钉住（离开图标仍展示，
 *  浮窗右上角给关闭按钮）；双击 → 取消钉住并关闭。 */
export interface ChanPatternClickHooks {
  onPatternClick: (meta: ChanPatternMeta, x: number, y: number) => void
  onPatternHover?: (meta: ChanPatternMeta, x: number, y: number) => void
  onPatternLeave?: () => void
  onPatternDoubleClick?: (meta: ChanPatternMeta, x: number, y: number) => void
}

let hooks: ChanPatternClickHooks | null = null

/** 注入钩子（KLineChart 挂载时设置，卸载时置 null） */
export function setChanPatternClickHooks(h: ChanPatternClickHooks | null): void {
  hooks = h
}

let registered = false

/** 由 overlay figure 事件回调统一取 meta（figure 继承 overlay.extendData） */
function metaOf(overlay: unknown): ChanPatternMeta | undefined {
  return (overlay as { extendData?: ChanPatternMeta } | undefined)?.extendData
}

/** 注册买向形态覆盖层。幂等，重复调用安全。 */
export function registerChanPattern(): void {
  if (registered) return
  registered = true

  registerOverlay({
    name: 'chan_pattern',
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    onMouseEnter: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks?.onPatternHover) {
        hooks.onPatternHover(meta, params?.x ?? 0, params?.y ?? 0)
        return true
      }
      return false
    },
    onMouseLeave: () => {
      hooks?.onPatternLeave?.()
      return false
    },
    onClick: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks) {
        hooks.onPatternClick(meta, params?.x ?? 0, params?.y ?? 0)
        return true // 阻止冒泡到 K 线
      }
      return false
    },
    // 双击标签 → 取消钉住并关闭浮窗（overlay 级回调，自带 overlay 引用）
    onDoubleClick: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks?.onPatternDoubleClick) {
        hooks.onPatternDoubleClick(meta, params?.x ?? 0, params?.y ?? 0)
        return true
      }
      return false
    },
    createPointFigures: (params): OverlayFigure[] => {
      const { overlay, coordinates, bounding } = params
      const meta = metaOf(overlay)
      if (!meta || !coordinates || coordinates.length < 2) return []

      const direction = meta.direction ?? 'buy'
      const color = patternColor(meta.type, direction)
      const figures: OverlayFigure[] = []

      const p0 = coordinates[0] // 结构起点
      const p1 = coordinates[1] // 确认 K 线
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

      // 1) 参考线：结构起点 → 确认 K 线（形态色虚线；line figure 必须用 coordinates）
      //    只在可视区内画，避免历史信号拖出横穿全图的长斜线。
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

      // 3+4) 贴底安全带标签 + 从确认 K 线影线到标签的引出虚线。
      // lane 由 KLineChart 创建期分配；-1/超限（同屏过密）或锚点在视口外
      // → 退化为小方块标记，避免文字糊成一片、也避免历史信号挤在边界成一列。
      const badge = inView(p1.x)
        ? layoutBadge(p1.x, meta.label, 'bottom', bw, bh, meta.lane ?? -1)
        : null
      if (!badge) {
        // 锚点在视口外时也不画退化标记（否则会在边界外溢出）
        if (inView(p1.x)) figures.push(...buildCollapsedMark(p1.x, p1.y, 'bottom', color, bh))
        return figures
      }
      const t = badgeTheme(color, meta.invalid)
      figures.push(buildLeader(p1.x, p1.y, badge, 'bottom', t.leader))
      figures.push(...buildBadge(badge, meta.label, color, meta.invalid, meta.isNew, `pat:${meta.type}`))

      return figures
    },
  })
}
