// formatVolume.ts — 成交量单位换算与格式化（库内统一存「股」，界面展示「手 / 万手 / 亿手」）

/** A 股标准手：1 手 = 100 股 */
export const SHARES_PER_HAND = 100

/** 股 → 手 */
export function sharesToHands(shares: number): number {
  return shares / SHARES_PER_HAND
}

function trimTrailingZeros(text: string): string {
  return text.includes('.') ? text.replace(/\.?0+$/, '') : text
}

/** 格式化「手」数值（用于图例等需要固定小数位的可读场景） */
export function formatHands(hands: number | null | undefined): string {
  if (hands == null || !Number.isFinite(hands)) return '--'
  const abs = Math.abs(hands)
  if (abs >= 1e8) return `${(hands / 1e8).toFixed(2)}亿手`
  if (abs >= 1e4) return `${(hands / 1e4).toFixed(2)}万手`
  return `${Math.round(hands).toLocaleString('zh-CN')}手`
}

/** 直接把库内「股」数值格式化为「手 / 万手 / 亿手」 */
export function formatSharesAsHands(shares: number | null | undefined): string {
  if (shares == null || !Number.isFinite(shares)) return '--'
  return formatHands(sharesToHands(shares))
}

/** klinecharts customApi.formatBigNumber 回调：紧凑格式「手 / 万手 / 亿手」（去多余尾零） */
export function formatHandsAxis(value: string | number): string {
  const num = Number(value)
  if (!Number.isFinite(num)) return String(value)
  const abs = Math.abs(num)
  if (abs >= 1e8) return `${trimTrailingZeros((num / 1e8).toFixed(2))}亿手`
  if (abs >= 1e4) return `${trimTrailingZeros((num / 1e4).toFixed(1))}万手`
  return `${Math.round(num)}手`
}
