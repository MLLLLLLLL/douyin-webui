export function formatDateTime(value: unknown) {
  if (!value) return '—'
  const date = value instanceof Date ? value : new Date(String(value))
  if (Number.isNaN(date.getTime())) return String(value)
  return new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  }).format(date)
}

export function formatDuration(value: unknown) {
  const seconds = Number(value)
  if (!Number.isFinite(seconds) || seconds < 0) return '—'
  if (seconds < 60) return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)} 秒`
  const total = Math.round(seconds)
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  const rest = total % 60
  if (hours) return `${hours} 小时 ${minutes} 分`
  return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分`
}

export function formatClock(value: unknown) {
  const seconds = Math.max(0, Math.floor(Number(value) || 0))
  const pad = (number: number) => String(number).padStart(2, '0')
  return `${pad(Math.floor(seconds / 3600))}:${pad(Math.floor((seconds % 3600) / 60))}:${pad(seconds % 60)}`
}

export function formatBytes(value: unknown) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '—'
  let size = Number(value)
  if (size < 1024) return `${size} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let index = -1
  do { size /= 1024; index += 1 } while (size >= 1024 && index < units.length - 1)
  return `${size.toFixed(1)} ${units[index]}`
}

export function relativeTime(timestamp: unknown) {
  if (!timestamp) return '—'
  const diff = Math.floor(Date.now() / 1000 - Number(timestamp))
  if (diff < 60) return '刚刚'
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`
  return formatDateTime(Number(timestamp) * 1000)
}

export function extractUrls(text: string) {
  return (String(text || '').match(/https?:\/\/[^\s<>"'，。；、）】》]+/gi) || [])
    .map(url => url.replace(/[.,;:!?，。；：！？)\]}】》]+$/, ''))
    .filter(Boolean)
}

export function extractFirstUrl(text: string) {
  return extractUrls(text)[0] || ''
}

export function safeDouyinUrl(value: unknown) {
  try {
    const url = new URL(String(value || ''))
    const host = url.hostname.toLowerCase()
    return url.protocol === 'https:' && (host === 'douyin.com' || host.endsWith('.douyin.com')) ? url.href : '#'
  } catch {
    return '#'
  }
}

function csvCell(value: unknown) {
  const text = String(value ?? '')
  if (/^[=+\-@]/.test(text)) return `"\t${text.replace(/"/g, '""')}"`
  return /[,"\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

export function toCsv(headers: string[], rows: unknown[][]) {
  return [headers.map(csvCell).join(','), ...rows.map(row => row.map(csvCell).join(','))].join('\n')
}

export const collectionTypeLabels: Record<string, string> = {
  single: '单条作品', user: '用户主页', search: '关键词搜索', deep: '深度采集', batch: '批量采集（旧）',
}

export const statusLabels: Record<string, string> = {
  running: '进行中', success: '成功', completed: '已完成', done: '完成', failed: '失败', error: '失败',
  interrupted: '已中断', cancelled: '已取消', partial_failed: '部分失败', pending: '排队中',
  extracting: '提取中', transcribing: '转写中', exporting: '导出中', cancelling: '取消中',
  waiting: '等待开播', starting: '启动中', closing: '收尾中', paused: '已暂停', active: '监听中',
  capturing: '采集中', finalizing: '收尾中', idle: '就绪', collecting: '采集信息', downloading: '下载中',
  dispatching: '创建任务', processing: '识别中', discovered: '等待下载', downloaded: '已下载', skipped: '已跳过',
}
