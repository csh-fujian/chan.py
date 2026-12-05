// patternBadge.ts — 形态信号标签绘制（K 线页四项改进的统一实现）
//
// 设计目标（用户反馈）：
//  1. 明暗主题下都必须清晰可读 —— 不再用低 alpha 的黑底 + 深色文字，
//     改为「主题感知」的高对比实底胶囊：暗色 → 近黑底 + 亮色描边 + 亮色文字；
//     明亮 → 近白底 + 深色描边 + 深色文字。文字与底色的对比恒 > 4.5:1。
//  2. 标签不遮挡 K 线柱与缠论划线 —— 标签统一推到绘图区**顶部/底部安全带**
//     （买向贴底、卖向贴顶），用虚线从 K 线影线端点引出到标签。
//  3. 宽度自适应文字内容（不再固定 52px 裁字）。
//
// 坐标约定：figures 的 attrs 为 canvas 绘图坐标（已由 klinecharts 按 dpr 缩放），
// 本模块只负责「几何」与「配色」，不含任何数据获取逻辑。
import type { OverlayFigure } from 'klinecharts'
import { getChanPalette, currentTheme } from './palette'

/** 标签样式的主题感知配色 */
export interface BadgeTheme {
  /** 胶囊底色 */
  fill: string
  /** 胶囊描边 */
  border: string
  /** 文字色 */
  text: string
  /** 引出虚线色 */
  leader: string
}

/**
 * 按形态色相与当前主题生成高对比胶囊配色。
 *
 * 为什么不用固定黑底：暗色主题下纯黑底 + 形态彩色文字在密集区域会糊成一片；
 * 明亮主题下纯黑底又过于突兀。这里把「形态色」只用于描边与引出线（保身份），
 * 底色与文字走「底色/文字」严格反差，保证任何主题下都可读。
 */
export function badgeTheme(accent: string, invalid: boolean): BadgeTheme {
  const theme = currentTheme()
  if (invalid) {
    // 失效：灰阶弱化，但仍然保证可读（不做「几乎看不见」的 0.25 alpha）
    return theme === 'light'
      ? {
          fill: 'rgba(243, 244, 246, 0.96)',
          border: '#9CA3AF',
          text: '#4B5563',
          leader: 'rgba(156, 163, 175, 0.75)',
        }
      : {
          fill: 'rgba(31, 41, 55, 0.94)',
          border: '#6B7280',
          text: '#C7CDD4',
          leader: 'rgba(107, 114, 128, 0.7)',
        }
  }
  return theme === 'light'
    ? {
        // 浅底：白胶囊 + 深色文字 + 形态色描边
        fill: 'rgba(255, 255, 255, 0.97)',
        border: accent,
        text: '#111827',
        leader: accent,
      }
    : {
        // 暗底：近黑胶囊 + 亮色文字 + 形态色描边
        fill: 'rgba(13, 17, 23, 0.94)',
        border: accent,
        text: '#F3F4F6',
        leader: accent,
      }
}

/**
 * 估算文本宽度（BADGE_FONT_SIZE 下的粗估；中文字宽≈字号，西文≈0.58 字号）。
 * 创建期（KLineChart 分配 lane）与绘制期（layoutBadge）共用同一函数，
 * 保证两边算出的胶囊宽度一致 —— 否则 lane 避让会与实际占位错位。
 */
export function estimateTextWidth(text: string, fontSize: number): number {
  let w = 0
  for (const ch of text) {
    // 中日韩 / 全角标点 → 1 个字号宽；其余按 0.58
    w += /[　-鿿＀-￯]/.test(ch) ? fontSize : fontSize * 0.58
  }
  return w
}

/** 胶囊宽度（创建期分配 lane 与绘制期共用） */
export function badgeWidth(label: string): number {
  return Math.round(estimateTextWidth(label, BADGE_FONT_SIZE) + BADGE_PAD_X * 2)
}

/** 同层标签间最小水平间隔（创建期防重叠用） */
export const BADGE_GAP_X = 3

export interface BadgeGeometry {
  /** 胶囊左上角 */
  x: number
  y: number
  width: number
  height: number
  /** 文字中心 */
  textX: number
  textY: number
}

const BADGE_FONT_SIZE = 11
const BADGE_PAD_X = 7
const BADGE_HEIGHT = 20
/** 标签与绘图区边缘的留白 */
const EDGE_MARGIN = 4
/**
 * 贴顶安全带起始偏移：跳过 pane 顶部那一行指标图例（MA5/10/20/60 数值）。
 * 从 EDGE_MARGIN 直接贴顶会压在图例文字上，两者互相糊。
 */
const TOP_SAFE_OFFSET = 22
/** 引出虚线与标签的间隙 */
const LEADER_GAP = 6
/** 安全带内的叠放层数（一层放不下就往内摞一层，最多 3 层） */
export const BADGE_LANES = 3

