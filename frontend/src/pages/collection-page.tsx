import { useState, type ReactNode } from 'react'
import { ChevronDown, Download, ExternalLink, LoaderCircle, Search, Sparkles } from 'lucide-react'
import { toast } from '@/lib/toast'
import { CheckControl, EmptyState, Field, PageHeader, SelectControl, notifyError } from '@/components/common'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { api, downloadBlob } from '@/lib/api'
import { extractFirstUrl, extractUrls, formatDuration, safeDouyinUrl, toCsv } from '@/lib/format'
import type { PageKey } from '@/types'

type Mode = 'single' | 'user' | 'search' | 'deep'
type Work = { work_id?: string; aweme_id?: string; title?: string; author?: { nickname?: string }; digg_count?: number; like_count?: number; comment_count?: number; work_type?: string; work_url?: string }
type FormValue = string | boolean
const initialForm: Record<string, FormValue> = {
  singleUrl: '', singleQuality: 'auto', singleOutputDir: '', singleMedia: true, singleExcel: true, singleUnified: false,
  userUrl: '', userQuality: 'auto', userOutputDir: '', userMedia: true, userExcel: true, userUnified: false,
  searchQuery: '', searchSort: '0', searchTime: '0', searchNum: '20', searchDuration: '0', searchContentType: '0', searchRange: '0', searchQuality: 'auto', searchOutputDir: '', searchMedia: true, searchExcel: true, searchUnified: false,
  deepTargets: '', deepProfile: true, deepPosts: true, deepComments: false, deepReplies: false, deepMedia: true, deepQuality: 'auto', deepOutputDir: '',
}

