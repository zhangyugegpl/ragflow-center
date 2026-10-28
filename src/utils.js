import { ElMessage } from 'element-plus'
import { api } from './api.js'

export function notifyError(error) {
  if (error === 'cancel' || error === 'close') return
  const fields = error?.fields?.map(item => `${item.field}：${item.message}`).join('；')
  ElMessage.error({ message: fields ? `${error.message}（${fields}）` : error?.message || '操作未完成，请重试', duration: 6500 })
}
const beijingTime = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' })
export function formatTime(value) {
  if (value == null || value === '' || (typeof value === 'string' && !value.trim())) return '—'
  const source = typeof value === 'string' && value.match(/^(\d{4}-\d{2}-\d{2})[T ]((?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)(\.\d+)?(Z|[+-]\d{2}:?\d{2})$/i)
  if (!source) return value
  const date = new Date(`${source[1]}T${source[2]}${source[4]}`)
  const calendarDate = new Date(`${source[1]}T00:00:00Z`)
  if (Number.isNaN(date.getTime()) || Number.isNaN(calendarDate.getTime()) || calendarDate.toISOString().slice(0, 10) !== source[1]) return value
  // Date 只保留毫秒；时区转换使用整秒，秒小数保留源字符串的全部精度。
  const parts = Object.fromEntries(beijingTime.formatToParts(date).map(part => [part.type, part.value]))
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}${source[3] || ''}`
}
export function formatBytes(value) {
  if (value == null) return '未知'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} MB`
  return `${(value / 1024 ** 3).toFixed(2)} GB`
}
export async function allPages(path, query = {}) {
  const items = []
  for (let page = 1; ; page++) {
    const data = await api(path, { query: { ...query, page, page_size: 100 } })
    items.push(...data.items)
    if (!data.has_more) return items
  }
}
