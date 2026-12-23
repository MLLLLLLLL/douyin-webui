import { useEffect, useMemo, useRef, useState } from 'react'
import { Activity, AudioLines, ChevronRight, CirclePause, Download, History, LoaderCircle, MessageSquareText, Plus, Radio, RefreshCw, Settings2, Sparkles, Square, Trash2 } from 'lucide-react'
import { toast } from '@/lib/toast'
import { CheckControl, EmptyState, Field, SelectControl, StatusBadge, notifyError } from '@/components/common'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import { Input } from '@/components/ui/input'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { usePolling } from '@/hooks/use-polling'
import { api, downloadFile, readableError } from '@/lib/api'
import { extractFirstUrl, formatDateTime } from '@/lib/format'
import type { LiveLog, ModelOption, Monitor, PageKey, Watch } from '@/types'
import { LiveHistoryPanel } from './live-history-panel'
import { LiveInsightsPanel } from './live-insights-panel'

type Room = { key: string; kind: 'monitor' | 'watch'; id: string; data: Monitor | Watch; name: string; url: string; status: string; tone: 'active' | 'waiting' | 'error' | 'muted' }
type TranscriptRecord = { entry_id?: string; cursor?: string; timestamp?: string; text?: string; draft?: boolean }
type TranscriptData = { records?: TranscriptRecord[]; updates?: TranscriptRecord[]; status?: string; diag?: Record<string, unknown>; next_cursor?: string; next_update_cursor?: string }
const encodeModel = (item: ModelOption) => JSON.stringify([item.profile_id, item.model_id])
const decodeModel = (value: string) => { try { const item = JSON.parse(value); return { profileId: item[0] || '', modelId: item[1] || '' } } catch { return { profileId: '', modelId: '' } } }
const transcriptStatus: Record<string, string> = { idle: '就绪', capturing: '采集中', transcribing: '转写中', finalizing: '精转中', done: '已完成', error: '错误', not_found: '未找到' }
const logFilters = ['消息', '礼物', '进入', '点赞', '关注', '其他']

