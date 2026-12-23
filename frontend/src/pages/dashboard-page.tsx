import { useState } from 'react'
import { Activity, ArrowRight, CheckCircle2, Cookie, Cpu, Database, HardDrive, ListTodo, Radio } from 'lucide-react'
import { EmptyState, ErrorState, LoadingState, PageHeader, RefreshButton, StatusBadge } from '@/components/common'
import { Button } from '@/components/ui/button'
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Progress } from '@/components/ui/progress'
import { usePolling } from '@/hooks/use-polling'
import { api } from '@/lib/api'
import { formatDuration, relativeTime } from '@/lib/format'
import type { PageKey } from '@/types'

type ActiveItem = { name?: string; progress?: number; elapsed_sec?: number; uptime?: string; viewer_count?: number; type?: string; status?: string }
type ModuleSummary = { key: string; label?: string; page?: PageKey; running?: number; done?: number; failed?: number; total?: number; active?: ActiveItem[] }
type DashboardData = {
  runtime_root?: string
  overview?: {
    cookie?: { status?: string; cookie_count?: number; days_left?: number }
    today?: { ops?: number; new?: number }
    modules?: ModuleSummary[]
    recent?: Array<{ status?: string; module?: string; title?: string; ts?: number }>
    engines?: { asr_ready?: boolean; asr_mode?: string; live_insight_ready?: boolean; transcribe_cloud_ready?: boolean }
    storage?: { disk_free_gb?: number; disk_total_gb?: number }
  }
}

const moduleLabels: Record<string, string> = { fetch: '作品采集', live: '直播工作台', transcribe: '文件转写' }
const moduleIcons: Record<string, typeof Database> = { fetch: Database, live: Radio, transcribe: Activity }

