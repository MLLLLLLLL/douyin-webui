import { useEffect, useState } from 'react'
import { ChevronLeft, Download, RefreshCw, Search } from 'lucide-react'
import { toast } from '@/lib/toast'
import { EmptyState, Field, SelectControl } from '@/components/common'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { api, downloadFile, readableError } from '@/lib/api'
import { formatBytes, formatDateTime } from '@/lib/format'
import type { LiveLog } from '@/types'

type Session = { monitor_id: string; first_ts?: string; anchor_nickname?: string; anchor_display_id?: string; anchor_user_id?: string; room_name?: string; room_title_latest?: string; room_title_at_start?: string; active?: boolean; transcript_ready?: boolean; total_bytes?: number; file_count?: number }

export function LiveHistoryPanel({ initialMonitorId }: { initialMonitorId: string }) {
  const [sessions, setSessions] = useState<Session[]>([])
  const [selected, setSelected] = useState(initialMonitorId)
  const [sessionQuery, setSessionQuery] = useState('')
  const [kind, setKind] = useState('all')
  const [query, setQuery] = useState('')
  const [records, setRecords] = useState<LiveLog[]>([])
  const [nextBefore, setNextBefore] = useState<string | null>(null)
  const [hasMore, setHasMore] = useState(false)
  const [loading, setLoading] = useState(false)
  const [searched, setSearched] = useState(false)
  const loadSessions = async () => {
    try { const params = new URLSearchParams(); if (sessionQuery.trim()) params.set('q', sessionQuery.trim()); const response = await api<{ sessions?: Session[] }>(`/api/live/history/sessions?${params}`); setSessions(response.data.sessions || []); setSelected(current => current || initialMonitorId || '') } catch (error) { toast.error(`场次列表加载失败：${readableError(error)}`) }
  }
  useEffect(() => { void loadSessions() }, [])
  useEffect(() => { if (initialMonitorId) setSelected(initialMonitorId) }, [initialMonitorId])
  const session = sessions.find(item => item.monitor_id === selected)
  const fetchRecords = async (append = false) => {
    if (!selected) return void toast.info('请先选择场次')
    setLoading(true)
    const params = new URLSearchParams({ kind, limit: '300' })
    if (query.trim()) params.set('q', query.trim())
    if (append && nextBefore) params.set('before', nextBefore)
    try { const response = await api<{ logs?: LiveLog[]; next_before?: string; has_more?: boolean }>(`/api/live/history/${encodeURIComponent(selected)}/records?${params}`); const incoming = response.data.logs || []; setRecords(current => append ? [...incoming, ...current] : incoming); setNextBefore(response.data.next_before || null); setHasMore(Boolean(response.data.has_more)); setSearched(true) } catch (error) { toast.error(`历史记录查询失败：${readableError(error)}`) } finally { setLoading(false) }
  }
  const exportCsv = async () => {
    if (!selected) return void toast.info('请先选择场次')
    const params = new URLSearchParams({ kind }); if (query.trim()) params.set('q', query.trim())
    try { await downloadFile(`/api/live/history/${encodeURIComponent(selected)}/export?${params}`, `历史回放_${selected}_${kind}.csv`); toast.success('历史记录已导出') } catch (error) { toast.error(`导出失败：${readableError(error)}`) }
  }
  const downloadTranscript = async (format: string) => {
    if (!selected) return
    try { await downloadFile(`/api/live/transcript/${encodeURIComponent(selected)}/download?format=${format}`, `最终文稿_${selected}.${format}`) } catch (error) { toast.error(`文稿下载失败：${readableError(error)}`) }
  }
  return <div className="space-y-4 p-4 sm:p-6">
    <div className="grid gap-3 rounded-xl border bg-card p-4 lg:grid-cols-[1.4fr_1fr_150px_1fr_auto]"><Field label="场次"><SelectControl value={selected} onValueChange={value => { setSelected(value); setSearched(false); setRecords([]) }}><option value="">请选择场次</option>{sessions.map(item => <option key={item.monitor_id} value={item.monitor_id}>{formatDateTime(item.first_ts)} · {item.anchor_nickname || item.anchor_display_id || item.room_name || item.monitor_id} · {item.room_title_latest || item.room_title_at_start || '未记录标题'}</option>)}</SelectControl></Field><Field label="搜索场次"><div className="flex gap-1"><Input value={sessionQuery} onChange={event => setSessionQuery(event.target.value)} placeholder="主播、ID、直播标题" onKeyDown={event => { if (event.key === 'Enter') void loadSessions() }} /><Button variant="ghost" size="icon" onClick={loadSessions} aria-label="刷新场次"><RefreshCw /></Button></div></Field><Field label="记录类型"><SelectControl value={kind} onValueChange={setKind}><option value="all">全部</option><option value="chat">弹幕</option><option value="transcript">语音转写</option><option value="product">商品</option></SelectControl></Field><Field label="关键词"><Input value={query} onChange={event => setQuery(event.target.value)} placeholder="关键词过滤" onKeyDown={event => { if (event.key === 'Enter') void fetchRecords() }} /></Field><div className="flex items-end gap-2"><Button onClick={() => fetchRecords()} disabled={loading}><Search />{loading ? '查询中…' : '查询'}</Button><Button variant="outline" onClick={exportCsv}><Download />CSV</Button></div></div>
    {session && <div className="rounded-xl bg-muted/40 p-4 text-xs leading-6 text-muted-foreground"><p>{[session.anchor_nickname, session.anchor_display_id || session.anchor_user_id].filter(Boolean).join(' / ') || '未知主播'} · {session.room_title_latest || session.room_title_at_start || '未记录标题'} · 直播间 {session.room_name || '—'}</p><p>开始 {formatDateTime(session.first_ts)} · 文件 {session.file_count || 0} 个 · {formatBytes(session.total_bytes || 0)} · {session.active ? '监听中' : '已结束'}</p>{session.transcript_ready && <div className="mt-2 flex items-center gap-2"><span>最终文稿</span>{['txt', 'md', 'srt'].map(format => <Button key={format} variant="outline" size="xs" onClick={() => downloadTranscript(format)}>{format.toUpperCase()}</Button>)}</div>}</div>}
    {hasMore && <Button variant="outline" size="sm" disabled={loading} onClick={() => fetchRecords(true)}><ChevronLeft />加载更早记录</Button>}
    <div className="max-h-[52vh] min-h-64 overflow-y-auto rounded-xl border bg-card p-4 scrollbar-thin">{records.length ? <div className="space-y-1">{records.map((record, index) => <div key={record.cursor || `${record.timestamp}-${index}`} className="flex flex-wrap items-baseline gap-2 rounded-lg px-2 py-2 text-sm hover:bg-muted/40"><time className="font-mono text-xs text-muted-foreground">{record.message_time || record.timestamp?.slice(11, 19) || '—'}</time><Badge variant="secondary">{record.message_action || '事件'}</Badge>{record.viewer_nickname && <span className="text-xs font-medium text-primary">{record.viewer_nickname}{record.viewer_display_id ? ` (${record.viewer_display_id})` : ''}</span>}<span className="min-w-52 flex-1 leading-6">{record.message_content || record.line}</span>{record.message_action === '语音' && record.confidence && <Badge variant="outline">置信度 {record.confidence}</Badge>}{record.message_action === '语音' && record.draft_flag && <Badge variant="outline">草稿</Badge>}{(record.product_title || record.product_price_string) && <span className="w-full pl-16 text-xs text-muted-foreground">{[record.product_title, record.product_price_string].filter(Boolean).join(' · ')}</span>}</div>)}</div> : <EmptyState title={searched ? '该场次无匹配记录' : '尚未查询历史记录'} description={searched ? '调整记录类型或关键词后重试。' : '选择场次和记录类型，然后点击查询。'} className="min-h-56 border-0 bg-transparent" />}</div>
  </div>
}