export function CollectionPage({ onNavigate }: { onNavigate: (page: PageKey) => void }) {
  const [mode, setMode] = useState<Mode>('single')
  const [form, setForm] = useState(initialForm)
  const [busy, setBusy] = useState(false)
  const [results, setResults] = useState<Work[]>([])
  const [ran, setRan] = useState(false)
  const [hasMedia, setHasMedia] = useState(true)
  const value = (key: string) => String(form[key] ?? '')
  const checked = (key: string) => Boolean(form[key])
  const update = (key: string, next: FormValue) => setForm(current => ({ ...current, [key]: next }))
  const qualityOptions = <><option value="auto">自动</option><option value="highest">最高画质</option><option value="1080p">1080p</option><option value="720p">720p</option><option value="540p">540p</option><option value="lowest">最低画质</option></>
  const outputField = (prefix: string) => <Field label="服务器存储位置" hint="留空使用服务器默认目录；保存到当前设备请使用设备下载"><Input value={value(`${prefix}OutputDir`)} onChange={event => update(`${prefix}OutputDir`, event.target.value)} placeholder="留空使用默认目录" /></Field>
  const options = (prefix: string, unified = true) => <details className="rounded-xl border bg-muted/20 p-4"><summary className="flex cursor-pointer items-center gap-2 text-sm font-medium"><ChevronDown className="size-4" />画质、保存与导出选项</summary><div className="mt-5 grid gap-4 sm:grid-cols-2"><Field label="视频画质"><SelectControl value={value(`${prefix}Quality`)} onValueChange={next => update(`${prefix}Quality`, next)}>{qualityOptions}</SelectControl></Field>{outputField(prefix)}</div><div className="mt-4 flex flex-wrap gap-x-6 gap-y-3"><CheckControl checked={checked(`${prefix}Media`)} onCheckedChange={next => update(`${prefix}Media`, next)} label="采集媒体到服务器" />{prefix !== 'deep' && <CheckControl checked={checked(`${prefix}Excel`)} onCheckedChange={next => update(`${prefix}Excel`, next)} label="导出 Excel" />}{unified && prefix !== 'deep' && <CheckControl checked={checked(`${prefix}Unified`)} onCheckedChange={next => update(`${prefix}Unified`, next)} label="统一导出（SQLite + CSV）" />}</div></details>
  const pasteUrl = (event: React.ClipboardEvent<HTMLInputElement>, key: string) => {
    const text = event.clipboardData.getData('text')
    const url = extractFirstUrl(text)
    if (!url || url === text.trim()) return
    event.preventDefault()
    update(key, url)
    toast.info('已从分享文本中提取链接')
  }
  const buildPayload = (): Record<string, unknown> => {
    if (mode === 'single') return { work_url: value('singleUrl').trim(), save_media: checked('singleMedia'), save_excel: checked('singleExcel'), save_unified: checked('singleUnified'), video_quality: value('singleQuality'), output_dir: value('singleOutputDir').trim() }
    if (mode === 'user') return { user_url: value('userUrl').trim(), save_media: checked('userMedia'), save_excel: checked('userExcel'), save_unified: checked('userUnified'), video_quality: value('userQuality'), output_dir: value('userOutputDir').trim() }
    if (mode === 'search') return { query: value('searchQuery').trim(), sort_type: value('searchSort'), publish_time: value('searchTime'), require_num: Number(value('searchNum')), filter_duration: value('searchDuration'), content_type: value('searchContentType'), search_range: value('searchRange'), save_media: checked('searchMedia'), save_excel: checked('searchExcel'), save_unified: checked('searchUnified'), video_quality: value('searchQuality'), output_dir: value('searchOutputDir').trim() }
    const targets = [...new Set(value('deepTargets').split('\n').map(line => line.trim()).filter(Boolean).flatMap(line => { const urls = extractUrls(line); return urls.length ? urls : [line] }))]
    return { targets, crawl_profile: checked('deepProfile'), crawl_posts: checked('deepPosts'), crawl_comments: checked('deepComments'), crawl_replies: checked('deepReplies'), save_media: checked('deepMedia'), video_quality: value('deepQuality'), output_dir: value('deepOutputDir').trim() }
  }
  const start = async () => {
    if (busy) return
    const payload = buildPayload()
    if (mode === 'single' && !payload.work_url) return void toast.error('请填写作品链接')
    if (mode === 'user' && !payload.user_url) return void toast.error('请填写用户主页链接')
    if (mode === 'search' && !payload.query) return void toast.error('请填写搜索关键词')
    if (mode === 'search' && (!Number.isInteger(payload.require_num) || Number(payload.require_num) < 1 || Number(payload.require_num) > 200)) return void toast.error('采集数量需为 1–200 的整数')
    if (mode === 'deep') {
      const targets = payload.targets as string[]
      if (!targets.length) return void toast.error('请至少填写一个用户主页或作品链接')
      if (targets.length > 50) return void toast.error('每次最多采集 50 个目标')
      if (!payload.crawl_profile && !payload.crawl_posts && !payload.crawl_comments && !payload.crawl_replies) return void toast.error('请至少勾选一项采集内容')
    }
    setBusy(true)
    try {
      const endpoint = { single: '/api/data/fetch-single', user: '/api/data/fetch-user', search: '/api/data/fetch-search', deep: '/api/data/fetch-deep' }[mode]
      const response = await api<Record<string, unknown> | Work[]>(endpoint, { method: 'POST', body: JSON.stringify(payload), timeout: mode === 'deep' ? 30_000 : 600_000 })
      if (mode === 'deep') {
        const data = response.data as Record<string, unknown>
        toast.success(`深度采集任务已创建（${data.target_count || 0} 个目标）`)
        onNavigate('progress')
        return
      }
      const data = response.data as Record<string, unknown>
      const items = Array.isArray(response.data) ? response.data : Array.isArray(data.works) ? data.works as Work[] : []
      setResults(items)
      setHasMedia(Boolean(payload.save_media))
      setRan(true)
      const location = [data.excel_dir && `Excel：${data.excel_dir}`, data.media_dir && `媒体：${data.media_dir}`, data.output_dir && `保存到：${data.output_dir}`].filter(Boolean).join('；')
      toast.success(`${data.status === 'cancelled' ? '已取消采集，保留完成结果' : '采集完成'}${response.elapsed_sec ? `，用时 ${formatDuration(response.elapsed_sec)}` : ''}${location ? `，${location}` : ''}`)
    } catch (error) { notifyError('采集失败', error) } finally { setBusy(false) }
  }
  const exportResults = () => {
    if (!results.length) return
    downloadBlob(toCsv(['work_id', 'title', 'nickname', 'digg_count', 'comment_count', 'work_type'], results.map(item => [item.work_id || item.aweme_id, item.title, item.author?.nickname, item.digg_count ?? item.like_count, item.comment_count, item.work_type])), `采集结果_${Date.now()}.csv`, 'text/csv')
    toast.success('CSV 已交给浏览器下载')
  }
  const submitButton = <Button onClick={start} disabled={busy} className="min-w-32">{busy ? <LoaderCircle className="animate-spin" /> : mode === 'search' ? <Search /> : <Sparkles />}{busy ? (mode === 'search' ? '搜索中…' : '创建中…') : mode === 'deep' ? '创建深度采集任务' : mode === 'search' ? '开始搜索采集' : '开始采集'}</Button>
  const formCard = (children: ReactNode) => <Card><CardContent className="space-y-5 pt-1">{children}<details className="hidden" />{options(mode)}<div className="flex items-center justify-between gap-3"><p className="text-xs text-muted-foreground">耗时任务可在「采集进度」查看和取消</p>{submitButton}</div></CardContent></Card>
  return (
    <>
      <PageHeader eyebrow="Collection" title="作品采集" description="采集单条作品、用户主页、搜索结果或多层关联数据" />
      <Tabs value={mode} onValueChange={next => setMode(next as Mode)}>
        <TabsList className="mb-5 grid h-auto w-full grid-cols-2 p-1 sm:grid-cols-4"><TabsTrigger value="single">单条作品</TabsTrigger><TabsTrigger value="user">用户主页</TabsTrigger><TabsTrigger value="search">关键词搜索</TabsTrigger><TabsTrigger value="deep">深度采集</TabsTrigger></TabsList>
        <TabsContent value="single">{formCard(<Field label="作品链接"><Input value={value('singleUrl')} onPaste={event => pasteUrl(event, 'singleUrl')} onChange={event => update('singleUrl', event.target.value)} placeholder="https://www.douyin.com/video/xxxxx" autoFocus /></Field>)}</TabsContent>
        <TabsContent value="user">{formCard(<Field label="用户主页链接"><Input value={value('userUrl')} onPaste={event => pasteUrl(event, 'userUrl')} onChange={event => update('userUrl', event.target.value)} placeholder="https://www.douyin.com/user/xxxxx" /></Field>)}</TabsContent>
        <TabsContent value="search">{formCard(<><Field label="搜索关键词"><Input value={value('searchQuery')} onChange={event => update('searchQuery', event.target.value)} placeholder="输入关键词，例如：美食、旅行" /></Field><div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3"><Field label="排序方式"><SelectControl value={value('searchSort')} onValueChange={next => update('searchSort', next)}><option value="0">综合排序</option><option value="1">最多点赞</option><option value="2">最新发布</option></SelectControl></Field><Field label="发布时间"><SelectControl value={value('searchTime')} onValueChange={next => update('searchTime', next)}><option value="0">不限</option><option value="1">一天内</option><option value="7">一周内</option><option value="182">半年内</option></SelectControl></Field><Field label="采集数量"><Input type="number" min="1" max="200" value={value('searchNum')} onChange={event => update('searchNum', event.target.value)} /></Field><Field label="视频时长"><SelectControl value={value('searchDuration')} onValueChange={next => update('searchDuration', next)}><option value="0">不限</option><option value="1">1 分钟以下</option><option value="2">1–5 分钟</option><option value="3">5 分钟以上</option></SelectControl></Field><Field label="内容类型"><SelectControl value={value('searchContentType')} onValueChange={next => update('searchContentType', next)}><option value="0">不限</option><option value="1">视频</option><option value="2">图文</option></SelectControl></Field><Field label="搜索范围"><SelectControl value={value('searchRange')} onValueChange={next => update('searchRange', next)}><option value="0">不限</option><option value="1">最近看过</option><option value="2">未看过</option></SelectControl></Field></div></>)}</TabsContent>
        <TabsContent value="deep">{formCard(<><Field label="用户主页或作品链接" hint="每行一个，可粘贴包含链接的分享文本；最多 50 个，自动去重"><Textarea rows={5} value={value('deepTargets')} onChange={event => update('deepTargets', event.target.value)} placeholder="https://www.douyin.com/user/xxxxx&#10;https://www.douyin.com/video/xxxxx" /></Field><Field label="采集内容"><div className="grid gap-3 rounded-xl border p-4 sm:grid-cols-2"><CheckControl checked={checked('deepProfile')} onCheckedChange={next => update('deepProfile', next)} label="用户信息" /><CheckControl checked={checked('deepPosts')} onCheckedChange={next => update('deepPosts', next)} label="作品列表" /><CheckControl checked={checked('deepComments')} onCheckedChange={next => update('deepComments', next)} label="作品评论" /><CheckControl checked={checked('deepReplies')} onCheckedChange={next => update('deepReplies', next)} label="评论回复" /></div></Field></>)}</TabsContent>
      </Tabs>
      {ran && <Card className="mt-6"><CardHeader className="border-b"><CardTitle>本次采集结果</CardTitle><CardDescription>共 {results.length} 条，界面最多显示前 50 条</CardDescription><div className="col-start-2 row-span-2 row-start-1 flex gap-2"><Button variant="outline" size="sm" disabled={!results.length} onClick={exportResults}><Download />导出 CSV</Button>{hasMedia && results.length > 0 && <Button variant="outline" size="sm" onClick={() => onNavigate('downloads')}>下载媒体</Button>}</div></CardHeader><CardContent>{results.length ? <div className="overflow-x-auto"><Table><TableHeader><TableRow><TableHead>作品 ID</TableHead><TableHead>标题</TableHead><TableHead>作者</TableHead><TableHead>点赞</TableHead><TableHead>评论</TableHead><TableHead>类型</TableHead><TableHead /></TableRow></TableHeader><TableBody>{results.slice(0, 50).map((item, index) => <TableRow key={item.work_id || item.aweme_id || index}><TableCell className="max-w-36 truncate font-mono text-xs">{item.work_id || item.aweme_id || `item-${index}`}</TableCell><TableCell className="max-w-64 truncate" title={item.title}>{item.title || '—'}</TableCell><TableCell>{item.author?.nickname || '—'}</TableCell><TableCell className="tabular">{item.digg_count ?? item.like_count ?? '—'}</TableCell><TableCell className="tabular">{item.comment_count ?? '—'}</TableCell><TableCell>{item.work_type || '视频'}</TableCell><TableCell><Button asChild variant="ghost" size="sm"><a href={safeDouyinUrl(item.work_url)} target="_blank" rel="noopener noreferrer"><ExternalLink />打开</a></Button></TableCell></TableRow>)}</TableBody></Table></div> : <EmptyState title="本次采集没有返回作品" description="可检查链接或 Cookie 后重试，也可到历史记录查看任务详情。" />}</CardContent></Card>}
    </>
  )
}
