/**
 * 只把 http/https 链接渲染成可点击链接，避免 javascript:/data: 等协议。
 * 返回空字符串表示不可点击，调用方按纯文本渲染。
 */
export function safeNewsUrl(url?: string | null): string {
  const text = (url || '').trim()
  return /^https?:\/\//i.test(text) ? text : ''
}
