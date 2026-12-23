import { useEffect, useState } from 'react'
import { ChevronLeft, ChevronRight, Download, FileAudio, FileVideo, Package, Search } from 'lucide-react'
import { toast } from '@/lib/toast'
import { EmptyState, ErrorState, Field, LoadingState, PageHeader } from '@/components/common'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { SelectControl } from '@/components/common'
import { api, readableError, safeDownloadUrl } from '@/lib/api'
import { formatBytes, formatDateTime } from '@/lib/format'

type MediaFile = { id: string; name: string; kind: string; source: string; size_bytes: number; modified_at?: string; download_url: string }
type FilesData = { items: MediaFile[]; total: number; limits?: { max_files: number; max_bytes: number } }
const sourceLabels: Record<string, string> = { collection: '作品采集', workflow: '采集转写', transcribe: '文件转写', live: '直播录像' }

export function DownloadsPage() {
  const [items, setItems] = useState<MediaFile[]>([])
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [offset, setOffset] = useState(0)
  const [total, setTotal] = useState(0)
  const [kind, setKind] = useState('all')
  const [query, setQuery] = useState('')
  const [limits, setLimits] = useState({ max_files: 100, max_bytes: 2147483648 })
  const [loading, setLoading] = useState(true)
  const [building, setBuilding] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [archive, setArchive] = useState<{ download_url: string; filename: string; expires_in: number } | null>(null)
  const limit = 50
  const load = async (nextOffset = 0) => {
    setLoading(true); setError(null); setArchive(null); setSelected(new Set()); setOffset(nextOffset)
    const params = new URLSearchParams({ kind, q: query.trim(), limit: String(limit), offset: String(nextOffset) })
    try { const response = await api<FilesData>(`/api/downloads/files?${params}`); setItems(response.data.items || []); setTotal(response.data.total || 0); if (response.data.limits) setLimits(response.data.limits) } catch (reason) { setError(reason) } finally { setLoading(false) }
  }
  useEffect(() => { void load(0) }, [])
  const toggle = (id: string, checked: boolean) => {
    setSelected(current => {
      const next = new Set(current)
      if (checked) { if (next.size >= limits.max_files) { toast.info(`每次最多选择 ${limits.max_files} 个文件`); return current } next.add(id) } else next.delete(id)
      return next
    })
    setArchive(null)
  }
  const createArchive = async () => {
    const chosen = items.filter(item => selected.has(item.id))
    if (!chosen.length) return
    if (chosen.reduce((sum, item) => sum + item.size_bytes, 0) > limits.max_bytes) return void toast.info(`已选文件超过 ${formatBytes(limits.max_bytes)}，请减少选择或单独下载`)
    setBuilding(true); setArchive(null)
    try { const response = await api<typeof archive>('/api/downloads/archives', { method: 'POST', body: JSON.stringify({ ids: chosen.map(item => item.id) }), timeout: 600_000 }); if (response.data) setArchive(response.data); toast.success('ZIP 已生成，请点击下载') } catch (reason) { toast.error(`打包失败：${readableError(reason)}`) } finally { setBuilding(false) }
  }
  const allSelected = items.length > 0 && items.every(item => selected.has(item.id))
  return (
    <>
      <PageHeader eyebrow="Downloads" title="下载到当前设备" description="媒体保存在服务器，选择后通过浏览器保存到这台电脑或手机" />
      <Card className="mb-5" size="sm"><CardContent><form className="grid gap-3 sm:grid-cols-[1fr_180px_auto]" onSubmit={event => { event.preventDefault(); void load(0) }}><Field label="搜索文件"><Input type="search" value={query} onChange={event => setQuery(event.target.value)} placeholder="输入文件名" maxLength={200} /></Field><Field label="文件类型"><SelectControl value={kind} onValueChange={setKind}><option value="all">全部媒体</option><option value="video">视频</option><option value="audio">音频</option></SelectControl></Field><div className="flex items-end"><Button type="submit" disabled={loading}><Search />搜索 / 刷新</Button></div></form></CardContent></Card>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3"><label className="flex items-center gap-2 text-sm"><Checkbox checked={allSelected} onCheckedChange={checked => { setSelected(checked ? new Set(items.slice(0, limits.max_files).map(item => item.id)) : new Set()); setArchive(null) }} disabled={!items.length || loading} />选择本页{selected.size > 0 && <span className="text-muted-foreground">（{selected.size}）</span>}</label><Button variant="outline" disabled={!selected.size || building || loading} onClick={createArchive}><Package />{building ? '正在生成 ZIP…' : `打包下载（${selected.size}）`}</Button></div>
      {loading && !items.length ? <LoadingState label="正在读取服务器媒体…" /> : error && !items.length ? <ErrorState error={error} retry={() => load(offset)} /> : items.length ? <div className="space-y-2">{items.map(item => <Card key={item.id} size="sm"><CardContent className="flex items-center gap-3"><Checkbox checked={selected.has(item.id)} onCheckedChange={checked => toggle(item.id, checked === true)} aria-label={`选择 ${item.name}`} /><div className="grid size-9 shrink-0 place-items-center rounded-lg bg-muted text-muted-foreground">{item.kind === 'audio' ? <FileAudio className="size-4" /> : <FileVideo className="size-4" />}</div><div className="min-w-0 flex-1"><p className="truncate text-sm font-medium" title={item.name}>{item.name}</p><p className="mt-1 text-xs text-muted-foreground">{item.kind === 'audio' ? '音频' : '视频'} · {formatBytes(item.size_bytes)} · {sourceLabels[item.source] || item.source}{item.modified_at && ` · ${formatDateTime(item.modified_at)}`}</p></div><Button asChild variant="outline" size="sm"><a href={safeDownloadUrl(item.download_url)} download><Download />下载到设备</a></Button></CardContent></Card>)}</div> : <EmptyState title="暂无可下载媒体" description="请先完成媒体采集、录制或保留提取的音频，再刷新列表。" />}
      <div className="mt-5 flex items-center justify-between"><p className="text-sm text-muted-foreground">{total ? `共 ${total} 个文件，显示 ${offset + 1}–${offset + items.length}` : ''}</p><div className="flex gap-2"><Button variant="outline" size="sm" disabled={loading || offset === 0} onClick={() => load(Math.max(0, offset - limit))}><ChevronLeft />上一页</Button><Button variant="outline" size="sm" disabled={loading || offset + limit >= total} onClick={() => load(offset + limit)}>下一页<ChevronRight /></Button></div></div>
      {archive && <div className="mt-5 rounded-xl border border-emerald-500/20 bg-emerald-500/5 p-4"><p className="text-sm text-emerald-800 dark:text-emerald-300">ZIP 已就绪，链接约 {Math.ceil(archive.expires_in / 60)} 分钟内有效。</p><Button asChild className="mt-3"><a href={safeDownloadUrl(archive.download_url)} download={archive.filename}><Download />下载 ZIP（{selected.size} 个文件）</a></Button></div>}
      <details className="mt-6 rounded-xl border bg-muted/20 p-4 text-sm"><summary className="cursor-pointer font-medium">下载说明与限制</summary><div className="mt-3 space-y-2 text-xs leading-5 text-muted-foreground"><p>仅显示可用的采集媒体、工作流文件、保留的转写音频和已结束的直播录像。</p><p>单次 ZIP 最多 {limits.max_files} 个文件 / {formatBytes(limits.max_bytes)}；当前页最多 {limit} 个。较大文件可单独下载。</p><p>保存位置由当前设备的浏览器决定，手机可在浏览器下载记录或文件应用中查看。</p></div></details>
    </>
  )
}
