import { useState } from 'react'
import { ChevronDown, ChevronRight, Download, Trash2, XCircle } from 'lucide-react'
import { toast } from '@/lib/toast'
import { EmptyState, ErrorState, PageHeader, RefreshButton, StatusBadge } from '@/components/common'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Progress } from '@/components/ui/progress'
import { usePolling } from '@/hooks/use-polling'
import { api, downloadFile, readableError } from '@/lib/api'
import { collectionTypeLabels, formatBytes, formatDuration } from '@/lib/format'

type CollectionItem = { id: string; type: string; status: string; target?: string; progress?: number; total_items?: number; items_found?: number; current_item?: string; elapsed_sec?: number; speed_bps?: number; bytes_downloaded?: number; message?: string }

export function ProgressPage() {
  const [items, setItems] = useState<CollectionItem[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<unknown>(null)
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const [speedUnit, setSpeedUnit] = useState<'MB' | 'Mb'>('MB')
  const [busy, setBusy] = useState(false)
  const refresh = async () => {
    try { const response = await api<CollectionItem[]>('/api/progress/collections', { silentAuth: true }); setItems(Array.isArray(response.data) ? response.data : []); setError(null) }
    catch (reason) { setError(reason) } finally { setLoading(false) }
  }
  usePolling(refresh, 1500)
  const speed = (bps: number) => speedUnit === 'Mb' ? `${(bps * 8 / 1048576).toFixed(1)} Mb/s` : `${(bps / 1048576).toFixed(1)} MB/s`
  const cancel = async (id: string) => {
    if (!window.confirm('确定取消该采集任务？已采集的数据会保留。')) return
    try { await api(`/api/progress/collections/${encodeURIComponent(id)}/cancel`, { method: 'POST' }); toast.info('已请求取消'); await refresh() } catch (reason) { toast.error(`取消失败：${readableError(reason)}`) }
  }
  const remove = async (id: string) => {
    if (!window.confirm('确定移除此进度记录？')) return
    try { await api(`/api/progress/collections/${encodeURIComponent(id)}`, { method: 'DELETE' }); toast.success('记录已移除'); await refresh() } catch (reason) { toast.error(`移除失败：${readableError(reason)}`) }
  }
  const clear = async () => {
    const targets = items.filter(item => item.status !== 'running')
    if (!targets.length || !window.confirm(`确定清空 ${targets.length} 条历史记录？运行中的任务和已保存的数据会保留。`)) return
    setBusy(true)
    let failed = 0
    for (const item of targets) { try { await api(`/api/progress/collections/${encodeURIComponent(item.id)}`, { method: 'DELETE' }) } catch { failed += 1 } }
    setBusy(false)
    if (failed) toast.error(`部分记录清空失败：${failed} 条`); else toast.success('历史记录已清空')
    await refresh()
  }
  const exportThread = async (target: string) => {
    const id = target.match(/\/(?:video|note)\/(\d+)/)?.[1]
    if (!id) return
    try { await downloadFile(`/api/data/export-comment-thread?aweme_id=${encodeURIComponent(id)}`, `评论树_${id}.csv`); toast.success('评论树导出成功') } catch (reason) { toast.error(`导出失败：${readableError(reason)}`) }
  }
  return (
    <>
      <PageHeader eyebrow="Progress" title="采集进度" description="统一查看正在运行与已经结束的采集任务" actions={<><Button variant="outline" size="sm" onClick={() => setSpeedUnit(unit => unit === 'MB' ? 'Mb' : 'MB')}>{speedUnit === 'MB' ? 'MB/s' : 'Mb/s'}</Button><Button variant="outline" size="sm" disabled={busy || !items.some(item => item.status !== 'running')} onClick={clear}>清空历史</Button><RefreshButton onClick={refresh} loading={loading} /></>} />
      {error && !items.length ? <ErrorState error={error} retry={refresh} /> : items.length ? <div className="space-y-3">{items.map(item => {
        const open = expanded.has(item.id)
        const percent = Math.min(100, Math.max(0, Number(item.progress) || 0))
        const running = item.status === 'running'
        return <Card key={item.id} size="sm"><CardContent>
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
            <button type="button" className="flex min-w-0 flex-1 items-center gap-3 text-left" onClick={() => setExpanded(current => { const next = new Set(current); if (next.has(item.id)) next.delete(item.id); else next.add(item.id); return next })} aria-expanded={open}>
              {open ? <ChevronDown className="size-4 shrink-0 text-muted-foreground" /> : <ChevronRight className="size-4 shrink-0 text-muted-foreground" />}
              <span className="hidden rounded-md bg-primary/8 px-2 py-1 text-xs font-medium text-primary sm:inline">{collectionTypeLabels[item.type] || item.type}</span>
              <span className="min-w-0 flex-1 truncate text-sm font-medium" title={item.target}>{item.target || '未命名任务'}</span>
            </button>
            <div className="flex items-center gap-2 pl-7 sm:pl-0"><StatusBadge status={item.status} />{running ? <Button variant="outline" size="sm" onClick={() => cancel(item.id)}><XCircle />取消</Button> : <><>{item.type === 'deep' && /\/(?:video|note)\/\d+/.test(item.target || '') && <Button variant="ghost" size="sm" onClick={() => exportThread(item.target || '')}><Download />评论树</Button>}</><Button variant="ghost" size="icon-sm" aria-label="移除记录" onClick={() => remove(item.id)}><Trash2 /></Button></>}</div>
          </div>
          <div className="mt-4 flex items-center gap-3"><Progress value={percent} className="h-2 flex-1" /><span className="tabular w-10 text-right text-xs text-muted-foreground">{percent}%</span></div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">{item.message && item.message !== item.status && <span>{item.message}</span>}{Boolean(item.elapsed_sec) && <span>用时 {formatDuration(item.elapsed_sec)}</span>}{Boolean(item.speed_bps) && <span>{speed(Number(item.speed_bps))}</span>}{Boolean(item.bytes_downloaded) && <span>已下载 {formatBytes(item.bytes_downloaded)}</span>}</div>
          {open && <div className="mt-4 rounded-xl bg-muted/40 p-4"><div className="grid grid-cols-2 gap-4 sm:grid-cols-4"><div><p className="text-xs text-muted-foreground">总文件数</p><p className="tabular mt-1 font-medium">{item.total_items || '?'}</p></div><div><p className="text-xs text-muted-foreground">已采集</p><p className="tabular mt-1 font-medium">{item.items_found || 0}</p></div><div><p className="text-xs text-muted-foreground">用时</p><p className="mt-1 font-medium">{formatDuration(item.elapsed_sec)}</p></div><div><p className="text-xs text-muted-foreground">网速</p><p className="tabular mt-1 font-medium">{speed(Number(item.speed_bps) || 0)}</p></div></div>{item.current_item && <p className="mt-4 break-all text-xs text-muted-foreground">当前采集：<span className="font-mono text-foreground">{item.current_item}</span></p>}</div>}
        </CardContent></Card>
      })}</div> : <EmptyState title="暂无采集活动" description="提交作品采集或深度采集任务后，可在这里查看实时进度。" />}
    </>
  )
}
