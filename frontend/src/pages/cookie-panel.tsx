import { useEffect, useState } from 'react'
import { KeyRound, ShieldCheck } from 'lucide-react'
import { toast } from '@/lib/toast'
import { EmptyState, ErrorState, Field, LoadingState, RefreshButton, StatusBadge } from '@/components/common'
import { Button } from '@/components/ui/button'
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Textarea } from '@/components/ui/textarea'
import { api, readableError } from '@/lib/api'

type CookieInfo = { cookies?: Array<{ name?: string; expires?: string; domain?: string }>; expiry?: string; dy_cookie_count?: number; dy_live_cookie_count?: number; browser_login_available?: boolean; browser_login_message?: string; message?: string }

export function CookiePanel() {
  const [info, setInfo] = useState<CookieInfo | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<unknown>(null)
  const [main, setMain] = useState('')
  const [live, setLive] = useState('')
  const [saving, setSaving] = useState(false)
  const [loginBusy, setLoginBusy] = useState(false)
  const localBrowser = ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname)
  const canLogin = Boolean(info?.browser_login_available && localBrowser)
  const load = async () => {
    try { const response = await api<CookieInfo>('/api/cookie/list'); setInfo(response.data || {}); setError(null) } catch (reason) { setError(reason) } finally { setLoading(false) }
  }
  useEffect(() => { void load() }, [])
  const importCookies = async () => {
    if (!main.trim() && !live.trim()) return void toast.error('请至少填写主站或直播站 Cookie')
    setSaving(true)
    try { await api('/api/cookie/import', { method: 'POST', body: JSON.stringify({ dy_cookies: main.trim(), dy_live_cookies: live.trim() }) }); setMain(''); setLive(''); toast.success('Cookie 已保存'); await load() } catch (reason) { toast.error(`保存失败：${readableError(reason)}`) } finally { setSaving(false) }
  }
  const login = async () => {
    if (!canLogin || loginBusy) return
    setLoginBusy(true); toast.info('正在打开本机浏览器，请在窗口中完成抖音登录')
    try { const response = await api<{ cookie_count?: number }>('/api/cookie/login', { method: 'POST', timeout: 600_000 }); toast.success(`登录成功，已捕获 ${response.data.cookie_count || 0} 个 Cookie`); await load() } catch (reason) { toast.error(`登录失败：${readableError(reason)}`) } finally { setLoginBusy(false) }
  }
  const expiry = info?.expiry ? new Date(String(info.expiry).replace(' ', 'T')) : null
  const expired = expiry && !Number.isNaN(expiry.getTime()) && expiry.getTime() < Date.now()
  const soon = expiry && !expired && expiry.getTime() - Date.now() < 7 * 86400000
  return <div className="space-y-5">
    <Card><CardHeader className="border-b"><CardTitle>当前状态</CardTitle><CardDescription>状态按保存的有效期估算，实际有效性以采集结果为准</CardDescription><CardAction><div className="flex gap-2">{canLogin && <Button size="sm" disabled={loginBusy || saving} onClick={login}><KeyRound />{loginBusy ? '登录中…' : expired ? '重新登录' : '本机浏览器登录'}</Button>}<RefreshButton onClick={load} loading={loading} /></div></CardAction></CardHeader><CardContent>
      {loading && !info ? <LoadingState /> : error && !info ? <ErrorState error={error} retry={load} /> : info?.cookies?.length ? <div className="grid gap-4 sm:grid-cols-3"><div className="rounded-xl bg-muted/40 p-4"><p className="text-xs text-muted-foreground">已配置 Cookie</p><p className="mt-2 font-medium">主站 {info.dy_cookie_count || 0} 个 / 直播站 {info.dy_live_cookie_count || 0} 个</p></div><div className="rounded-xl bg-muted/40 p-4"><p className="text-xs text-muted-foreground">有效期</p><p className="mt-2 text-sm font-medium">{info.expiry || '未知'}{expired ? '（已过期）' : ''}</p></div><div className="rounded-xl bg-muted/40 p-4"><p className="text-xs text-muted-foreground">状态</p><div className="mt-2"><StatusBadge status={expired ? 'failed' : soon ? 'waiting' : 'success'} label={expired ? '已过期' : soon ? '即将过期' : '已配置'} /></div></div></div> : <EmptyState title={info?.message || 'Cookie 未配置'} description="可在本机通过浏览器登录，或在下方手动导入 Cookie。" className="min-h-28" />}
      <p className="mt-4 text-xs leading-5 text-muted-foreground">{canLogin ? '本机登录会打开运行此服务的电脑上的浏览器，也可在下方导入 Cookie。' : info?.browser_login_message || '远程访问请在下方导入 Cookie，服务无法打开你电脑上的浏览器。'}</p>
    </CardContent></Card>
    <div className="grid gap-5 xl:grid-cols-[1.2fr_1fr]">
      <Card><CardHeader className="border-b"><CardTitle>导入 Cookie</CardTitle><CardDescription>在你的浏览器中登录抖音后，将 Cookie 保存到当前服务</CardDescription></CardHeader><CardContent><form className="space-y-4" autoComplete="off" onSubmit={event => { event.preventDefault(); void importCookies() }}><Field label="主站 Cookie"><Textarea rows={4} value={main} onChange={event => setMain(event.target.value)} maxLength={32768} spellCheck={false} placeholder="name=value; name2=value2" /></Field><Field label="直播站 Cookie"><Textarea rows={4} value={live} onChange={event => setLive(event.target.value)} maxLength={32768} spellCheck={false} placeholder="name=value; name2=value2" /></Field><p className="text-xs leading-5 text-muted-foreground">至少填写一项，留空会保留该站已有配置。保存后输入框自动清空，页面不会回显 Cookie 值。</p><details className="rounded-lg bg-muted/30 p-3 text-sm"><summary className="cursor-pointer">如何获取 Cookie？</summary><ol className="mt-3 list-decimal space-y-2 pl-5 text-xs leading-5 text-muted-foreground"><li>在电脑浏览器打开抖音主站或直播站并完成登录。</li><li>按 F12 打开开发者工具，切到「网络 / Network」，再刷新页面。</li><li>选中对应域名请求，在请求标头中复制完整 Cookie 值。</li></ol></details><Button type="submit" disabled={saving || loginBusy}><ShieldCheck />{saving ? '保存中…' : '保存 Cookie'}</Button></form></CardContent></Card>
      <Card><CardHeader className="border-b"><CardTitle>Cookie 列表</CardTitle><CardDescription>仅展示名称、有效期与域名，不展示 Cookie 值</CardDescription></CardHeader><CardContent>{info?.cookies?.length ? <div className="overflow-x-auto"><Table><TableHeader><TableRow><TableHead>名称</TableHead><TableHead>有效期</TableHead><TableHead>域名</TableHead></TableRow></TableHeader><TableBody>{info.cookies.slice(0, 20).map((cookie, index) => <TableRow key={`${cookie.name}-${index}`}><TableCell className="max-w-36 truncate font-mono text-xs">{cookie.name || '—'}</TableCell><TableCell className="text-xs">{cookie.expires || '会话'}</TableCell><TableCell className="max-w-36 truncate text-xs text-muted-foreground">{cookie.domain || '—'}</TableCell></TableRow>)}</TableBody></Table>{info.cookies.length > 20 && <p className="mt-3 text-xs text-muted-foreground">仅显示前 20 条，共 {info.cookies.length} 条</p>}</div> : <EmptyState title="暂无 Cookie 数据" className="min-h-28" />}</CardContent></Card>
    </div>
  </div>
}