export function LivePage({ onNavigate }: { onNavigate: (page: PageKey) => void }) {
  const [monitors, setMonitors] = useState<Monitor[]>([])
  const [watches, setWatches] = useState<Watch[]>([])
  const [loadError, setLoadError] = useState<unknown>(null)
  const [selectedKey, setSelectedKey] = useState('')
  const [roomFilter, setRoomFilter] = useState('all')
  const [tab, setTab] = useState('transcript')
  const [setupOpen, setSetupOpen] = useState(false)
  const [manageOpen, setManageOpen] = useState(false)
  const [models, setModels] = useState<ModelOption[]>([])
  const [asrStatus, setAsrStatus] = useState<Record<string, unknown> | null>(null)
  const [form, setForm] = useState({ url: '', watch: false, privacy: false, chat: true, gift: true, viewer: false, product: false, record: false, transcribe: false, engine: 'auto', model: '', whisper: '', whisperFinal: '', sherpaStreaming: false })
  const [adding, setAdding] = useState(false)
  const [roomBusy, setRoomBusy] = useState(false)
  const [downloadDir, setDownloadDir] = useState('')
  const [logs, setLogs] = useState<LiveLog[]>([])
  const [olderLogs, setOlderLogs] = useState<LiveLog[]>([])
  const [paused, setPaused] = useState(false)
  const [pausedLogs, setPausedLogs] = useState<LiveLog[]>([])
  const [autoScroll, setAutoScroll] = useState(true)
  const [eventFilters, setEventFilters] = useState<Set<string>>(new Set(logFilters))
  const [nextLogBefore, setNextLogBefore] = useState<string | null>(null)
  const [hasOlderLogs, setHasOlderLogs] = useState(false)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [transcripts, setTranscripts] = useState<TranscriptRecord[]>([])
  const [transcriptState, setTranscriptState] = useState<TranscriptData>({})
  const transcriptCursor = useRef('')
  const transcriptUpdateCursor = useRef('')
  const logRef = useRef<HTMLDivElement>(null)
  const transcriptRef = useRef<HTMLDivElement>(null)
  const update = (key: keyof typeof form, value: string | boolean) => setForm(current => ({ ...current, [key]: value }))
  const rooms = useMemo<Room[]>(() => {
    const watchIds = new Set(monitors.map(item => String(item.watch_id || '')).filter(Boolean))
    const monitorIds = new Set(monitors.map(item => String(item.id)))
    const active: Room[] = monitors.map(item => ({ key: item.watch_id ? `watch:${item.watch_id}` : `monitor:${item.id}`, kind: 'monitor', id: String(item.id), data: item, name: item.room_name || item.room_url || '未知直播间', url: item.room_url || '', status: item.status === 'error' || item.chat_status === 'error' ? '连接异常' : '监听中', tone: item.status === 'error' || item.chat_status === 'error' ? 'error' : 'active' }))
    const waiting: Room[] = watches.filter(item => !watchIds.has(String(item.id)) && !monitorIds.has(String(item.monitor_id || ''))).map(item => ({ key: `watch:${item.id}`, kind: 'watch', id: String(item.id), data: item, name: item.room_name || item.room_url || '未知直播间', url: item.room_url || '', status: ({ waiting: '等待开播', starting: '启动中', running: '连接中', closing: '收尾中', error: '守候异常', paused: '已暂停' } as Record<string, string>)[item.status || ''] || (item.enabled ? '等待开播' : '已暂停'), tone: item.status === 'error' ? 'error' : item.enabled && item.status !== 'closing' ? 'waiting' : 'muted' }))
    return [...active, ...waiting]
  }, [monitors, watches])
  const visibleRooms = rooms.filter(room => roomFilter === 'all' || (roomFilter === 'active' ? room.kind === 'monitor' : room.kind === 'watch' && room.tone === 'waiting'))
  const selectedRoom = rooms.find(room => room.key === selectedKey) || null
  const activeMonitor = selectedRoom?.kind === 'monitor' ? selectedRoom.data as Monitor : null
  const activeWatch = selectedRoom?.kind === 'watch' ? selectedRoom.data as Watch : null
  const monitorId = activeMonitor?.id || ''
  const refresh = async () => {
    const [monitorResult, watchResult] = await Promise.allSettled([api<Monitor[]>('/api/live/monitors', { silentAuth: true }), api<{ items?: Watch[]; last_error?: string }>('/api/live/watches', { silentAuth: true })])
    const nextMonitors = monitorResult.status === 'fulfilled' && Array.isArray(monitorResult.value.data) ? monitorResult.value.data : []
    const nextWatches = watchResult.status === 'fulfilled' ? watchResult.value.data.items || [] : []
    setMonitors(nextMonitors); setWatches(nextWatches)
    if (monitorResult.status === 'rejected') setLoadError(monitorResult.reason); else setLoadError(null)
    const nextKeys = [...nextMonitors.map(item => item.watch_id ? `watch:${item.watch_id}` : `monitor:${item.id}`), ...nextWatches.filter(item => !nextMonitors.some(monitor => String(monitor.watch_id || '') === String(item.id) || String(monitor.id) === String(item.monitor_id || ''))).map(item => `watch:${item.id}`)]
    setSelectedKey(current => nextKeys.includes(current) ? current : nextKeys[0] || '')
  }
  usePolling(refresh, 3000)
  useEffect(() => {
    if (!setupOpen) return
    void api<{ items?: ModelOption[] }>('/api/settings/model-options?capability=live_transcribe_cloud', { silentAuth: true }).then(response => { const items = response.data.items || []; setModels(items); if (items.length === 1) setForm(current => ({ ...current, model: current.model || encodeModel(items[0]) })) }).catch(error => notifyError('模型目录加载失败', error))
    void api<Record<string, unknown>>('/api/asr/status', { silentAuth: true }).then(response => setAsrStatus(response.data)).catch(() => {})
  }, [setupOpen])
  useEffect(() => {
    if (!manageOpen) return
    void api<{ download_dir?: string }>('/api/settings/download-dir').then(response => setDownloadDir(response.data.download_dir || '')).catch(() => {})
  }, [manageOpen])
  const pickDownloadDir = async () => {
    try {
      const desktop = (window as unknown as { desktop?: { selectFolder?: () => Promise<string> } }).desktop
      if (desktop?.selectFolder) {
        const chosen = await desktop.selectFolder()
        if (!chosen) return
        const response = await api<{ download_dir?: string }>('/api/settings/download-dir', { method: 'POST', body: JSON.stringify({ download_dir: chosen }) })
        setDownloadDir(response.data.download_dir || chosen)
      } else {
        if (!['localhost', '127.0.0.1', '::1', '[::1]'].includes(window.location.hostname)) {
          toast.info('这是服务器存储位置，保存到当前设备请使用「设备下载」')
          return
        }
        const response = await api<{ download_dir?: string; cancelled?: boolean }>('/api/settings/pick-download-dir', { method: 'POST' })
        if (response.data.cancelled) return
        setDownloadDir(response.data.download_dir || '')
      }
      toast.success('服务器存储位置已更新')
    } catch (error) { notifyError('更改存储位置失败', error) }
  }
  useEffect(() => {
    setLogs([]); setOlderLogs([]); setPaused(false); setPausedLogs([]); setNextLogBefore(null); setHasOlderLogs(false)
    setTranscripts([]); setTranscriptState({}); transcriptCursor.current = ''; transcriptUpdateCursor.current = ''
  }, [selectedKey])
  const fetchLogs = async () => {
    if (!monitorId) return
    try { const params = new URLSearchParams({ limit: '300', monitor_id: monitorId }); const response = await api<{ logs?: LiveLog[]; next_before?: string; has_more?: boolean }>(`/api/live/logs?${params}`, { silentAuth: true }); setLogs(response.data.logs || []); if (!olderLogs.length) { setNextLogBefore(response.data.next_before || null); setHasOlderLogs(Boolean(response.data.has_more)) } } catch { /* polling retries on the next tick */ }
  }
  usePolling(fetchLogs, 1500, tab === 'chat' && Boolean(monitorId))
  const fetchTranscript = async () => {
    if (!monitorId || !activeMonitor?.enable_transcribe) return
    try {
      const params = new URLSearchParams()
      if (transcriptCursor.current) params.set('cursor', transcriptCursor.current); else params.set('after', '0')
      params.set('update_cursor', transcriptUpdateCursor.current)
      const response = await api<TranscriptData>(`/api/live/transcript/${encodeURIComponent(monitorId)}?${params}`, { silentAuth: true })
      const data = response.data || {}
      setTranscriptState(data)
      const incoming = [...(data.records || []), ...(data.updates || [])]
      if (incoming.length) setTranscripts(current => { const map = new Map(current.map(item => [item.entry_id || item.cursor || `${item.timestamp}|${item.text}`, item])); incoming.forEach(item => { const key = item.entry_id || item.cursor || `${item.timestamp}|${item.text}`; map.set(key, item) }); return [...map.values()].slice(-200) })
      if (data.next_cursor) transcriptCursor.current = data.next_cursor
      if (data.next_update_cursor) transcriptUpdateCursor.current = data.next_update_cursor
    } catch { /* transient errors are shown by the monitor status */ }
  }
  usePolling(fetchTranscript, 2000, tab === 'transcript' && Boolean(monitorId && activeMonitor?.enable_transcribe))
  useEffect(() => { if (autoScroll && logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight }, [logs, paused, autoScroll])
  useEffect(() => { if (autoScroll && transcriptRef.current) transcriptRef.current.scrollTop = transcriptRef.current.scrollHeight }, [transcripts, autoScroll])
  const createRoom = async () => {
    const url = form.url.trim()
    if (!url) return void toast.error('请输入直播间链接或房间号')
    if (!form.watch && !(form.chat || form.gift || form.viewer || form.product || form.record || form.transcribe)) return void toast.error('请至少选择一项采集内容')
    const selected = decodeModel(form.model)
    if ((form.watch || (form.transcribe && form.engine === 'cloud')) && (!selected.profileId || !selected.modelId)) return void toast.error(form.watch ? '请先配置并选择直播云端转写模型' : '请选择云端转写模型')
    setAdding(true)
    try {
      const response = await api<{ id?: string; monitor_id?: string }>(form.watch ? '/api/live/watches' : '/api/live/add', { method: 'POST', body: JSON.stringify({ room_url: url, enable_chat: form.watch || form.chat, enable_gift: form.gift, enable_viewer: form.viewer, enable_product: form.product, enable_record: form.watch ? false : form.record, enable_transcribe: form.watch || form.transcribe, privacy_mask: form.privacy, asr_engine: form.watch ? 'cloud' : form.engine, api_profile_id: selected.profileId || null, api_model_id: selected.modelId || null, sherpa_streaming: form.watch ? false : form.sherpaStreaming, speaker_mode: 'all', whisper_model: form.whisper, whisper_model_final: form.whisperFinal, ...(form.watch ? { interval_seconds: 60 } : {}) }) })
      const createdId = form.watch ? response.data.id : response.data.monitor_id
      if (createdId) setSelectedKey(`${form.watch ? 'watch' : 'monitor'}:${createdId}`)
      setForm(current => ({ ...current, url: '' })); setSetupOpen(false); toast.success(form.watch ? '长期守候已添加，服务器将自动检测开播' : '直播间已添加'); await refresh()
    } catch (error) { notifyError('添加失败', error) } finally { setAdding(false) }
  }
  const stopRoom = async () => {
    if (!selectedRoom || roomBusy) return
    const monitor = selectedRoom.kind === 'monitor' ? selectedRoom.data as Monitor : null
    const watch = selectedRoom.kind === 'watch' ? selectedRoom.data as Watch : null
    const action = monitor ? 'remove' : watch?.enabled ? 'pause' : 'resume'
    const message = monitor ? (monitor.watch_id ? '暂停对应守候并结束当前场次？已采集的弹幕和文稿会保留。' : '确定停止该直播监听？') : action === 'pause' ? '暂停长期守候并结束当前场次？已保存结果会保留。' : ''
    if (message && !window.confirm(message)) return
    setRoomBusy(true)
    try {
      if (monitor) await api(`/api/live/remove/${encodeURIComponent(monitor.id)}`, { method: 'DELETE' })
      else if (watch) await api(`/api/live/watches/${encodeURIComponent(watch.id)}/${action}`, { method: 'POST' })
      toast.success(monitor ? '监听已停止' : action === 'pause' ? '守候已暂停' : '守候已恢复'); await refresh()
    } catch (error) { notifyError('操作失败', error) } finally { setRoomBusy(false) }
  }
  const watchAction = async (watch: Watch, action: 'pause' | 'resume' | 'delete') => {
    if (action !== 'resume' && !window.confirm(action === 'delete' ? '删除长期守候并结束当前场次？已保存的弹幕和文稿会保留。' : '暂停长期守候并结束当前场次？')) return
    try { await api(`/api/live/watches/${encodeURIComponent(watch.id)}${action === 'delete' ? '' : `/${action}`}`, { method: action === 'delete' ? 'DELETE' : 'POST' }); toast.success('守候状态已更新'); await refresh() } catch (error) { notifyError('守候操作失败', error) }
  }
  const toggleStreaming = async () => {
    if (!activeMonitor) return
    try { await api(`/api/live/transcript/${encodeURIComponent(activeMonitor.id)}/streaming-mode?enabled=${!activeMonitor.sherpa_streaming}`, { method: 'PATCH' }); toast.success(activeMonitor.sherpa_streaming ? '流式粗转已关闭' : '流式粗转已开启'); await refresh() } catch (error) { notifyError('流式开关切换失败', error) }
  }
  const exportTranscript = async (format: string) => { if (!monitorId) return; try { await downloadFile(`/api/live/transcript/${encodeURIComponent(monitorId)}/export?format=${format}`, `实时文稿_${monitorId}.${format}`) } catch (error) { notifyError('实时文稿导出失败', error) } }
  const exportLogs = async () => { if (!monitorId) return; try { await downloadFile('/api/live/logs/export', 'live_monitor_logs.csv', { method: 'POST', body: JSON.stringify({ monitor_id: monitorId }) }); toast.success('日志已导出') } catch (error) { notifyError('日志导出失败', error) } }
  const loadOlder = async () => {
    if (!nextLogBefore || !monitorId || loadingOlder) return
    setLoadingOlder(true)
    try { const params = new URLSearchParams({ limit: '300', before: nextLogBefore, monitor_id: monitorId }); const response = await api<{ logs?: LiveLog[]; next_before?: string; has_more?: boolean }>(`/api/live/logs?${params}`); setOlderLogs(current => [...(response.data.logs || []), ...current]); setNextLogBefore(response.data.next_before || null); setHasOlderLogs(Boolean(response.data.has_more)) } catch (error) { notifyError('加载历史日志失败', error) } finally { setLoadingOlder(false) }
  }
  const combinedLogs = useMemo(() => { const map = new Map<string, LiveLog>(); [...olderLogs, ...logs].forEach(item => map.set(item.cursor || `${item.timestamp}|${item.monitor_id}|${item.line}`, item)); return [...map.values()] }, [olderLogs, logs])
  const shownLogs = (paused ? pausedLogs : combinedLogs).filter(item => item.message_action !== '语音' && eventFilters.has(logFilters.includes(item.message_action || '') ? item.message_action || '其他' : '其他'))
  const diag = transcriptState.diag || {}
  const roomCount = (filter: string) => filter === 'all' ? rooms.length : filter === 'active' ? rooms.filter(room => room.kind === 'monitor').length : rooms.filter(room => room.kind === 'watch' && room.tone === 'waiting').length
  return <div className="grid min-h-[calc(100vh-64px)] bg-muted/10 lg:grid-cols-[280px_1fr]">
    <aside className="flex max-h-[380px] flex-col border-b bg-card lg:max-h-[calc(100vh-64px)] lg:border-r lg:border-b-0">
      <div className="flex items-center justify-between p-4 pb-3"><div><h1 className="font-semibold">直播间</h1><p className="mt-0.5 text-xs text-muted-foreground">{monitors.length} 个监听 · {watches.length} 个守候</p></div><Button size="sm" onClick={() => setSetupOpen(true)}><Plus />添加</Button></div>
      <div className="flex gap-1 px-3 pb-3">{[['all', '全部'], ['active', '监听中'], ['waiting', '等待开播']].map(([value, label]) => <button key={value} type="button" onClick={() => setRoomFilter(value)} className={`flex-1 rounded-lg px-2 py-1.5 text-xs ${roomFilter === value ? 'bg-primary/8 font-medium text-primary' : 'text-muted-foreground hover:bg-muted'}`}>{label} {roomCount(value)}</button>)}</div>
      <div className="flex-1 space-y-1 overflow-y-auto px-3 pb-3 scrollbar-thin">{visibleRooms.length ? visibleRooms.map(room => <button key={room.key} type="button" onClick={() => { setSelectedKey(room.key); setTab('transcript') }} className={`w-full rounded-xl border p-3 text-left transition-colors ${selectedKey === room.key ? 'border-primary/30 bg-primary/5' : 'border-transparent hover:bg-muted/60'}`}><div className="flex items-center gap-2"><div className={`grid size-8 shrink-0 place-items-center rounded-lg text-xs font-semibold ${room.tone === 'active' ? 'bg-emerald-500/10 text-emerald-600' : 'bg-muted text-muted-foreground'}`}>{Array.from(room.name)[0]}</div><div className="min-w-0 flex-1"><p className="truncate text-sm font-medium">{room.name}</p><p className="mt-0.5 truncate text-[11px] text-muted-foreground">{room.url || '长期守候'}</p></div></div><div className="mt-2 flex items-center gap-1.5 pl-10 text-[11px] text-muted-foreground"><span className={`size-1.5 rounded-full ${room.tone === 'active' ? 'live-dot bg-emerald-500' : room.tone === 'error' ? 'bg-red-500' : 'bg-amber-500'}`} />{room.status}</div></button>) : <div className="px-4 py-10 text-center"><Radio className="mx-auto mb-3 size-6 text-muted-foreground" /><p className="text-sm font-medium">{rooms.length ? '暂无符合条件的直播间' : '还没有直播间'}</p><p className="mt-1 text-xs leading-5 text-muted-foreground">{rooms.length ? '切换筛选查看其他直播间。' : '添加直播间，开始监听或长期守候。'}</p></div>}</div>
      {rooms.length > 0 && <div className="border-t p-3"><Button variant="ghost" className="w-full justify-between" onClick={() => setManageOpen(true)}>管理直播间与守候<ChevronRight /></Button></div>}
    </aside>
    <section className="flex min-w-0 flex-col lg:h-[calc(100vh-64px)]">
      <header className="flex flex-wrap items-center gap-3 border-b bg-card px-4 py-4 sm:px-6"><div className="min-w-0 flex-1"><div className="flex items-center gap-2"><h2 className="truncate text-lg font-semibold">{selectedRoom?.name || '从一个直播间开始'}</h2>{activeMonitor && <Badge variant="secondary" className="bg-emerald-500/10 text-emerald-700"><span className="live-dot mr-1.5 size-1.5 rounded-full bg-emerald-500" />监听中</Badge>}</div><p className="mt-1 truncate text-xs text-muted-foreground">{selectedRoom ? selectedRoom.url || '长期守候' : '添加直播间后，在这里查看弹幕与实时文稿'}</p></div>{selectedRoom && <><Button variant="outline" size="sm" onClick={() => setManageOpen(true)}><Settings2 />监听详情</Button><Button variant={activeMonitor ? 'destructive' : 'outline'} size="sm" disabled={roomBusy} onClick={stopRoom}>{activeMonitor ? <Square /> : activeWatch?.enabled ? <CirclePause /> : <RefreshCw />}{roomBusy ? '处理中…' : activeMonitor ? activeMonitor.watch_id ? '暂停并结束' : '结束本次' : activeWatch?.enabled ? '暂停守候' : '恢复守候'}</Button></>}</header>
      <div className="flex flex-wrap items-center justify-between gap-3 border-b bg-card px-4 sm:px-6"><Tabs value={tab} onValueChange={setTab}><TabsList className="h-11 rounded-none border-0 bg-transparent p-0"><TabsTrigger value="transcript"><AudioLines />实时文稿</TabsTrigger><TabsTrigger value="chat"><MessageSquareText />弹幕与日志</TabsTrigger><TabsTrigger value="insights"><Sparkles />本场洞察</TabsTrigger><TabsTrigger value="history"><History />历史场次</TabsTrigger></TabsList></Tabs>{tab === 'transcript' && activeMonitor?.enable_transcribe && <div className="flex items-center gap-2 py-2"><CheckControl checked={autoScroll} onCheckedChange={setAutoScroll} label="自动跟随" /><DropdownMenu><DropdownMenuTrigger asChild><Button variant="outline" size="sm"><Download />导出文稿</Button></DropdownMenuTrigger><DropdownMenuContent>{['txt', 'md', 'csv'].map(format => <DropdownMenuItem key={format} onClick={() => exportTranscript(format)}>导出 {format.toUpperCase()}</DropdownMenuItem>)}</DropdownMenuContent></DropdownMenu></div>}</div>
      <div className="min-h-[600px] flex-1 overflow-y-auto scrollbar-thin lg:min-h-0">
        {tab === 'transcript' && (!selectedRoom ? <EmptyState title="从一个直播间开始" description="添加后，在这里查看弹幕、监听状态与实时文稿。" action={<Button onClick={() => setSetupOpen(true)}><Plus />添加直播间</Button>} className="m-6 min-h-80" /> : activeWatch ? <EmptyState title={activeWatch.enabled ? '正在等待下一次开播' : '长期守候已暂停'} description={activeWatch.enabled ? '开播后会自动采集弹幕与语音，结束后保存场次结果。' : '恢复守候后，服务器将继续检测开播。'} className="m-6 min-h-80" /> : !activeMonitor?.enable_transcribe ? <EmptyState title="这个直播间未开启语音转写" description="可在「弹幕与日志」查看监听内容。新建监听时可选择语音转写。" className="m-6 min-h-80" /> : <div className="flex h-full min-h-[600px] flex-col"><div className="flex flex-wrap items-center gap-2 border-b bg-card px-4 py-3"><StatusBadge status={transcriptState.status || activeMonitor.transcribe_status} label={transcriptStatus[transcriptState.status || ''] || transcriptStatus[activeMonitor.transcribe_status || ''] || '等待数据'} /><span className="text-xs text-muted-foreground">文稿随识别进度持续保存</span>{(activeMonitor.asr_engine === 'sherpa' || activeMonitor.asr_mode === 'sherpa') && <Button variant="outline" size="sm" onClick={toggleStreaming}>流式粗转：{activeMonitor.sherpa_streaming ? '开' : '关'}</Button>}</div>{Boolean(diag.last_error || diag.incomplete) && <Alert variant={diag.last_error ? 'destructive' : 'default'} className="m-4 mb-0"><Activity /><AlertTitle>{diag.last_error ? '语音转写链路异常' : '本场转写存在缺失'}</AlertTitle><AlertDescription>{String(diag.last_error || '部分音频分片未完成，请查看监听详情。')} {diag.successful_chunks != null && `成功 ${diag.successful_chunks} 片 · 静音 ${diag.silent_chunks || 0} 片 · 失败 ${diag.failed_chunks || 0} 片 · 丢弃 ${diag.dropped_chunks || 0} 片`}</AlertDescription></Alert>}<div ref={transcriptRef} className="flex-1 overflow-y-auto p-4 sm:p-6 scrollbar-thin">{transcripts.length ? <div className="mx-auto max-w-4xl space-y-4">{transcripts.map((record, index) => <div key={record.entry_id || record.cursor || index} className="flex gap-4 rounded-xl bg-card p-4"><time className="shrink-0 font-mono text-xs leading-6 text-muted-foreground">{record.timestamp && record.timestamp.length >= 19 ? record.timestamp.slice(11, 19) : record.timestamp || '—'}</time><p className={`flex-1 text-sm leading-6 ${record.draft ? 'text-muted-foreground' : ''}`}>{record.text}{record.draft && <Badge variant="outline" className="ml-2">草稿</Badge>}</p></div>)}</div> : <EmptyState title="暂无转写数据" description="开启语音转写后，这里会实时显示识别结果。" className="min-h-72 border-0 bg-transparent" />}</div></div>)}
        {tab === 'chat' && (!activeMonitor ? <EmptyState title="选择正在监听的直播间后查看日志" className="m-6 min-h-80" /> : <div className="flex min-h-[600px] flex-col p-4 sm:p-6"><div className="mb-3 flex flex-wrap items-center gap-2"><Button variant="outline" size="sm" onClick={() => { if (!paused) setPausedLogs(combinedLogs); setPaused(!paused) }}>{paused ? <RefreshCw /> : <CirclePause />}{paused ? '恢复更新' : '暂停更新'}</Button><CheckControl checked={autoScroll} onCheckedChange={setAutoScroll} label="自动跟随" /><Button variant="outline" size="sm" onClick={exportLogs}><Download />导出日志</Button><span className="ml-auto text-xs text-muted-foreground">{paused ? '显示已暂停 · 后台持续采集' : `实时更新 · 显示 ${shownLogs.length} 条`}</span></div><div className="mb-3 flex flex-wrap gap-1"><button type="button" className={`rounded-md px-2.5 py-1 text-xs ${eventFilters.size === logFilters.length ? 'bg-primary/10 text-primary' : 'bg-muted text-muted-foreground'}`} onClick={() => setEventFilters(new Set(logFilters))}>全部</button>{logFilters.map(filter => <button key={filter} type="button" className={`rounded-md px-2.5 py-1 text-xs ${eventFilters.has(filter) ? 'bg-primary/10 text-primary' : 'bg-muted text-muted-foreground'}`} onClick={() => setEventFilters(current => { const next = new Set(current); if (next.has(filter)) next.delete(filter); else next.add(filter); return next })}>{filter}</button>)}</div>{hasOlderLogs && <Button variant="ghost" size="sm" disabled={loadingOlder} onClick={loadOlder} className="mb-2 self-start">{loadingOlder ? '正在加载…' : '加载更早日志'}</Button>}<div ref={logRef} className="log-view min-h-96 flex-1 overflow-y-auto rounded-xl border bg-[#111a1c] p-4 text-slate-300 scrollbar-thin">{shownLogs.length ? shownLogs.map((log, index) => <div key={log.cursor || index} className="border-b border-white/5 py-1.5 last:border-0"><span className="text-emerald-400">[{log.room_name || log.monitor_id}]</span> {log.message_time && <span className="text-slate-500">[{log.message_time}]</span>} {log.message_action && <span className="text-cyan-400">[{log.message_action}]</span>} <span>{log.message_content || log.line}</span></div>) : <p className="py-16 text-center text-slate-500">暂无监听日志，连接成功后这里会实时显示内容。</p>}</div></div>)}
        {tab === 'insights' && <LiveInsightsPanel monitorId={monitorId} />}
        {tab === 'history' && <LiveHistoryPanel initialMonitorId={monitorId} />}
      </div>
      <footer className="flex items-center justify-between border-t bg-card px-4 py-2 text-[11px] text-muted-foreground sm:px-6"><span>{activeMonitor?.asr_diag?.incomplete ? '文稿存在缺失，请查看诊断信息' : selectedRoom ? selectedRoom.status : '等待开始监听'}</span><time>{new Intl.DateTimeFormat('zh-CN', { month: 'long', day: 'numeric', weekday: 'long' }).format(new Date())}</time></footer>
    </section>
    <Dialog open={setupOpen} onOpenChange={setSetupOpen}><DialogContent className="max-h-[90vh] overflow-y-auto overflow-x-hidden sm:max-w-2xl"><DialogHeader><DialogTitle>{form.watch ? '添加长期守候' : '添加直播间'}</DialogTitle><DialogDescription>{form.watch ? '只需直播间和云端模型，弹幕与语音转写已自动选好' : '填写链接，再选择需要采集的内容'}</DialogDescription></DialogHeader><div className="space-y-5"><Field label="直播间链接 / 房间号"><Input value={form.url} onChange={event => update('url', event.target.value)} onPaste={event => { const url = extractFirstUrl(event.clipboardData.getData('text')); if (url) { event.preventDefault(); update('url', url) } }} onKeyDown={event => { if (event.key === 'Enter') void createRoom() }} placeholder="https://live.douyin.com/xxxxx 或 房间号" autoFocus /></Field><CheckControl checked={form.watch} onCheckedChange={value => setForm(current => ({ ...current, watch: value, chat: value ? true : current.chat, transcribe: value ? true : current.transcribe, engine: value ? 'cloud' : current.engine, record: value ? false : current.record }))} label="长期守候（每 60 秒检测）" />{form.watch && <p className="rounded-lg bg-primary/5 p-3 text-xs leading-5 text-muted-foreground">开播后同时采集弹幕和云端语音转写，只保存弹幕和文稿。关闭浏览器后仍在服务器运行，需使用「暂停并结束」停止。</p>}{!form.watch && <Field label="采集内容"><div className="grid grid-cols-2 gap-3 rounded-xl border p-4 sm:grid-cols-3">{([['chat', '弹幕'], ['gift', '礼物'], ['viewer', '观看人数'], ['product', '商品'], ['record', '录制'], ['transcribe', '语音转写']] as const).map(([key, label]) => <CheckControl key={key} checked={form[key]} onCheckedChange={value => update(key, value)} label={label} />)}</div></Field>}{(form.watch || form.transcribe) && <div className="space-y-4 rounded-xl bg-muted/35 p-4"><div className="grid gap-4 sm:grid-cols-2">{!form.watch && <Field label="转写引擎"><SelectControl value={form.engine} onValueChange={value => update('engine', value)}><option value="auto">自动选择</option><option value="sherpa">本地中文（sherpa）</option><option value="local">本地 Whisper</option><option value="cloud">云端转写</option></SelectControl></Field>}<Field label="云端转写 API 模型"><SelectControl value={form.model} onValueChange={value => update('model', value)}><option value="">请选择直播转写模型</option>{models.map(item => <option key={encodeModel(item)} value={encodeModel(item)}>{item.label}</option>)}</SelectControl></Field></div>{(form.watch || form.engine === 'cloud') && !models.length && <Alert><Settings2 /><AlertTitle>没有可用的云端转写模型</AlertTitle><AlertDescription><Button variant="link" onClick={() => { setSetupOpen(false); onNavigate('settings') }}>前往设置添加 API</Button></AlertDescription></Alert>}{!form.watch && form.engine === 'local' && <div className="grid gap-4 sm:grid-cols-2"><Field label="粗转模型"><SelectControl value={form.whisper} onValueChange={value => update('whisper', value)}><option value="">默认</option>{['tiny', 'base', 'small', 'medium', 'large-v3', 'large-v3-turbo'].map(model => <option key={model} value={model}>{model}</option>)}</SelectControl></Field><Field label="精转模型"><SelectControl value={form.whisperFinal} onValueChange={value => update('whisperFinal', value)}><option value="">默认</option>{['tiny', 'base', 'small', 'medium', 'large-v3', 'large-v3-turbo'].map(model => <option key={model} value={model}>{model}</option>)}</SelectControl></Field></div>}{!form.watch && form.engine === 'sherpa' && <CheckControl checked={form.sherpaStreaming} onCheckedChange={value => update('sherpaStreaming', value)} label="流式粗转（停顿后几秒内出句）" />}{asrStatus && <p className="text-xs text-muted-foreground">识别环境：{String(asrStatus.recommended_mode || '自动')}{asrStatus.cuda_available ? ' · CUDA 可用' : ''}</p>}</div>}<CheckControl checked={form.privacy} onCheckedChange={value => update('privacy', value)} label="隐私脱敏（观众昵称打码后保存）" /></div><DialogFooter><Button variant="outline" onClick={() => setSetupOpen(false)}>取消</Button><Button disabled={adding || ((form.watch || (form.transcribe && form.engine === 'cloud')) && !decodeModel(form.model).profileId)} onClick={createRoom}>{adding ? <LoaderCircle className="animate-spin" /> : form.watch ? <Radio /> : <Plus />}{adding ? '添加中…' : form.watch ? '添加长期守候' : '开始监听'}</Button></DialogFooter></DialogContent></Dialog>
    <Dialog open={manageOpen} onOpenChange={setManageOpen}><DialogContent className="max-h-[90vh] overflow-y-auto overflow-x-hidden sm:max-w-4xl"><DialogHeader><DialogTitle>监听详情与管理</DialogTitle><DialogDescription>查看监听状态、守候与场次操作</DialogDescription></DialogHeader><div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border p-3 text-xs"><span className="min-w-0 break-all text-muted-foreground">服务器存储：<span className="text-foreground">{downloadDir || '默认目录'}</span></span><Button variant="outline" size="sm" onClick={pickDownloadDir}>更改目录</Button></div>{selectedRoom && <div className="rounded-xl bg-muted/40 p-4 text-sm"><p className="font-medium">{selectedRoom.name}</p><p className="mt-1 break-all text-xs text-muted-foreground">{selectedRoom.url}</p><p className="mt-2 text-xs">{selectedRoom.status}{activeMonitor && ` · 运行 ${activeMonitor.uptime || '—'} · 转写引擎 ${activeMonitor.enable_transcribe ? activeMonitor.asr_engine || '自动' : '未开启'}`}</p></div>}<div className="space-y-3"><div className="flex items-center justify-between"><h3 className="text-sm font-medium">长期守候（{watches.length}）</h3><Button variant="outline" size="sm" onClick={() => { void downloadFile('/api/live/export', 'live_monitors_export.csv').catch(error => notifyError('导出失败', error)) }}><Download />导出监听摘要</Button></div>{watches.length ? watches.map(watch => <div key={watch.id} className="flex flex-col gap-3 rounded-xl border p-4 sm:flex-row sm:items-center"><div className="min-w-0 flex-1"><div className="flex items-center gap-2"><p className="truncate text-sm font-medium">{watch.room_name || watch.room_url}</p><StatusBadge status={watch.status} /></div><p className="mt-1 text-xs text-muted-foreground">每 {watch.interval_seconds || 60} 秒检测 · 最近 {watch.last_checked_at ? formatDateTime(Number(watch.last_checked_at) * 1000) : '—'}</p>{watch.last_error && <p className="mt-2 text-xs text-destructive">{watch.last_error}</p>}</div><div className="flex gap-2"><Button variant="outline" size="sm" onClick={() => watchAction(watch, watch.enabled ? 'pause' : 'resume')}>{watch.enabled ? '暂停并结束' : '恢复守候'}</Button><Button variant="destructive" size="icon-sm" aria-label="删除守候" onClick={() => watchAction(watch, 'delete')}><Trash2 /></Button></div></div>) : <EmptyState title="暂无长期守候" className="min-h-24" />}</div><div><h3 className="mb-3 text-sm font-medium">监听中的直播间（{monitors.length}）</h3>{monitors.length ? monitors.map(monitor => <div key={monitor.id} className="mb-2 flex items-center gap-3 rounded-xl border p-3"><div className="min-w-0 flex-1"><p className="truncate text-sm font-medium">{monitor.room_name || monitor.room_url}</p><p className="mt-1 text-xs text-muted-foreground">{monitor.uptime || '—'} · 弹幕 {monitor.chat_status || '等待连接'} · 语音 {monitor.enable_transcribe ? monitor.transcribe_status || '就绪' : '未开启'}</p></div><Button variant="ghost" size="sm" onClick={() => { const key = monitor.watch_id ? `watch:${monitor.watch_id}` : `monitor:${monitor.id}`; setSelectedKey(key); setManageOpen(false); setTab('chat') }}>查看日志</Button></div>) : <EmptyState title="暂无监听中的直播间" className="min-h-24" />}</div></DialogContent></Dialog>
    {loadError != null && <div className="fixed right-4 bottom-4 z-40 max-w-sm rounded-lg border border-destructive/30 bg-popover p-3 text-xs text-destructive shadow-lg">直播间状态刷新失败：{readableError(loadError)}<Button variant="link" size="sm" onClick={refresh}>重试</Button></div>}
  </div>
}
