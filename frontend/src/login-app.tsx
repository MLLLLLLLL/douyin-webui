import { useState } from 'react'
import { Activity, Eye, EyeOff, LoaderCircle, LockKeyhole, ShieldCheck } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'

export default function LoginApp() {
  const [password, setPassword] = useState('')
  const [show, setShow] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (busy || !password) return
    setBusy(true); setError('')
    const controller = new AbortController()
    const timer = window.setTimeout(() => controller.abort(), 15_000)
    try {
      const response = await fetch('/auth/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ password }), signal: controller.signal })
      if (!response.ok) {
        setError(response.status === 429 ? `尝试过于频繁，请在 ${response.headers.get('Retry-After') || '60'} 秒后重试。` : response.status === 401 ? '密码错误，请重新输入。' : '暂时无法登录，请稍后重试或联系管理员。')
        return
      }
      setPassword('')
      window.location.replace('/')
    } catch { setError('连接失败，请检查网络后重试。') } finally { window.clearTimeout(timer); setBusy(false) }
  }
  return <main className="relative grid min-h-screen place-items-center overflow-hidden bg-[#f3f7f6] p-5">
    <div className="pointer-events-none absolute -top-36 -right-28 size-[420px] rounded-full bg-emerald-200/30 blur-3xl" />
    <div className="pointer-events-none absolute -bottom-44 -left-32 size-[480px] rounded-full bg-cyan-200/25 blur-3xl" />
    <div className="relative w-full max-w-[420px]">
      <div className="mb-8 flex items-center justify-center gap-3"><div className="grid size-11 place-items-center rounded-2xl bg-[#102c28] text-emerald-300 shadow-lg"><Activity className="size-5" /></div><div><p className="font-semibold tracking-tight text-slate-800">douyin_get</p><p className="text-xs text-slate-500">直播与内容工作台</p></div></div>
      <Card className="gap-6 border-white/70 bg-white/90 py-8 shadow-2xl shadow-slate-900/8 backdrop-blur-xl"><CardHeader className="px-7 text-center sm:px-8"><div className="mx-auto mb-2 grid size-10 place-items-center rounded-full bg-emerald-500/10 text-emerald-700"><LockKeyhole className="size-4" /></div><CardTitle className="text-2xl font-semibold tracking-tight">验证身份</CardTitle><CardDescription className="mt-1 leading-6">请输入访问密码，进入直播与内容工作台。</CardDescription></CardHeader><CardContent className="px-7 sm:px-8"><form id="loginForm" className="space-y-5" onSubmit={submit}><div className="space-y-2"><Label htmlFor="password">访问密码</Label><div className="relative"><Input id="password" type={show ? 'text' : 'password'} value={password} onChange={event => setPassword(event.target.value)} autoComplete="current-password" maxLength={1024} placeholder="请输入访问密码" aria-invalid={Boolean(error)} aria-describedby="loginError" className="h-11 pr-12" autoFocus required /><Button type="button" variant="ghost" size="icon" className="absolute top-1 right-1" aria-label={show ? '隐藏密码' : '显示密码'} aria-pressed={show} onClick={() => setShow(value => !value)}>{show ? <EyeOff /> : <Eye />}</Button></div></div><p id="loginError" role="alert" aria-live="polite" className="min-h-5 text-xs text-destructive">{error}</p><Button type="submit" size="lg" className="h-11 w-full" disabled={busy || !password}>{busy ? <LoaderCircle className="animate-spin" /> : <ShieldCheck />}{busy ? '正在验证…' : '进入工作台'}</Button></form></CardContent></Card>
      <p className="mt-6 text-center text-xs text-slate-500">仅限授权人员访问 · 登录有效期 12 小时</p>
      <noscript><p className="mt-4 text-center text-sm text-red-600">请启用浏览器 JavaScript 后登录。</p></noscript>
    </div>
  </main>
}
