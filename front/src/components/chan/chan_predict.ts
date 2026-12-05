// chan_predict.ts — 形态预测三态覆盖层（XXX-预，2026-11-29）
//
// 用户需求：范围类形态在突破颈线**之前**就给出「-预」标识（最合理的试仓点），
// 之后随交易日推移演化为「确认」或「确认失败」，三个点都要在 K 线图上标出。
//
// 与 chan_pattern / chan_sell_pattern 的关系：
//   - 已有的两个 overlay 负责「形态已确认」的标签（贴底/贴顶安全带）；
//   - 本 overlay 只负责预测三态，贴在**相邻的内侧安全带**（买向预测贴底，
//     但比确认标签再往内一层），避免与确认标签抢同一行。
//
// 三态视觉（颜色 + 标签后缀 + 线型）：
//   pending   预测中   —— 形态色的虚线 + 「名称-预 分数」胶囊
//   confirmed 预测确认 —— 实线 + 勾 + 胶囊换成确认色（沿用形态色，去虚线）
//   failed    预测失败 —— 灰色虚线 + ✕，标签弱化（badgeTheme 的 invalid 分支）
//
// 绘制内容（每个预测点一个 overlay 实例）：
//   1. 预测 K 线的竖向短虚线（指向参考线，表示「从这里开始预判」）
//   2. 预测点小三角（▼/▲）落在预测 K 线的影线端点
//   3. 标尺线：预测点 → 参考线（颈线/上轨价位）的横向虚线段
//   4. 贴边安全带标签 + 引出虚线
import { registerOverlay, type OverlayFigure } from 'klinecharts'
import {
  badgeTheme,
  buildBadge,
  buildCollapsedMark,
  buildKeyDots,
  buildLeader,
  layoutBadge,
  patternColor,
} from './patternBadge'

/** 预测三态 */
export type PredictOutcome = 'pending' | 'confirmed' | 'failed'

/** 预测 overlay 元数据（存于 extendData，单信号） */
export interface ChanPredictMeta {
  /** 形态中文名（不含后缀） */
  name: string
  /** 形态类型键（保色用） */
  type: string
  direction: 'buy' | 'sell'
  /** 预测可信度 0~100 */
  score: number
  qual: string
  outcome: PredictOutcome
  /**
   * 预测 K 线下标 + 日期（点击回查唯一键）：同屏可能存在同形态同分数的
   * 多个预测点，只按 type+score 回查会取错证据数据（hover 卡内容混淆）。
   * 构建期由 buildPredictOverlay 从 pattern[].predict 原样携带。
   */
  preIdx: number
  preTime: string
  /**
   * 分档预测的档位角度（2026-11-29 圆弧底 30° / 60°）。单预测点形态缺省。
   * 同一形态可能同时有多个档位预测点，回查键必须带 tier 才能唯一定位。
   */
  tier?: number | null
  /** 标签文本（如「W底（双重底）-预 62」） */
  label: string
  /** 安全带层级（创建期分配；-1/缺省 = 同屏过密，退化为小方块） */
  lane?: number
}

export interface ChanPredictClickHooks {
  onPredictClick: (meta: ChanPredictMeta, x: number, y: number) => void
  onPredictHover?: (meta: ChanPredictMeta, x: number, y: number) => void
  onPredictLeave?: () => void
  onPredictDoubleClick?: (meta: ChanPredictMeta, x: number, y: number) => void
}

let hooks: ChanPredictClickHooks | null = null

export function setChanPredictClickHooks(h: ChanPredictClickHooks | null): void {
  hooks = h
}

let registered = false

function metaOf(overlay: unknown): ChanPredictMeta | undefined {
  return (overlay as { extendData?: ChanPredictMeta } | undefined)?.extendData
}

/** 三态颜色（形态色为基础，失败态走灰阶由 badgeTheme 负责） */
function predictColor(meta: ChanPredictMeta): string {
  if (meta.outcome === 'failed') return '#6B7280'
  return patternColor(meta.type, meta.direction)
}