/**
 * 计算标签几何：贴顶（卖向）或贴底（买向）安全带，水平以价格点 x 居中，
 * 并钳制在绘图区内。
 *
 * lane 由调用方（KLineChart.rebuildPatternOverlay）在**创建期**按信号密度
 * 一次性算好：每个形态信号是独立的 overlay 实例，绘制回调里看不到彼此，
 * 无法就地避让；用时间窗共享占位表则会随重绘帧率抖动。创建期分配是确定性的，
 * 缩放/平移时标签层级也不会跳。
 *
 * 返回 null 的两种情况（调用方退化为「小方块 + 引出虚线」）：
 *  - 锚点滚出视口：钳制到边缘会让十几个历史信号在左边界摞成一列；
 *  - lane 超出层数上限：同屏信号过密，再画字会糊成一片。
 */
export function layoutBadge(
  anchorX: number,
  label: string,
  side: 'top' | 'bottom',
  boundingWidth: number,
  boundingHeight: number,
  lane: number,
): BadgeGeometry | null {
  // 锚点滚出视口 → 不画标签（引出线也无意义）
  if (boundingWidth > 0 && (anchorX < 0 || anchorX > boundingWidth)) return null
  if (lane < 0 || lane >= BADGE_LANES) return null

  const width = badgeWidth(label)
  const height = BADGE_HEIGHT
  const paneMaxY = Math.max(height + EDGE_MARGIN, boundingHeight)

  // 水平居中对齐锚点，并钳制在绘图区左右边界内（boundingWidth 不可靠时按 0 处理）
  const halfW = width / 2
  const maxX = boundingWidth > 0 ? boundingWidth : Number.POSITIVE_INFINITY
  const cx = Math.min(Math.max(anchorX, halfW + 1), Math.max(halfW + 1, maxX - halfW - 1))
  const x = Math.round(cx - halfW)

  const offset = lane * (height + 2)
  const y =
    side === 'top'
      ? TOP_SAFE_OFFSET + EDGE_MARGIN + offset
      : paneMaxY - height - EDGE_MARGIN - offset
  return {
    x,
    y: Math.round(y),
    width,
    height,
    textX: Math.round(x + halfW),
    textY: Math.round(y + height / 2),
  }
}

/**
 * 打出「K 线影线端点 → 标签边缘」的虚线引出段。
 * 分成两段折线（先纵向出安全距离、再横向对齐标签中心），避免长斜线压住 K 线。
 */
export function buildLeader(
  anchorX: number,
  anchorY: number,
  badge: BadgeGeometry,
  side: 'top' | 'bottom',
  color: string,
): OverlayFigure {
  // 标签朝向锚点的那条边
  const badgeEdgeY = side === 'top' ? badge.y + badge.height : badge.y
  // 先沿纵向从锚点走到「标签外侧 + 间隙」，再横向补到标签中心
  const bendY = side === 'top' ? badgeEdgeY + LEADER_GAP : badgeEdgeY - LEADER_GAP
  const pts: Array<{ x: number; y: number }> = [
    { x: anchorX, y: anchorY },
    { x: anchorX, y: bendY },
    { x: badge.textX, y: bendY },
  ]
  // 锚点与 bend 太近时省掉纵向段，画一条直线
  if (Math.abs(anchorY - bendY) < 1.5) {
    pts.splice(1, 1)
  }
  return {
    type: 'line',
    attrs: { coordinates: pts },
    styles: {
      // line figure 虚线必须 style: 'dashed'（klinecharts 仅此时消费 dashedValue，
      // 'stroke' 不是 line 的合法 style，会退化为实线）
      style: 'dashed',
      color,
      size: 1,
      // klinecharts line figure 字段名是 coordinates（不是 points）
      dashedValue: [3, 3],
      smooth: false,
    },
  }
}

/**
 * 打一个完整标签（胶囊 rect + 居中文字 + 新信号圆点）。
 * key 用于 hover/click 命中反查（`pat:<id>` 由调用方拼）。
 */
