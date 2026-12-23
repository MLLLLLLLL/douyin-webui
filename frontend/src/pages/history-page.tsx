import { useEffect, useState } from 'react'
import { ChevronLeft, ChevronRight, Search } from 'lucide-react'
import { EmptyState, ErrorState, Field, LoadingState, PageHeader, StatusBadge } from '@/components/common'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { SelectControl } from '@/components/common'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api, readableError } from '@/lib/api'
import { collectionTypeLabels, formatDateTime, formatDuration, statusLabels } from '@/lib/format'

type Operation = { id: string; mode: string; status: string; target_value?: string; total_fetched?: number; total_new?: number; duration_ms?: number; started_at?: string; error_message?: string }
type HistoryData = { items?: Operation[]; total?: number; page_size?: number }
type Detail = { operation: Operation; items?: Array<{ data_type?: string; data_id?: string; action?: string; captured_at?: string }> }
const initialFilters = { mode: 'all', status: 'all', date_from: '', date_to: '', q: '' }

export function HistoryPage() {
  const [filters, setFilters] = useState(initialFilters)
  const [data, setData] = useState<HistoryData>({})
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<unknown>(null)
  const [detail, setDetail] = useState<Detail | null>(null)
  const [detailOpen, setDetailOpen] = useState(false)
  const load = async (targetPage = 1) => {
    setLoading(true); setPage(targetPage)
    const params = new URLSearchParams({ page: String(targetPage), page_size: '20', mode: filters.mode, status: filters.status, q: filters.q })
    if (filters.date_from) params.set('date_from', filters.date_from)
    if (filters.date_to) params.set('date_to', filters.date_to)
    try { const response = await api<HistoryData>(`/api/history/operations?${params}`); setData(response.data || {}); setError(null) } catch (reason) { setError(reason) } finally { setLoading(false) }
  }
  useEffect(() => { void load(1) }, [])
  const update = (key: keyof typeof initialFilters, value: string) => setFilters(current => ({ ...current, [key]: value }))
  const showDetail = async (id: string) => {
    try { const response = await api<Detail>(`/api/history/operations/${encodeURIComponent(id)}`); setDetail(response.data); setDetailOpen(true) } catch (reason) { setError(reason) }
  }
  const totalPages = Math.max(1, Math.ceil((data.total || 0) / (data.page_size || 20)))
  return (
    <>
      <PageHeader eyebrow="History" title="历史记录" description="查询所有采集、直播与转写操作，追溯关联数据" />
      <Card className="mb-5" size="sm"><CardContent><form className="grid gap-3 sm:grid-cols-2 lg:grid-cols-6" onSubmit={event => { event.preventDefault(); void load(1) }}>
        <Field label="类型"><SelectControl value={filters.mode} onValueChange={value => update('mode', value)}><option value="all">全部类型</option>{Object.entries({ ...collectionTypeLabels, live: '直播工作台', transcribe: '文件转写', transcribe_workflow: '采集转写' }).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</SelectControl></Field>
        <Field label="状态"><SelectControl value={filters.status} onValueChange={value => update('status', value)}><option value="all">全部状态</option>{['success', 'failed', 'running', 'interrupted', 'cancelled', 'partial_failed'].map(value => <option key={value} value={value}>{statusLabels[value]}</option>)}</SelectControl></Field>
        <Field label="开始日期"><Input type="date" value={filters.date_from} onChange={event => update('date_from', event.target.value)} /></Field>
        <Field label="结束日期"><Input type="date" value={filters.date_to} onChange={event => update('date_to', event.target.value)} /></Field>
        <Field label="关键词" className="lg:col-span-2"><div className="flex gap-2"><Input type="search" value={filters.q} onChange={event => update('q', event.target.value)} placeholder="搜索目标或关键词" /><Button type="submit" disabled={loading}><Search />查询</Button></div></Field>
      </form></CardContent></Card>
      {loading && !data.items ? <LoadingState /> : error && !data.items ? <ErrorState error={error} retry={() => load(page)} /> : data.items?.length ? <>
        <div className="space-y-3">{data.items.map(item => <button key={item.id} type="button" className="block w-full text-left" onClick={() => showDetail(item.id)}><Card size="sm" className="transition-colors hover:ring-primary/30"><CardContent><div className="flex items-start gap-3"><div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><span className="text-xs font-medium text-primary">{collectionTypeLabels[item.mode] || ({ live: '直播工作台', transcribe: '文件转写', transcribe_workflow: '采集转写' } as Record<string, string>)[item.mode] || item.mode}</span><StatusBadge status={item.status} /></div><p className="mt-2 truncate text-sm font-medium" title={item.target_value}>{item.target_value || '—'}</p><div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">{(item.mode !== 'live' || item.total_fetched) && <span>{item.total_fetched || 0} 条{item.total_new ? `（新 ${item.total_new}）` : ''}</span>}{Boolean(item.duration_ms) && <span>用时 {formatDuration(Number(item.duration_ms) / 1000)}</span>}<span>{formatDateTime(item.started_at)}</span></div></div><ChevronRight className="mt-4 size-4 text-muted-foreground" /></div></CardContent></Card></button>)}</div>
        <div className="mt-5 flex items-center justify-between"><span className="text-sm text-muted-foreground">共 {data.total || 0} 条记录</span><div className="flex items-center gap-2"><Button variant="outline" size="sm" disabled={page <= 1 || loading} onClick={() => load(page - 1)}><ChevronLeft />上一页</Button><span className="tabular px-2 text-sm">{page} / {totalPages}</span><Button variant="outline" size="sm" disabled={page >= totalPages || loading} onClick={() => load(page + 1)}>下一页<ChevronRight /></Button></div></div>
      </> : <EmptyState title="暂无历史记录" description="调整筛选条件，或先完成一次采集任务。" />}
      <Dialog open={detailOpen} onOpenChange={setDetailOpen}><DialogContent className="max-h-[88vh] overflow-y-auto overflow-x-hidden sm:max-w-3xl"><DialogHeader><DialogTitle>记录详情</DialogTitle><DialogDescription>{detail?.operation.target_value || '操作信息与关联数据'}</DialogDescription></DialogHeader>{detail && <div className="space-y-5"><div className="grid gap-4 rounded-xl bg-muted/40 p-4 sm:grid-cols-3"><div><p className="text-xs text-muted-foreground">类型</p><p className="mt-1 text-sm font-medium">{collectionTypeLabels[detail.operation.mode] || detail.operation.mode}</p></div><div><p className="text-xs text-muted-foreground">状态</p><div className="mt-1"><StatusBadge status={detail.operation.status} /></div></div><div><p className="text-xs text-muted-foreground">条数</p><p className="mt-1 text-sm font-medium">{detail.operation.total_fetched || 0}{detail.operation.total_new ? `（新增 ${detail.operation.total_new}）` : ''}</p></div><div><p className="text-xs text-muted-foreground">用时</p><p className="mt-1 text-sm">{detail.operation.duration_ms ? formatDuration(detail.operation.duration_ms / 1000) : '—'}</p></div><div><p className="text-xs text-muted-foreground">时间</p><p className="mt-1 text-sm">{formatDateTime(detail.operation.started_at)}</p></div></div>{detail.operation.error_message && <p className="rounded-lg bg-destructive/5 p-3 text-sm text-destructive">{detail.operation.error_message}</p>}<div><h3 className="mb-3 font-medium">关联数据（{detail.items?.length || 0} 条）</h3><div className="overflow-x-auto rounded-xl border"><Table><TableHeader><TableRow><TableHead>数据</TableHead><TableHead>标识</TableHead><TableHead>动作</TableHead><TableHead>时间</TableHead></TableRow></TableHeader><TableBody>{detail.items?.length ? detail.items.map((item, index) => <TableRow key={index}><TableCell>{item.data_type}</TableCell><TableCell className="max-w-52 truncate font-mono text-xs">{item.data_id}</TableCell><TableCell>{item.action}</TableCell><TableCell>{formatDateTime(item.captured_at)}</TableCell></TableRow>) : <TableRow><TableCell colSpan={4} className="py-8 text-center text-muted-foreground">暂无关联数据</TableCell></TableRow>}</TableBody></Table></div></div></div>}</DialogContent></Dialog>
      {error && data.items?.length ? <p className="mt-4 text-sm text-destructive">{readableError(error)}</p> : null}
    </>
  )
}
