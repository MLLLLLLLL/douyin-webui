import { useEffect, useMemo, useState, type ReactNode } from 'react'
import {
  Activity, AudioLines, ChevronRight, CircleHelp, Database, HardDriveDownload,
  History, LayoutDashboard, ListTodo, LogOut, Menu, Moon, Radio, Search, Settings, Sun,
} from 'lucide-react'
import { useTheme } from 'next-themes'
import { toast } from '@/lib/toast'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Sheet, SheetContent, SheetTrigger } from '@/components/ui/sheet'
import { api } from '@/lib/api'
import { cn } from 'cn'
import type { PageKey } from '@/types'

const navigation: Array<{ key: PageKey; label: string; description: string; icon: typeof Radio; keywords: string; group: '工作空间' | '任务与记录' }> = [
  { key: 'live', label: '直播工作台', description: '直播间与实时文稿', icon: Radio, keywords: '直播 弹幕 监听 守候 文稿', group: '工作空间' },
  { key: 'collect', label: '作品采集', description: '作品、主页与深度采集', icon: Database, keywords: '作品 采集 抓取 用户 搜索 深度', group: '工作空间' },
  { key: 'transcribe', label: '文件转写', description: '音视频识别与文稿导出', icon: AudioLines, keywords: '转写 音频 视频 语音 字幕 ASR', group: '工作空间' },
  { key: 'progress', label: '采集进度', description: '运行状态与任务管理', icon: ListTodo, keywords: '任务 进度 运行 取消', group: '任务与记录' },
  { key: 'history', label: '历史记录', description: '操作记录与数据追溯', icon: History, keywords: '历史 操作 记录 追溯', group: '任务与记录' },
  { key: 'downloads', label: '设备下载', description: '服务器媒体保存到本机', icon: HardDriveDownload, keywords: '下载 设备 媒体 文件 ZIP', group: '任务与记录' },
  { key: 'dashboard', label: '运行总览', description: '任务、采集与系统状态', icon: LayoutDashboard, keywords: '总览 控制台 状态 统计', group: '任务与记录' },
]

const settingsItem = { key: 'settings' as const, label: '设置', description: 'API、Cookie 与桌面版', icon: Settings, keywords: '设置 配置 API 模型 Cookie' }

function Brand() {
  return (
    <div className="flex h-20 items-center gap-3 px-5">
      <div className="grid size-10 place-items-center rounded-xl bg-emerald-400 text-emerald-950 shadow-lg shadow-emerald-950/20"><Activity className="size-5" strokeWidth={2.4} /></div>
      <div>
        <div className="text-[15px] font-semibold tracking-tight text-white">douyin_get</div>
        <div className="mt-0.5 text-[11px] text-slate-400">直播与内容工作台</div>
      </div>
    </div>
  )
}

function Navigation({ page, onNavigate }: { page: PageKey; onNavigate: (page: PageKey) => void }) {
  const renderItem = (item: typeof navigation[number] | typeof settingsItem) => {
    const Icon = item.icon
    const selected = page === item.key
    return (
      <button
        key={item.key}
        type="button"
        aria-current={page === item.key ? 'page' : undefined}
        onClick={() => onNavigate(item.key)}
        className={cn('group mx-3 flex w-[calc(100%-24px)] items-center gap-3 rounded-lg px-3 py-2.5 text-left text-[13px] text-slate-400 transition-colors hover:bg-white/6 hover:text-white', selected && 'bg-emerald-400/10 text-emerald-300 hover:bg-emerald-400/12 hover:text-emerald-200')}
      >
        <Icon className={cn('size-[17px]', selected && 'text-emerald-400')} />
        <span className="flex-1">{item.label}</span>
        {selected && <span className="size-1.5 rounded-full bg-emerald-400" />}
      </button>
    )
  }
  return (
    <div className="flex h-full flex-col bg-[#101b1d]">
      <Brand />
      <nav className="flex-1 overflow-y-auto pb-4" aria-label="主导航">
        {(['工作空间', '任务与记录'] as const).map(group => (
          <div key={group} className="pt-4 pb-2">
            <div className="px-6 pb-2 text-[10px] font-semibold tracking-[0.16em] text-slate-500 uppercase">{group}</div>
            <div className="space-y-1">{navigation.filter(item => item.group === group).map(renderItem)}</div>
          </div>
        ))}
      </nav>
      <div className="border-t border-white/8 py-3">{renderItem(settingsItem)}</div>
    </div>
  )
}

function HelpDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85vh] overflow-y-auto overflow-x-hidden sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>使用说明</DialogTitle>
          <DialogDescription>从配置凭证到采集、转写与导出，按下面的顺序开始。</DialogDescription>
        </DialogHeader>
        <div className="space-y-5 text-sm leading-6">
          <section><h3 className="mb-2 font-semibold">首次使用</h3><ol className="list-decimal space-y-2 pl-5 text-muted-foreground"><li>在「设置 → Cookie 管理」配置主站或直播站 Cookie。</li><li>云端转写或 AI 洞察需要在「设置 → API 配置」添加模型。</li><li>按任务选择作品采集、直播工作台或文件转写，再到任务与记录查看进度。</li></ol></section>
          <section><h3 className="mb-2 font-semibold">服务器文件与当前设备</h3><p className="text-muted-foreground">输出目录属于运行服务的电脑。需要保存到当前电脑或手机时，请使用「任务与记录 → 设备下载」，支持单文件下载与 ZIP 打包。</p></section>
          <section><h3 className="mb-2 font-semibold">直播结果</h3><p className="text-muted-foreground">实时文稿可在直播间直接导出；结束场次在「历史场次」中下载 TXT、Markdown、SRT 或弹幕 CSV。长期守候关闭网页后仍会运行，需手动暂停或删除。</p></section>
          <section><h3 className="mb-2 font-semibold">隐私与费用</h3><p className="text-muted-foreground">云端转写和 AI 精析都需要明确确认。AI 精析只发送昵称脱敏的抽样弹幕，标注结果不落盘；调用云服务可能产生费用。</p></section>
        </div>
        <div className="flex items-center justify-between border-t pt-4 text-xs text-muted-foreground"><span>按 Esc 可关闭</span><a className="underline underline-offset-4" href="/legacy">打开旧版界面</a></div>
      </DialogContent>
    </Dialog>
  )
}

export function AppShell({ page, onNavigate, children }: { page: PageKey; onNavigate: (page: PageKey) => void; children: ReactNode }) {
  const [mobileOpen, setMobileOpen] = useState(false)
  const [helpOpen, setHelpOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [authRequired, setAuthRequired] = useState(false)
  const { resolvedTheme, setTheme } = useTheme()
  const current = [...navigation, settingsItem].find(item => item.key === page) || navigation[0]
  const results = useMemo(() => {
    const normalized = query.trim().toLowerCase()
    if (!normalized) return []
    return [...navigation, settingsItem].filter(item => `${item.label} ${item.description} ${item.keywords}`.toLowerCase().includes(normalized))
  }, [query])
  useEffect(() => {
    api<{ required: boolean }>('/auth/session', { silentAuth: true }).then(response => setAuthRequired(Boolean(response.data?.required))).catch(() => {})
  }, [])
  const navigate = (next: PageKey) => {
    onNavigate(next)
    setMobileOpen(false)
    setQuery('')
  }
  const logout = async () => {
    try {
      await api('/auth/logout', { method: 'POST' })
      window.location.replace('/login')
    } catch { toast.error('退出失败，请重试') }
  }
  return (
    <div className="min-h-screen bg-background">
      <aside className="fixed inset-y-0 left-0 z-40 hidden w-60 lg:block"><Navigation page={page} onNavigate={navigate} /></aside>
      <div className="lg:pl-60">
        <header className="sticky top-0 z-30 flex h-16 items-center gap-3 border-b bg-background/90 px-4 backdrop-blur-xl sm:px-6">
          <Sheet open={mobileOpen} onOpenChange={setMobileOpen}>
            <SheetTrigger asChild><Button variant="ghost" size="icon" className="lg:hidden" aria-label="打开导航菜单"><Menu /></Button></SheetTrigger>
            <SheetContent side="left" className="w-64 border-0 p-0" showCloseButton={false}><Navigation page={page} onNavigate={navigate} /></SheetContent>
          </Sheet>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2 text-sm"><span className="hidden text-muted-foreground sm:inline">{'group' in current ? current.group : '系统'}</span><ChevronRight className="hidden size-3 text-muted-foreground sm:block" /><span className="truncate font-medium">{current.label}</span></div>
            <div className="hidden text-xs text-muted-foreground sm:block">{current.description}</div>
          </div>
          <div className="relative hidden w-64 md:block">
            <Search className="pointer-events-none absolute top-2.5 left-3 size-4 text-muted-foreground" />
            <Input value={query} onChange={event => setQuery(event.target.value)} onKeyDown={event => { if (event.key === 'Enter' && results[0]) navigate(results[0].key) }} placeholder="搜索功能…" className="pl-9" aria-label="搜索功能" />
            {query && <div className="absolute top-11 right-0 left-0 overflow-hidden rounded-xl border bg-popover p-1 shadow-lg">{results.length ? results.map(item => <button key={item.key} className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left text-sm hover:bg-muted" onClick={() => navigate(item.key)}><item.icon className="size-4 text-muted-foreground" /><span>{item.label}</span></button>) : <p className="p-3 text-xs text-muted-foreground">没有匹配功能</p>}</div>}
          </div>
          <Badge variant="outline" className="hidden border-emerald-500/20 bg-emerald-500/8 font-normal text-emerald-700 xl:inline-flex dark:text-emerald-400"><span className="mr-1.5 size-1.5 rounded-full bg-emerald-500" />本地服务</Badge>
          <Button variant="ghost" size="icon" aria-label="使用说明" onClick={() => setHelpOpen(true)}><CircleHelp /></Button>
          <Button variant="ghost" size="icon" aria-label={resolvedTheme === 'dark' ? '切换到浅色模式' : '切换到深色模式'} onClick={() => setTheme(resolvedTheme === 'dark' ? 'light' : 'dark')}><Sun className="hidden dark:block" /><Moon className="dark:hidden" /></Button>
          {authRequired && <Button variant="ghost" size="icon" aria-label="退出登录" onClick={logout}><LogOut /></Button>}
        </header>
        <main className={cn('mx-auto w-full max-w-[1600px] p-4 sm:p-6 lg:p-8', page === 'live' && 'max-w-none p-0 sm:p-0 lg:p-0')}>{children}</main>
      </div>
      <HelpDialog open={helpOpen} onOpenChange={setHelpOpen} />
    </div>
  )
}
