import { useEffect, useRef, useState } from 'react'
import { AudioLines, ChevronLeft, ChevronRight, Download, FileAudio, FileUp, FolderOpen, LoaderCircle, Plus, Settings2, Trash2, XCircle } from 'lucide-react'
import { toast } from '@/lib/toast'
import { CheckControl, EmptyState, ErrorState, Field, PageHeader, RefreshButton, SelectControl, StatusBadge, notifyError } from '@/components/common'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Progress } from '@/components/ui/progress'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { usePolling } from '@/hooks/use-polling'
import { api, downloadFile } from '@/lib/api'
import { extractFirstUrl, formatBytes, formatClock, formatDateTime, statusLabels } from '@/lib/format'
import type { ModelOption, PageKey } from '@/types'

type SourceType = 'single_work' | 'user_home' | 'local_transcribe' | 'local_extract'
type Capabilities = { ffmpeg_available?: boolean; ffprobe_available?: boolean; media_upload_enabled?: boolean; recommended_engine?: string; engines?: Record<string, { ready?: boolean; reason?: string }> }
type Preset = { preset_id: string; name?: string; description?: string; installed?: boolean; enabled?: boolean; key_configured?: boolean; profile_id?: string; model_id?: string; label?: string; pricing_hint?: string }
type Task = { task_id: string; status: string; progress?: number; stage_progress?: number; source?: { display_name?: string; path?: string; ref?: string; type?: string }; action?: string; resolved_engine?: string; requested_engine?: string; created_at?: string; finished_at?: string; media_duration_sec?: number; media_size_bytes?: number; audio_size_bytes?: number; records_count?: number; whisper_model?: string; exports?: unknown[]; error?: { code?: string; message?: string } }
type Workflow = { workflow_id: string; status: string; current_stage?: string; progress?: number; source?: { type?: string; url?: string }; source_type?: string; source_url?: string; download_dir_display?: string; engine?: string; requested_engine?: string; model_snapshot?: { engine?: string; model_display_name?: string }; stats?: Record<string, number>; created_at?: string; finished_at?: string; error?: { code?: string; message?: string } }
type WorkflowItem = { item_id?: string; aweme_id?: string; title?: string; status?: string; child_task_id?: string; child_status?: string; size_bytes?: number; duration_sec?: number; error_code?: string; error_message?: string }
type TranscriptRecord = { index?: number; start_sec?: number; end_sec?: number; text?: string }

const engineLabels: Record<string, string> = { auto: '自动选择', sherpa: '本地 sherpa', whisper: '本地 Whisper', qwen_audio_flash: '云端 qwen-audio', mimo_asr: '云端 MiMo-ASR' }
const terminalTasks = ['done', 'failed', 'cancelled', 'interrupted']
const terminalWorkflows = ['done', 'partial_failed', 'failed', 'cancelled']
const mediaExtensions = ['.mp4', '.mkv', '.webm', '.mov', '.flv', '.m4v', '.ts', '.mp3', '.wav', '.aac', '.flac', '.ogg', '.opus', '.m4a', '.wma', '.amr']
const encodeModel = (item: ModelOption) => JSON.stringify([item.profile_id, item.model_id])
const decodeModel = (value: string) => { try { const parsed = JSON.parse(value); return { profileId: parsed[0] || '', modelId: parsed[1] || '' } } catch { return { profileId: '', modelId: '' } } }
const taskName = (task?: Task | null) => {
  const source = task?.source || {}
  if (source.display_name) return source.display_name
  if (source.path) return source.path.split(/[\\/]/).pop() || source.path
  return source.ref || task?.task_id || '—'
}
const workflowSource = (workflow?: Workflow | null) => {
  const source = workflow?.source || { type: workflow?.source_type, url: workflow?.source_url }
  if (!source.url) return source.type === 'user_home' ? '主页采集' : '单个作品'
  try { return new URL(source.url).pathname.split('/').filter(Boolean).pop() || source.url } catch { return source.url }
}
const percent = (value?: number) => Math.max(0, Math.min(100, Math.round((Number(value) || 0) * 100)))