export function DashboardPage({ onNavigate }: { onNavigate: (page: PageKey) => void }) {
  const [data, setData] = useState<DashboardData | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [loading, setLoading] = useState(true)
  const refresh = async () => {
    try {
      const response = await api<DashboardData>('/api/dashboard', { silentAuth: true })
      setData(response.data)
      setError(null)
    } catch (reason) { setError(reason) } finally { setLoading(false) }
  }
  usePolling(refresh, 5000)
  if (loading && !data) return <LoadingState label="正在汇总运行状态…" />
  if (error && !data) return <ErrorState error={error} retry={refresh} />
  const overview = data?.overview || {}
  const cookie = overview.cookie || {}
  const modules = overview.modules || []
  const engines = overview.engines || {}
  const running = modules.reduce((sum, item) => sum + (item.running || 0), 0)
  const failed = modules.reduce((sum, item) => sum + (item.failed || 0), 0)
  const cookieStatus = cookie.status === 'ok' ? '已配置' : cookie.status === 'warn' ? '即将过期' : cookie.status === 'expired' ? '已过期' : '未配置'
  const engineReady = engines.asr_ready || engines.live_insight_ready || engines.transcribe_cloud_ready
  const metrics = [
    { title: 'Cookie 状态', value: cookieStatus, detail: cookie.cookie_count ? `${cookie.cookie_count} 个 Cookie${cookie.days_left != null ? cookie.status === 'expired' ? ` · 已过期 ${Math.abs(Math.ceil(cookie.days_left))} 天` : ` · ${Math.max(0, Math.floor(cookie.days_left))} 天后到期` : ''}` : '配置后可开始采集', icon: Cookie, page: 'settings' as PageKey, tone: cookie.status === 'ok' ? 'text-emerald-600 bg-emerald-500/10' : 'text-amber-600 bg-amber-500/10' },
    { title: '今日采集', value: String(overview.today?.ops || 0), detail: `${overview.today?.new || 0} 条新增数据`, icon: Database, page: 'history' as PageKey, tone: 'text-blue-600 bg-blue-500/10' },
    { title: '进行中任务', value: String(running), detail: failed ? `另有 ${failed} 项失败` : '所有模块运行正常', icon: ListTodo, page: 'progress' as PageKey, tone: 'text-violet-600 bg-violet-500/10' },
    { title: '识别引擎', value: engines.asr_ready ? '就绪' : engineReady ? '部分就绪' : '未就绪', detail: [engines.asr_ready && `语音识别 ${engines.asr_mode || '本地'}`, engines.live_insight_ready && '直播洞察', engines.transcribe_cloud_ready && '云转写'].filter(Boolean).join(' · ') || '前往设置配置识别能力', icon: Cpu, page: 'transcribe' as PageKey, tone: 'text-teal-600 bg-teal-500/10' },
  ]
  return (
    <>
      <PageHeader eyebrow="Overview" title="运行总览" description="集中查看进行中任务、今日采集与运行环境" actions={<RefreshButton onClick={refresh} loading={loading} />} />
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        {metrics.map(metric => <button key={metric.title} type="button" className="text-left" onClick={() => onNavigate(metric.page)}>
          <Card className="h-full transition-all hover:-translate-y-0.5 hover:ring-primary/30 hover:shadow-md">
            <CardHeader><div className={`mb-2 grid size-9 place-items-center rounded-lg ${metric.tone}`}><metric.icon className="size-[18px]" /></div><CardDescription>{metric.title}</CardDescription><CardTitle className="tabular text-2xl font-semibold">{metric.value}</CardTitle></CardHeader>
            <CardContent className="line-clamp-2 text-xs leading-5 text-muted-foreground">{metric.detail}</CardContent>
          </Card>
        </button>)}
      </div>
      <div className="mt-6 grid gap-4 xl:grid-cols-3">
        {modules.length ? modules.map(module => {
          const Icon = moduleIcons[module.key] || Activity
          const label = moduleLabels[module.key] || module.label || module.key
          const target = module.page || (module.key === 'fetch' ? 'progress' : module.key === 'live' ? 'live' : 'transcribe')
          return <Card key={module.key}>
            <CardHeader className="border-b"><div className="flex items-center gap-2"><Icon className="size-4 text-primary" /><CardTitle>{label}</CardTitle></div><CardAction><Button variant="ghost" size="sm" onClick={() => onNavigate(target)}>查看全部<ArrowRight /></Button></CardAction><CardDescription>共 {module.total || 0} 个任务</CardDescription></CardHeader>
            <CardContent className="space-y-4">
              <div className="flex gap-4 text-xs"><span className="text-blue-600">进行中 {module.running || 0}</span><span className="text-emerald-600">已完成 {module.done || 0}</span><span className="text-destructive">失败 {module.failed || 0}</span></div>
              {module.active?.length ? <div className="space-y-3">{module.active.slice(0, 4).map((item, index) => <div key={`${item.name}-${index}`} className="space-y-1.5"><div className="flex items-center gap-2 text-sm"><span className="live-dot size-1.5 shrink-0 rounded-full bg-emerald-500" /><span className="min-w-0 flex-1 truncate">{item.name || '未命名任务'}</span><span className="tabular text-xs text-muted-foreground">{module.key === 'live' ? item.uptime : `${Math.min(100, Math.max(0, Number(item.progress) || 0))}%`}</span></div>{module.key !== 'live' && <Progress value={Number(item.progress) || 0} className="h-1.5" />}<p className="pl-3.5 text-xs text-muted-foreground">{module.key === 'live' ? `${item.viewer_count || 0} 人在线` : item.elapsed_sec ? formatDuration(item.elapsed_sec) : '正在处理'}</p></div>)}</div> : <p className="py-4 text-center text-sm text-muted-foreground">暂无进行中任务</p>}
            </CardContent>
          </Card>
        }) : <div className="xl:col-span-3"><EmptyState title="暂无任务数据" description="开始采集或监听后，这里会显示模块状态。" /></div>}
      </div>
      <div className="mt-6 grid gap-4 lg:grid-cols-[1.7fr_1fr]">
        <Card><CardHeader className="border-b"><CardTitle>最近活动</CardTitle><CardDescription>跨模块最近完成或失败的任务</CardDescription></CardHeader><CardContent>{overview.recent?.length ? <div className="divide-y">{overview.recent.map((item, index) => <div key={`${item.ts}-${index}`} className="flex items-center gap-3 py-3 first:pt-0 last:pb-0"><StatusBadge status={item.status === 'done' ? 'success' : item.status} /><span className="hidden w-20 text-xs text-muted-foreground sm:block">{moduleLabels[item.module || ''] || item.module}</span><span className="min-w-0 flex-1 truncate text-sm" title={item.title}>{item.title || '未命名任务'}</span><span className="shrink-0 text-xs text-muted-foreground">{relativeTime(item.ts)}</span></div>)}</div> : <EmptyState title="暂无活动" className="min-h-28 border-0 bg-transparent" />}</CardContent></Card>
        <Card><CardHeader className="border-b"><CardTitle>系统信息</CardTitle><CardDescription>当前服务运行环境</CardDescription></CardHeader><CardContent className="space-y-5"><div className="flex gap-3"><HardDrive className="mt-0.5 size-4 text-muted-foreground" /><div className="min-w-0"><p className="text-xs text-muted-foreground">运行根目录</p><p className="mt-1 break-all text-sm" title={data?.runtime_root}>{data?.runtime_root || '—'}</p></div></div><div className="flex gap-3"><CheckCircle2 className="mt-0.5 size-4 text-muted-foreground" /><div><p className="text-xs text-muted-foreground">磁盘剩余</p><p className="tabular mt-1 text-sm">{overview.storage?.disk_total_gb ? `${overview.storage.disk_free_gb} GB / ${overview.storage.disk_total_gb} GB` : '—'}</p></div></div></CardContent></Card>
      </div>
    </>
  )
}