/** 预测标识后缀（与后端 PREDICT_META 的措辞一致） */
export const OUTCOME_SUFFIX: Record<PredictOutcome, string> = {
  pending: '-预',
  confirmed: '-预✓',
  failed: '-预✕',
}

/** 注册预测三态覆盖层。幂等。 */
export function registerChanPredict(): void {
  if (registered) return
  registered = true

  registerOverlay({
    name: 'chan_predict',
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    onMouseEnter: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks?.onPredictHover) {
        hooks.onPredictHover(meta, params?.x ?? 0, params?.y ?? 0)
        return true
      }
      return false
    },
    onMouseLeave: () => {
      hooks?.onPredictLeave?.()
      return false
    },
    onClick: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks) {
        hooks.onPredictClick(meta, params?.x ?? 0, params?.y ?? 0)
        return true // 阻止冒泡到 K 线
      }
      return false
    },
    onDoubleClick: (params) => {
      const meta = metaOf(params?.overlay)
      if (meta && hooks) {
        hooks.onPredictDoubleClick?.(meta, params?.x ?? 0, params?.y ?? 0)
        return true
      }
      return false
    },
    createPointFigures: (params): OverlayFigure[] => {
      const { overlay, coordinates, bounding } = params
      const meta = metaOf(overlay)
      if (!meta || !coordinates || coordinates.length < 2) return []

      const [preCoord, refCoord] = coordinates
      if (!preCoord || !refCoord) return []

      const color = predictColor(meta)
      const side: 'top' | 'bottom' = meta.direction === 'sell' ? 'top' : 'bottom'
      const bw = (bounding?.width as number | undefined) ?? 0
      const bh = (bounding?.height as number | undefined) ?? 200
      const inView = (x: number): boolean => bw <= 0 || (x >= 0 && x <= bw)

      const figures: OverlayFigure[] = []

      // 1) 预测点 → 参考线 的竖向短虚线（表达「离突破还有多远」）
      if (inView(preCoord.x)) {
        figures.push({
          type: 'line',
          attrs: { coordinates: [preCoord, { x: preCoord.x, y: refCoord.y }] },
          styles: {
            style: 'dashed',
            color,
            size: 1,
            dashedValue: meta.outcome === 'failed' ? [2, 3] : [4, 3],
            smooth: false,
          },
        })
        // 2) 预测点标记：小实心三角（方向朝参考线），比确认标签的小圆圈更醒目
        figures.push(...buildKeyDots([preCoord], color))
      }

      // 3) 参考线横向虚线段（从预测 bar 向右延伸到参考线末端，表达目标位）
      if (bw > 0 && preCoord.x <= bw && refCoord.x >= 0) {
        figures.push({
          type: 'line',
          attrs: {
            coordinates: [
              { x: Math.max(preCoord.x, 0), y: refCoord.y },
              { x: Math.min(refCoord.x, bw), y: refCoord.y },
            ],
          },
          styles: {
            style: 'dashed',
            color,
            size: 1,
            dashedValue: [3, 5],
            smooth: false,
          },
        })
      }

      // 4) 贴边标签
      const badge = inView(preCoord.x)
        ? layoutBadge(preCoord.x, meta.label, side, bw, bh, meta.lane ?? -1)
        : null
      if (!badge) {
        if (inView(preCoord.x)) {
          figures.push(...buildCollapsedMark(preCoord.x, preCoord.y, side, color, bh))
        }
        return figures
      }
      const t = badgeTheme(color, meta.outcome === 'failed')
      figures.push(buildLeader(preCoord.x, preCoord.y, badge, side, t.leader))
      figures.push(
        ...buildBadge(
          badge,
          meta.label,
          color,
          meta.outcome === 'failed',
          meta.outcome === 'pending', // 待定预测才打「新信号」红点
          `pre:${meta.type}`,
        ),
      )
      return figures
    },
  })
}