export function buildBadge(
  badge: BadgeGeometry,
  label: string,
  color: string,
  invalid: boolean,
  isNew: boolean,
  key?: string,
): OverlayFigure[] {
  const t = badgeTheme(color, invalid)
  const figures: OverlayFigure[] = [
    {
      type: 'rect',
      ...(key ? { key } : {}),
      attrs: {
        x: badge.x,
        y: badge.y,
        width: badge.width,
        height: badge.height,
        // 圆角无法在 rect 上直接表达（库的 borderRadius 仅部分样式生效），用描边+填充即可
      },      styles: {
        style: 'stroke_fill',
        color: t.fill,
        borderColor: t.border,
        borderSize: 1,
        borderRadius: 4,
        // 关键：不忽略事件，保证 hover 能命中标签
      },
    },
    {
      type: 'text',
      ...(key ? { key } : {}),
      attrs: {
        x: badge.textX,
        y: badge.textY,
        text: label,
        align: 'center',
        baseline: 'middle',
      },
      styles: {
        // 必须显式清掉 backgroundColor：klinecharts 的 text figure 默认
        // backgroundColor 是主题蓝 #1677FF，drawText 会先 drawRect 铺一层
        // 蓝底再写字 —— 那层蓝底正好盖住我们刚画的胶囊，图上只剩蓝块。
        // style 也不能传 'fill'（会触发 drawRect 的填充分支），
        // 用 'stroke' + borderSize 0 让它一个像素都不画。
        style: 'stroke',
        color: t.text,
        size: BADGE_FONT_SIZE,
        weight: '600',
        backgroundColor: 'transparent',
        borderSize: 0,
        borderColor: 'transparent',
        paddingLeft: 0,
        paddingRight: 0,
        paddingTop: 0,
        paddingBottom: 0,
      },
    },
  ]
  if (isNew) {
    // 新信号：标签左上角一个实心小圆点（不再压在文字上）
    figures.push({
      type: 'circle',
      attrs: { x: badge.x + 3, y: badge.y + 3, r: 3.2 },
      styles: { style: 'fill', color: '#F6465D' },
    })
  }
  return figures
}

/** 形态专属色（买向绿系 / 卖向橙红系；明暗主题都由胶囊底色兜底对比度） */
export const BUY_TYPE_COLORS: Record<string, string> = {
  w_bottom: '#F0B90B',
  head_shoulders: '#C084FC',
  box_breakout: '#60A5FA',
  ascending_triangle: '#34D399',
  low_flag: '#F97316',
  v_reversal: '#EF4444',
  rounding_bottom: '#22D3EE',
  cup_handle: '#A3E635',
}

export const SELL_TYPE_COLORS: Record<string, string> = {
  dark_cloud_cover: '#FB923C',
  shooting_star: '#F87171',
  hanging_man: '#E879F9',
  high_engulfing: '#F43F5E',
  high_engulfing_gap: '#DC2626',
  // 十二种顶部逃顶形态扩展（2026-11-29）：橙红→深红渐层，顶部结构类更深
  double_top: '#EF4444',
  triple_top: '#DC2626',
  head_shoulders_top: '#B91C1C',
  rounding_top: '#F472B6',
  box_top: '#FB7185',
  bearish_harami: '#FDBA74',
  deluge: '#E11D48',
  counter_attack: '#FCA5A5',
  evening_star: '#BE123C',
}

/** 取形态色（买向/卖向表合一，palette 兜底） */
export function patternColor(type: string, direction: 'buy' | 'sell'): string {
  const pal = getChanPalette()
  const map = direction === 'sell' ? SELL_TYPE_COLORS : BUY_TYPE_COLORS
  return map[type] ?? (direction === 'sell' ? pal.sell : pal.buy) ?? '#F0B90B'
}

/** 关键点小圆圈（结构起点 / 各枢轴），描边用形态色 */
export function buildKeyDots(
  coords: Array<{ x: number; y: number }>,
  color: string,
): OverlayFigure[] {
  return coords.map((p) => ({
    type: 'circle',
    attrs: { x: p.x, y: p.y, r: 2.5 },
    styles: {
      style: 'stroke_fill',
      color: 'transparent',
      borderColor: color,
      borderSize: 1.2,
    },
  }))
}

/**
 * 安全带三层都排满时的退化画法：不打文字，只在安全带附近留一个 3px 小方块
 * 并从 K 线影线端点引出虚线。这样密集区不会糊成文字墙，但每个信号依然可见
 * （鼠标悬浮该 overlay 仍会弹出完整说明卡）。
 */
export function buildCollapsedMark(
  anchorX: number,
  anchorY: number,
  side: 'top' | 'bottom',
  color: string,
  boundingHeight: number,
): OverlayFigure[] {
  const bandY =
    side === 'top'
      ? EDGE_MARGIN + BADGE_LANES * (BADGE_HEIGHT + 2)
      : Math.max(BADGE_HEIGHT + EDGE_MARGIN, boundingHeight) - EDGE_MARGIN - BADGE_LANES * (BADGE_HEIGHT + 2)
  return [
    {
      type: 'line',
      attrs: { coordinates: [{ x: anchorX, y: anchorY }, { x: anchorX, y: bandY }] },
      // line figure 虚线必须 style: 'dashed'（'stroke' 会退化为实线）
      styles: { style: 'dashed', color, size: 1, dashedValue: [3, 3], smooth: false },
    },
    {
      type: 'rect',
      attrs: { x: anchorX - 3, y: bandY - 3, width: 6, height: 6 },
      styles: { style: 'stroke_fill', color, borderColor: color, borderSize: 1 },
    },
  ]
}