export function TranscribePage({ onNavigate }: { onNavigate: (page: PageKey) => void }) {
  const [source, setSource] = useState<SourceType>('single_work')
  const [caps, setCaps] = useState<Capabilities | null>(null)
  const [capError, setCapError] = useState<unknown>(null)
  const [models, setModels] = useState<ModelOption[]>([])
  const [mimo, setMimo] = useState<Preset | null>(null)
  const [tasks, setTasks] = useState<Task[]>([])
  const [taskTotal, setTaskTotal] = useState(0)
  const [taskOffset, setTaskOffset] = useState(0)
  const [workflows, setWorkflows] = useState<Workflow[]>([])
  const [workflowTotal, setWorkflowTotal] = useState(0)
  const [workflowOffset, setWorkflowOffset] = useState(0)
  const [listError, setListError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const [importing, setImporting] = useState(false)
  const fileRef = useRef<HTMLInputElement>(null)
  const [form, setForm] = useState({ url: '', userUrl: '', maxVideos: '20', quality: 'auto', failure: 'continue', directory: '', engine: 'auto', model: '', whisper: '', retainAudio: false, cloudConsent: false, maxCloudFiles: '0', costRate: '0', maxCost: '', path: '', localEngine: 'auto', localModel: '', localWhisper: '', localRetainAudio: false, localCloudConsent: false, contextEnable: false, contextText: '' })
  const [selectedTask, setSelectedTask] = useState<Task | null>(null)
  const [records, setRecords] = useState<{ items: TranscriptRecord[]; total: number }>({ items: [], total: 0 })
  const [recordOffset, setRecordOffset] = useState(0)
  const [selectedWorkflow, setSelectedWorkflow] = useState<Workflow | null>(null)
  const [workflowItems, setWorkflowItems] = useState<{ items: WorkflowItem[]; total: number }>({ items: [], total: 0 })
  const [workflowItemOffset, setWorkflowItemOffset] = useState(0)
  const update = (key: keyof typeof form, value: string | boolean) => setForm(current => ({ ...current, [key]: value }))
  const local = source === 'local_transcribe' || source === 'local_extract'
  const engine = local ? form.localEngine : form.engine
  const cloud = engine === 'qwen_audio_flash' || engine === 'mimo_asr'
  const mimoReady = Boolean(mimo?.installed && mimo?.key_configured && mimo?.enabled !== false)

  const loadStatic = async () => {
    try {
      const [capabilityResponse, modelResponse, presetResponse] = await Promise.all([
        api<Capabilities>('/api/transcribe/capabilities'),
        api<{ items?: ModelOption[] }>('/api/settings/model-options?capability=transcribe_cloud', { silentAuth: true }),
        api<{ items?: Preset[] }>('/api/settings/api-profiles/presets', { silentAuth: true }),
      ])
      setCaps(capabilityResponse.data); setModels(modelResponse.data.items || []); setMimo(presetResponse.data.items?.find(item => item.preset_id === 'mimo_asr') || null); setCapError(null)
      const available = modelResponse.data.items || []
      if (available.length === 1) setForm(current => ({ ...current, model: current.model || encodeModel(available[0]), localModel: current.localModel || encodeModel(available[0]) }))
    } catch (error) { setCapError(error) }
  }
  const loadTasks = async (nextOffset = taskOffset) => {
    try { const response = await api<{ items?: Task[]; total?: number }>(`/api/transcribe/tasks?limit=20&offset=${nextOffset}`, { silentAuth: true }); setTasks(response.data.items || []); setTaskTotal(response.data.total || 0); setTaskOffset(nextOffset); setListError(null) } catch (error) { setListError(error) }
  }
  const loadWorkflows = async (nextOffset = workflowOffset) => {
    try { const response = await api<{ items?: Workflow[]; total?: number }>(`/api/transcribe/workflows?limit=10&offset=${nextOffset}`, { silentAuth: true }); setWorkflows(response.data.items || []); setWorkflowTotal(response.data.total || 0); setWorkflowOffset(nextOffset) } catch (error) { setListError(error) }
  }
  useEffect(() => { void loadStatic() }, [])
  const tasksActive = tasks.some(task => !terminalTasks.includes(task.status))
  const workflowsActive = workflows.some(workflow => !terminalWorkflows.includes(workflow.status) && workflow.status !== 'interrupted')
  usePolling(() => loadTasks(), tasksActive ? 2500 : 15_000)
  usePolling(() => loadWorkflows(), workflowsActive ? 3000 : 15_000)
  usePolling(() => selectedTask && !terminalTasks.includes(selectedTask.status) ? loadTaskDetail(selectedTask.task_id, false) : undefined, 2000, Boolean(selectedTask && !terminalTasks.includes(selectedTask.status)))

  const importFile = async (file: File) => {
    if (importing) return
    setImporting(true)
    try {
      const desktop = (window as unknown as { desktop?: { getPathForFile?: (file: File) => string } }).desktop
      const localPath = desktop?.getPathForFile?.(file) || (file as File & { path?: string }).path
      if (localPath) { update('path', localPath); return }
      if (caps?.media_upload_enabled === false) return void toast.info('此部署已关闭文件上传，请输入服务器上已有的媒体文件路径')
      toast.info(`正在导入「${file.name}」…`)
      const body = new FormData(); body.append('file', file)
      const response = await api<{ path?: string }>('/api/transcribe/upload-draft', { method: 'POST', body, timeout: 600_000 })
      if (!response.data.path) throw new Error('上传成功但未返回路径')
      update('path', response.data.path); toast.success('文件已导入，可以开始转写')
    } catch (error) { notifyError('导入文件失败', error) } finally { setImporting(false); if (fileRef.current) fileRef.current.value = '' }
  }
  const pickDirectory = async () => {
    try {
      const desktop = (window as unknown as { desktop?: { selectFolder?: () => Promise<string> } }).desktop
      if (desktop?.selectFolder) { const chosen = await desktop.selectFolder(); if (chosen) update('directory', chosen); return }
      const response = await api<{ cancelled?: boolean; download_dir?: string }>('/api/transcribe/workflows/pick-download-dir', { method: 'POST' })
      if (!response.data.cancelled) update('directory', response.data.download_dir || '')
    } catch (error) { notifyError('选择目录失败', error) }
  }
  const modelPayload = (engineName: string, selection: string, whisper: string) => {
    const selected = decodeModel(selection)
    return { engine: engineName, api_profile_id: engineName === 'qwen_audio_flash' ? selected.profileId || null : engineName === 'mimo_asr' ? mimo?.profile_id || null : null, api_model_id: engineName === 'qwen_audio_flash' ? selected.modelId || null : engineName === 'mimo_asr' ? mimo?.model_id || null : null, whisper_model: engineName === 'whisper' ? whisper.trim() || null : null }
  }
  const validateCloud = (engineName: string, selection: string, consent: boolean) => {
    if (!['qwen_audio_flash', 'mimo_asr'].includes(engineName)) return true
    if (!consent) { toast.error('请先确认音频上传至第三方云服务和可能产生的费用'); return false }
    if (engineName === 'qwen_audio_flash' && !decodeModel(selection).profileId) { toast.error('请选择已配置的云端转写 API / 模型'); return false }
    if (engineName === 'mimo_asr' && !mimoReady) { toast.error('MiMo 预设未配置，请先在设置中添加并填写 API Key'); return false }
    return true
  }
  const createWorkflow = async () => {
    const isHome = source === 'user_home'
    const url = (isHome ? form.userUrl : form.url).trim()
    if (!url) return void toast.error(isHome ? '请输入主页链接' : '请输入作品链接')
    const maxVideos = isHome ? Number(form.maxVideos) : 1
    if (!Number.isInteger(maxVideos) || maxVideos < 0 || maxVideos > 2000) return void toast.error('作品数量上限必须是 0 或 1–2000 的整数')
    if (!validateCloud(form.engine, form.model, form.cloudConsent)) return
    const isCloud = ['qwen_audio_flash', 'mimo_asr'].includes(form.engine)
    const maxCost = form.maxCost.trim() ? Number(form.maxCost) : null
    if (!Number.isInteger(Number(form.maxCloudFiles)) || Number(form.maxCloudFiles) < 0 || !Number.isFinite(Number(form.costRate)) || Number(form.costRate) < 0 || (maxCost !== null && (!Number.isFinite(maxCost) || maxCost < 0 || Number(form.costRate) <= 0))) return void toast.error('云端批量上限或费用设置格式不正确')
    setBusy(true)
    try {
      await api('/api/transcribe/workflows', { method: 'POST', body: JSON.stringify({ source: { type: source, url }, download_dir: form.directory.trim(), max_videos: maxVideos, video_quality: form.quality, failure_policy: isHome ? form.failure : 'continue', auto_transcribe: true, ...modelPayload(form.engine, form.model, form.whisper), retain_audio: form.retainAudio, max_cloud_files: isCloud ? Number(form.maxCloudFiles) : 0, max_estimated_cost: isCloud ? maxCost : null, estimated_cost_per_minute: isCloud ? Number(form.costRate) : 0, cloud_privacy_confirmed: isCloud }) })
      toast.success('采集转写工作流已创建'); update('url', ''); update('userUrl', ''); await loadWorkflows(0)
    } catch (error) { notifyError('创建工作流失败', error) } finally { setBusy(false) }
  }
  const createTask = async () => {
    const path = form.path.trim()
    if (!path) return void toast.error('请先选择媒体文件或填写文件路径')
    const action = source === 'local_extract' ? 'extract_only' : 'transcribe'
    if (action === 'transcribe' && !validateCloud(form.localEngine, form.localModel, form.localCloudConsent)) return
    if (action === 'transcribe' && form.contextEnable && !form.contextText.trim()) return void toast.error('启用上下文增强时请填写热词或领域描述')
    const contextApplied = action === 'transcribe' && form.localEngine === 'qwen_audio_flash' && form.contextEnable
    setBusy(true)
    try {
      await api('/api/transcribe/tasks', { method: 'POST', body: JSON.stringify({ source: { type: 'path', path }, extractor: 'local', action, ...modelPayload(action === 'extract_only' ? 'auto' : form.localEngine, form.localModel, form.localWhisper), retain_audio: action === 'extract_only' ? true : form.localRetainAudio, cloud_privacy_confirmed: action === 'transcribe' && ['qwen_audio_flash', 'mimo_asr'].includes(form.localEngine), context_enhance: contextApplied, context_text: contextApplied ? form.contextText.trim() : '' }) })
      toast.success(action === 'extract_only' ? '音频分离任务已创建' : '转写任务已创建'); update('path', ''); await loadTasks(0)
    } catch (error) { notifyError('创建任务失败', error) } finally { setBusy(false) }
  }
  const taskAction = async (task: Task, action: 'cancel' | 'delete') => {
    if (action === 'cancel' && !window.confirm('确定要取消该任务吗？')) return
    if (action === 'delete' && !window.confirm(`确定永久删除任务「${taskName(task)}」及其转写文稿、保留音频吗？此操作不可恢复。`)) return
    try { await api(`/api/transcribe/tasks/${encodeURIComponent(task.task_id)}${action === 'cancel' ? '/cancel' : ''}`, { method: action === 'cancel' ? 'POST' : 'DELETE' }); toast.success(action === 'cancel' ? '已请求取消' : '任务已删除'); if (action === 'delete' && selectedTask?.task_id === task.task_id) setSelectedTask(null); await loadTasks() } catch (error) { notifyError('任务操作失败', error) }
  }
  const workflowAction = async (workflow: Workflow, action: 'cancel' | 'resume' | 'retry-failed' | 'abandon' | 'delete') => {
    if (action === 'cancel' && !window.confirm('确定取消该工作流吗？已下载媒体和已生成文稿会保留。')) return
    if (action === 'abandon' && !window.confirm('确定放弃该中断工作流吗？不会删除已下载媒体和文稿。')) return
    if (action === 'delete' && !window.confirm('确定删除该工作流记录吗？不会删除下载的视频和已导出的文稿。')) return
    try { await api(`/api/transcribe/workflows/${encodeURIComponent(workflow.workflow_id)}${action === 'delete' ? '' : `/${action}`}`, { method: action === 'delete' ? 'DELETE' : 'POST' }); toast.success('工作流操作已完成'); if (action === 'delete' && selectedWorkflow?.workflow_id === workflow.workflow_id) setSelectedWorkflow(null); await loadWorkflows() } catch (error) { notifyError('工作流操作失败', error) }
  }
  const loadRecords = async (taskId: string, offset = 0) => {
    try { const response = await api<{ items?: TranscriptRecord[]; total?: number }>(`/api/transcribe/tasks/${encodeURIComponent(taskId)}/records?limit=200&offset=${offset}`, { silentAuth: true }); setRecords({ items: response.data.items || [], total: response.data.total || 0 }); setRecordOffset(offset) } catch (error) { notifyError('加载转写记录失败', error) }
  }
  async function loadTaskDetail(taskId: string, withRecords = true) {
    try { const response = await api<Task>(`/api/transcribe/tasks/${encodeURIComponent(taskId)}`, { silentAuth: true }); setSelectedTask(response.data); if (withRecords) { setRecordOffset(0); await loadRecords(taskId, 0) } } catch (error) { notifyError('加载任务详情失败', error) }
  }
  const loadWorkflowDetail = async (workflowId: string, itemOffset = 0) => {
    try { const [detailResponse, itemResponse] = await Promise.all([api<Workflow>(`/api/transcribe/workflows/${encodeURIComponent(workflowId)}`), api<{ items?: WorkflowItem[]; total?: number }>(`/api/transcribe/workflows/${encodeURIComponent(workflowId)}/items?limit=25&offset=${itemOffset}`)]); setSelectedWorkflow(detailResponse.data); setWorkflowItems({ items: itemResponse.data.items || [], total: itemResponse.data.total || 0 }); setWorkflowItemOffset(itemOffset) } catch (error) { notifyError('加载工作流详情失败', error) }
  }
  const exportTask = async (taskId: string, format: string) => {
    try { await downloadFile(`/api/transcribe/tasks/${encodeURIComponent(taskId)}/export?fmt=${format}`, `transcript.${format}`); toast.success('文稿导出成功') } catch (error) { notifyError('导出失败', error) }
  }
  const modelOptions = <>{models.map(item => <option key={encodeModel(item)} value={encodeModel(item)}>{item.label}</option>)}</>
  const engineOptions = (localEngine = false) => <><option value="auto">自动（本地已就绪引擎）</option><option value="sherpa" disabled={caps?.engines?.sherpa?.ready === false}>sherpa（本地）{caps?.engines?.sherpa?.ready === false ? ' · 不可用' : ''}</option><option value="whisper" disabled={caps?.engines?.whisper?.ready === false}>Whisper（本地）{caps?.engines?.whisper?.ready === false ? ' · 不可用' : ''}</option><option value="qwen_audio_flash">qwen-audio（云）{models.length ? '' : ' · 未配置 API'}</option><option value="mimo_asr">MiMo-V2.5-ASR（云）{mimoReady ? '' : ' · 未配置'}</option>{localEngine && null}</>
  return (
    <>
      <PageHeader eyebrow="Transcribe" title="文件转写" description="从作品链接或本地媒体生成可检索、可导出的文字稿" actions={<RefreshButton onClick={() => { void loadStatic(); void loadTasks(); void loadWorkflows() }} />} />
      {capError ? <div className="mb-5"><ErrorState error={capError} retry={loadStatic} /></div> : caps && <div className="mb-5 flex flex-wrap items-center gap-2 rounded-xl border bg-card p-3 text-xs"><span className={`mr-2 font-medium ${caps.ffmpeg_available && caps.ffprobe_available ? 'text-emerald-600' : 'text-amber-600'}`}>{caps.ffmpeg_available && caps.ffprobe_available ? '识别环境已检查' : '媒体环境存在缺失'}</span><Badge variant={caps.ffmpeg_available ? 'secondary' : 'destructive'}>ffmpeg {caps.ffmpeg_available ? '可用' : '缺失'}</Badge><Badge variant={caps.ffprobe_available ? 'secondary' : 'destructive'}>ffprobe {caps.ffprobe_available ? '可用' : '缺失'}</Badge>{Object.entries(caps.engines || {}).map(([name, item]) => <Badge key={name} variant={item.ready ? 'secondary' : 'outline'} title={item.reason}>{name} {item.ready ? '就绪' : '缺失'}</Badge>)}{caps.recommended_engine && <span className="ml-auto text-muted-foreground">推荐：{caps.recommended_engine}</span>}</div>}
      <Card className="mb-6"><CardHeader className="border-b"><CardTitle>新建转写任务</CardTitle><CardDescription>粘贴作品链接，或选择电脑中的视频、音频</CardDescription></CardHeader><CardContent>
        <Tabs value={source} onValueChange={value => setSource(value as SourceType)}><TabsList className="mb-5 grid h-auto w-full grid-cols-2 lg:grid-cols-4"><TabsTrigger value="single_work">单个作品</TabsTrigger><TabsTrigger value="user_home">主页采集</TabsTrigger><TabsTrigger value="local_transcribe">本地媒体转写</TabsTrigger><TabsTrigger value="local_extract">本地音频分离</TabsTrigger></TabsList>
          {!local ? <div className="space-y-5"><Field label={source === 'user_home' ? '主页链接' : '作品链接'}><Input value={source === 'user_home' ? form.userUrl : form.url} onChange={event => update(source === 'user_home' ? 'userUrl' : 'url', event.target.value)} onPaste={event => { const url = extractFirstUrl(event.clipboardData.getData('text')); if (url) { event.preventDefault(); update(source === 'user_home' ? 'userUrl' : 'url', url) } }} placeholder={source === 'user_home' ? '粘贴抖音用户主页链接' : '粘贴抖音作品链接或短链'} /></Field><div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">{source === 'user_home' && <Field label="作品数量上限" hint="0 表示获取全部可处理视频"><Input type="number" min="0" max="2000" value={form.maxVideos} onChange={event => update('maxVideos', event.target.value)} /></Field>}<Field label="视频画质"><SelectControl value={form.quality} onValueChange={value => update('quality', value)}><option value="auto">自动</option><option value="highest">最高画质</option><option value="1080p">1080p</option><option value="720p">720p</option><option value="540p">540p</option><option value="lowest">最低画质</option></SelectControl></Field>{source === 'user_home' && <Field label="失败策略"><SelectControl value={form.failure} onValueChange={value => update('failure', value)}><option value="continue">跳过失败项继续</option><option value="stop">首个失败即停止</option></SelectControl></Field>}<Field label="识别引擎"><SelectControl value={form.engine} onValueChange={value => update('engine', value)}>{engineOptions()}</SelectControl></Field>{form.engine === 'qwen_audio_flash' && <Field label="云端 API / 模型"><SelectControl value={form.model} onValueChange={value => update('model', value)}><option value="">请选择转写 API / 模型</option>{modelOptions}</SelectControl></Field>}{form.engine === 'whisper' && <Field label="Whisper 模型" hint="留空使用默认"><Input value={form.whisper} onChange={event => update('whisper', event.target.value)} placeholder="tiny / base / small / large-v3" /></Field>}</div><Field label="服务器存储位置" hint="此路径属于服务器，完成后可在设备下载中保存到当前设备"><div className="flex gap-2"><Input value={form.directory} onChange={event => update('directory', event.target.value)} placeholder="留空使用服务器默认目录" /><Button type="button" variant="outline" onClick={pickDirectory}><FolderOpen />选择目录</Button></div></Field>{cloud && <div className="grid gap-4 rounded-xl border border-amber-500/20 bg-amber-500/5 p-4 sm:grid-cols-3"><Field label="云端文件上限"><Input type="number" min="0" value={form.maxCloudFiles} onChange={event => update('maxCloudFiles', event.target.value)} /></Field><Field label="每分钟预估费用"><Input type="number" min="0" step="0.01" value={form.costRate} onChange={event => update('costRate', event.target.value)} /></Field><Field label="预计费用上限"><Input type="number" min="0" step="0.01" value={form.maxCost} onChange={event => update('maxCost', event.target.value)} placeholder="不限制" /></Field></div>}{form.engine === 'mimo_asr' && !mimoReady && <Alert><Settings2 /><AlertTitle>MiMo 尚未配置</AlertTitle><AlertDescription><Button variant="link" onClick={() => onNavigate('settings')}>前往设置添加 MiMo 预设并填写 API Key</Button></AlertDescription></Alert>}<div className="flex flex-wrap gap-5">{cloud && <CheckControl checked={form.cloudConsent} onCheckedChange={value => update('cloudConsent', value)} label="我已了解：音频将上传至第三方云服务，可能产生费用" />}<CheckControl checked={form.retainAudio} onCheckedChange={value => update('retainAudio', value)} label="保留提取音频" /></div><Button disabled={busy} onClick={createWorkflow}>{busy ? <LoaderCircle className="animate-spin" /> : <Plus />}{busy ? '创建中…' : '开始采集并转写'}</Button></div> :
            <div className="space-y-5"><Field label="媒体文件路径" hint={caps?.media_upload_enabled === false ? '此部署已关闭文件上传，请输入服务器上已有的媒体文件路径' : '普通浏览器会将文件上传到服务器；桌面版直接读取所选文件，不会上传'}><div className="flex gap-2" onDragOver={event => event.preventDefault()} onDrop={event => { event.preventDefault(); const file = event.dataTransfer.files[0]; if (file) void importFile(file) }}><Input value={form.path} onChange={event => update('path', event.target.value)} placeholder="选择或拖入文件，也可输入服务器文件路径" /><input ref={fileRef} type="file" accept={mediaExtensions.join(',')} hidden onChange={event => { const file = event.target.files?.[0]; if (file) void importFile(file) }} /><Button type="button" variant="outline" disabled={importing || caps?.media_upload_enabled === false} onClick={() => fileRef.current?.click()}>{importing ? <LoaderCircle className="animate-spin" /> : <FileUp />}{importing ? '正在导入…' : '选择媒体文件'}</Button></div>{form.path && <p className={`text-xs ${mediaExtensions.some(extension => form.path.toLowerCase().endsWith(extension)) ? 'text-emerald-600' : 'text-amber-600'}`}>{mediaExtensions.some(extension => form.path.toLowerCase().endsWith(extension)) ? '已识别为支持的媒体扩展名' : '扩展名不在支持列表，可能无法处理'}</p>}</Field>{source === 'local_transcribe' && <><div className="grid gap-4 sm:grid-cols-2"><Field label="识别引擎"><SelectControl value={form.localEngine} onValueChange={value => update('localEngine', value)}>{engineOptions(true)}</SelectControl></Field>{form.localEngine === 'qwen_audio_flash' && <Field label="云端 API / 模型"><SelectControl value={form.localModel} onValueChange={value => update('localModel', value)}><option value="">请选择转写 API / 模型</option>{modelOptions}</SelectControl></Field>}{form.localEngine === 'whisper' && <Field label="Whisper 模型" hint="留空使用默认"><Input value={form.localWhisper} onChange={event => update('localWhisper', event.target.value)} placeholder="tiny / base / small / large-v3" /></Field>}</div>{form.localEngine === 'mimo_asr' && !mimoReady && <Alert><Settings2 /><AlertTitle>MiMo 尚未配置</AlertTitle><AlertDescription><Button variant="link" onClick={() => onNavigate('settings')}>前往设置添加 MiMo 预设并填写 API Key</Button></AlertDescription></Alert>}{form.localEngine === 'qwen_audio_flash' && <div className="space-y-3 rounded-xl border p-4"><CheckControl checked={form.contextEnable} onCheckedChange={value => update('contextEnable', value)} label="启用上下文增强（热词 / 领域描述）" />{form.contextEnable && <Textarea value={form.contextText} onChange={event => update('contextText', event.target.value)} placeholder="产品术语、人名地名、行业词汇……" />}</div>}{cloud && <CheckControl checked={form.localCloudConsent} onCheckedChange={value => update('localCloudConsent', value)} label="我已了解：音频将上传至第三方云服务，可能产生费用" />}</>}<CheckControl checked={source === 'local_extract' ? true : form.localRetainAudio} disabled={source === 'local_extract'} onCheckedChange={value => update('localRetainAudio', value)} label="保留提取音频（完成后保留 audio.wav）" /><Button disabled={busy || importing} onClick={createTask}>{busy ? <LoaderCircle className="animate-spin" /> : source === 'local_extract' ? <FileAudio /> : <AudioLines />}{busy ? '创建中…' : source === 'local_extract' ? '开始分离音频' : '开始转写'}</Button></div>}
        </Tabs>
      </CardContent></Card>
      <Card className="mb-6"><CardHeader className="border-b"><CardTitle>采集转写工作流</CardTitle><CardDescription>采集、下载、识别与导出状态</CardDescription><CardAction><RefreshButton onClick={() => loadWorkflows()} /></CardAction></CardHeader><CardContent>{workflows.length ? <><div className="overflow-x-auto"><Table><TableHeader><TableRow><TableHead>来源</TableHead><TableHead>保存位置</TableHead><TableHead>模型</TableHead><TableHead>状态</TableHead><TableHead>进度</TableHead><TableHead>操作</TableHead></TableRow></TableHeader><TableBody>{workflows.map(workflow => { const terminal = terminalWorkflows.includes(workflow.status); const stats = workflow.stats || {}; return <TableRow key={workflow.workflow_id}><TableCell className="max-w-40 truncate font-medium">{workflowSource(workflow)}</TableCell><TableCell className="max-w-44 truncate text-xs">{workflow.download_dir_display || '默认目录'}</TableCell><TableCell className="text-xs">{workflow.model_snapshot?.model_display_name || workflow.model_snapshot?.engine || workflow.engine || '自动'}</TableCell><TableCell><StatusBadge status={workflow.status} /></TableCell><TableCell className="min-w-32"><div className="flex items-center gap-2"><Progress value={percent(workflow.progress)} className="h-1.5" /><span className="tabular text-xs">{percent(workflow.progress)}%</span></div><p className="mt-1 text-xs text-muted-foreground">{stats.done || 0}/{stats.downloaded || stats.discovered || 0} 项完成</p></TableCell><TableCell><div className="flex flex-wrap gap-1"><Button variant="ghost" size="sm" onClick={() => loadWorkflowDetail(workflow.workflow_id)}>查看作品</Button>{!terminal && workflow.status !== 'cancelling' && workflow.status !== 'interrupted' && <Button variant="ghost" size="sm" onClick={() => workflowAction(workflow, 'cancel')}>取消</Button>}{workflow.status === 'interrupted' && <><Button variant="ghost" size="sm" onClick={() => workflowAction(workflow, 'resume')}>继续</Button><Button variant="ghost" size="sm" onClick={() => workflowAction(workflow, 'abandon')}>放弃</Button></>}{['failed', 'partial_failed'].includes(workflow.status) && <Button variant="ghost" size="sm" onClick={() => workflowAction(workflow, 'retry-failed')}>重试失败项</Button>}{terminal && <Button variant="ghost" size="icon-sm" aria-label="删除工作流" onClick={() => workflowAction(workflow, 'delete')}><Trash2 /></Button>}</div></TableCell></TableRow>})}</TableBody></Table></div><div className="mt-4 flex items-center justify-end gap-2"><Button variant="outline" size="sm" disabled={workflowOffset === 0} onClick={() => loadWorkflows(Math.max(0, workflowOffset - 10))}><ChevronLeft />上一页</Button><span className="text-xs text-muted-foreground">{workflowTotal ? `${workflowOffset + 1}–${Math.min(workflowOffset + workflows.length, workflowTotal)} / ${workflowTotal}` : '0 / 0'}</span><Button variant="outline" size="sm" disabled={workflowOffset + 10 >= workflowTotal} onClick={() => loadWorkflows(workflowOffset + 10)}>下一页<ChevronRight /></Button></div></> : <EmptyState title="暂无采集转写工作流" />}</CardContent></Card>
      <Card><CardHeader className="border-b"><CardTitle>本地任务列表</CardTitle><CardDescription>运行状态、进度与文稿导出</CardDescription><CardAction><RefreshButton onClick={() => loadTasks()} /></CardAction></CardHeader><CardContent>{listError && !tasks.length ? <ErrorState error={listError} retry={() => loadTasks()} /> : tasks.length ? <><div className="overflow-x-auto"><Table><TableHeader><TableRow><TableHead>文件</TableHead><TableHead>引擎</TableHead><TableHead>状态</TableHead><TableHead>进度</TableHead><TableHead>创建时间</TableHead><TableHead>操作</TableHead></TableRow></TableHeader><TableBody>{tasks.map(task => { const terminal = terminalTasks.includes(task.status); return <TableRow key={task.task_id}><TableCell className="max-w-52 truncate font-medium" title={taskName(task)}>{taskName(task)}</TableCell><TableCell className="text-xs">{task.action === 'extract_only' ? '仅分离音频' : engineLabels[task.resolved_engine || task.requested_engine || ''] || task.resolved_engine || task.requested_engine || '—'}</TableCell><TableCell><StatusBadge status={task.status} /></TableCell><TableCell className="min-w-32"><div className="flex items-center gap-2"><Progress value={percent(task.progress)} className="h-1.5" /><span className="tabular text-xs">{percent(task.progress)}%</span></div></TableCell><TableCell className="text-xs text-muted-foreground">{formatDateTime(task.created_at)}</TableCell><TableCell><div className="flex gap-1"><Button variant="ghost" size="sm" onClick={() => loadTaskDetail(task.task_id)}>查看详情</Button>{!terminal && task.status !== 'cancelling' && <Button variant="ghost" size="sm" onClick={() => taskAction(task, 'cancel')}>取消</Button>}{terminal && <Button variant="ghost" size="icon-sm" aria-label="删除任务" onClick={() => taskAction(task, 'delete')}><Trash2 /></Button>}</div></TableCell></TableRow>})}</TableBody></Table></div><div className="mt-4 flex items-center justify-end gap-2"><Button variant="outline" size="sm" disabled={taskOffset === 0} onClick={() => loadTasks(Math.max(0, taskOffset - 20))}><ChevronLeft />上一页</Button><span className="text-xs text-muted-foreground">{taskTotal ? `${taskOffset + 1}–${Math.min(taskOffset + tasks.length, taskTotal)} / ${taskTotal}` : '0 / 0'}</span><Button variant="outline" size="sm" disabled={taskOffset + 20 >= taskTotal} onClick={() => loadTasks(taskOffset + 20)}>下一页<ChevronRight /></Button></div></> : <EmptyState title="暂无转写任务" />}</CardContent></Card>
      <Dialog open={Boolean(selectedTask)} onOpenChange={open => { if (!open) setSelectedTask(null) }}><DialogContent className="max-h-[90vh] overflow-y-auto overflow-x-hidden sm:max-w-4xl"><DialogHeader><DialogTitle>任务详情</DialogTitle><DialogDescription>{taskName(selectedTask)}</DialogDescription></DialogHeader>{selectedTask && <div className="space-y-5"><div className="flex items-center gap-2"><StatusBadge status={selectedTask.status} /><span className="font-mono text-xs text-muted-foreground">{selectedTask.task_id}</span></div><div><div className="mb-2 flex justify-between text-xs"><span>总进度</span><span>{percent(selectedTask.progress)}%</span></div><Progress value={percent(selectedTask.progress)} /></div><div className="grid gap-4 rounded-xl bg-muted/40 p-4 sm:grid-cols-3"><div><p className="text-xs text-muted-foreground">识别引擎</p><p className="mt-1 text-sm">{selectedTask.action === 'extract_only' ? '仅分离音频' : engineLabels[selectedTask.resolved_engine || selectedTask.requested_engine || ''] || '自动'}</p></div><div><p className="text-xs text-muted-foreground">媒体时长</p><p className="mt-1 font-mono text-sm">{formatClock(selectedTask.media_duration_sec)}</p></div><div><p className="text-xs text-muted-foreground">媒体大小</p><p className="mt-1 text-sm">{formatBytes(selectedTask.media_size_bytes)}</p></div><div><p className="text-xs text-muted-foreground">提取音频大小</p><p className="mt-1 text-sm">{formatBytes(selectedTask.audio_size_bytes)}</p></div><div><p className="text-xs text-muted-foreground">语句数</p><p className="mt-1 text-sm">{selectedTask.records_count || 0}</p></div><div><p className="text-xs text-muted-foreground">完成时间</p><p className="mt-1 text-sm">{formatDateTime(selectedTask.finished_at)}</p></div></div>{selectedTask.error && <Alert variant="destructive"><XCircle /><AlertTitle>转写失败 · {selectedTask.error.code || 'unknown'}</AlertTitle><AlertDescription>{selectedTask.error.message}</AlertDescription></Alert>}{selectedTask.status === 'done' && <div className="flex flex-wrap gap-2">{Boolean(selectedTask.exports?.length) && ['md', 'csv', 'srt', 'txt'].map(format => <Button key={format} variant="outline" size="sm" onClick={() => exportTask(selectedTask.task_id, format)}><Download />{format.toUpperCase()}</Button>)}{Number(selectedTask.audio_size_bytes) > 0 && <Button variant="outline" size="sm" onClick={() => { setSelectedTask(null); onNavigate('downloads') }}><FileAudio />下载音频到设备</Button>}</div>}<div><div className="mb-3 flex items-center justify-between"><h3 className="text-sm font-medium">记录预览（共 {records.total} 条）</h3><div className="flex gap-1"><Button variant="ghost" size="sm" disabled={recordOffset === 0} onClick={() => loadRecords(selectedTask.task_id, Math.max(0, recordOffset - 200))}>上一页</Button><Button variant="ghost" size="sm" disabled={recordOffset + 200 >= records.total} onClick={() => loadRecords(selectedTask.task_id, recordOffset + 200)}>下一页</Button></div></div>{records.items.length ? <div className="overflow-x-auto rounded-xl border"><Table><TableHeader><TableRow><TableHead>序号</TableHead><TableHead>时间</TableHead><TableHead>文本</TableHead></TableRow></TableHeader><TableBody>{records.items.map((record, index) => <TableRow key={index}><TableCell>{record.index ?? index + 1}</TableCell><TableCell className="whitespace-nowrap font-mono text-xs">{formatClock(record.start_sec)} ~ {formatClock(record.end_sec)}</TableCell><TableCell className="min-w-72 leading-6 whitespace-normal">{record.text}</TableCell></TableRow>)}</TableBody></Table></div> : <EmptyState title={selectedTask.action === 'extract_only' ? '该任务仅分离音频，无转写记录' : '暂无转写记录'} className="min-h-24" />}</div></div>}</DialogContent></Dialog>
      <Dialog open={Boolean(selectedWorkflow)} onOpenChange={open => { if (!open) setSelectedWorkflow(null) }}><DialogContent className="max-h-[90vh] overflow-y-auto overflow-x-hidden sm:max-w-5xl"><DialogHeader><DialogTitle>工作流详情</DialogTitle><DialogDescription>{workflowSource(selectedWorkflow)}</DialogDescription></DialogHeader>{selectedWorkflow && <div className="space-y-5"><div className="flex items-center gap-3"><StatusBadge status={selectedWorkflow.status} /><span className="font-mono text-xs text-muted-foreground">{selectedWorkflow.workflow_id}</span></div><Progress value={percent(selectedWorkflow.progress)} /><div className="grid gap-4 rounded-xl bg-muted/40 p-4 text-sm sm:grid-cols-3"><div><p className="text-xs text-muted-foreground">采集来源</p><p className="mt-1 break-all">{selectedWorkflow.source?.url || selectedWorkflow.source_url || '—'}</p></div><div><p className="text-xs text-muted-foreground">下载目录</p><p className="mt-1">{selectedWorkflow.download_dir_display || '默认目录'}</p></div><div><p className="text-xs text-muted-foreground">当前阶段</p><p className="mt-1">{statusLabels[selectedWorkflow.current_stage || selectedWorkflow.status] || selectedWorkflow.current_stage}</p></div></div>{selectedWorkflow.error && <Alert variant="destructive"><AlertTitle>{selectedWorkflow.error.code || '工作流异常'}</AlertTitle><AlertDescription>{selectedWorkflow.error.message}</AlertDescription></Alert>}<div><div className="mb-3 flex items-center justify-between"><h3 className="text-sm font-medium">作品明细（{workflowItems.total} 项）</h3><div className="flex gap-1"><Button variant="ghost" size="sm" disabled={workflowItemOffset === 0} onClick={() => loadWorkflowDetail(selectedWorkflow.workflow_id, Math.max(0, workflowItemOffset - 25))}>上一页</Button><Button variant="ghost" size="sm" disabled={workflowItemOffset + 25 >= workflowItems.total} onClick={() => loadWorkflowDetail(selectedWorkflow.workflow_id, workflowItemOffset + 25)}>下一页</Button></div></div>{workflowItems.items.length ? <div className="overflow-x-auto rounded-xl border"><Table><TableHeader><TableRow><TableHead>作品</TableHead><TableHead>下载状态</TableHead><TableHead>转写任务</TableHead><TableHead>错误</TableHead><TableHead /></TableRow></TableHeader><TableBody>{workflowItems.items.map((item, index) => <TableRow key={item.item_id || item.aweme_id || index}><TableCell><p className="max-w-52 truncate font-medium">{item.title || item.aweme_id || item.item_id || '未命名作品'}</p><p className="mt-1 font-mono text-xs text-muted-foreground">{item.aweme_id || item.item_id}</p></TableCell><TableCell><StatusBadge status={item.status} />{(item.size_bytes != null || item.duration_sec != null) && <p className="mt-1 text-xs text-muted-foreground">{[item.size_bytes != null && formatBytes(item.size_bytes), item.duration_sec != null && formatClock(item.duration_sec)].filter(Boolean).join(' · ')}</p>}</TableCell><TableCell>{item.child_task_id ? <StatusBadge status={item.child_status || 'pending'} /> : '尚未创建'}</TableCell><TableCell className="max-w-48 truncate text-xs text-destructive">{[item.error_code, item.error_message].filter(Boolean).join('：') || '—'}</TableCell><TableCell>{item.child_task_id && <Button variant="ghost" size="sm" onClick={() => { setSelectedWorkflow(null); void loadTaskDetail(item.child_task_id || '') }}>查看转写任务</Button>}</TableCell></TableRow>)}</TableBody></Table></div> : <EmptyState title="暂无作品明细" className="min-h-24" />}</div></div>}</DialogContent></Dialog>
    </>
  )
}
