import { useEffect, useState } from 'react'
import { Check, ChevronRight, KeyRound, LoaderCircle, Plus, RefreshCw, Save, Trash2, X } from 'lucide-react'
import { toast } from '@/lib/toast'
import { CheckControl, EmptyState, Field, SelectControl, notifyError } from '@/components/common'
import { Button } from '@/components/ui/button'
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { api } from '@/lib/api'
import type { ApiProfile } from '@/types'

type Model = ApiProfile['models'][number]
type Preset = { preset_id: string; name: string; description?: string; installed?: boolean; enabled?: boolean; key_configured?: boolean; key_label?: string; key_help_url?: string; pricing_hint?: string; profile_id?: string; model_id?: string; label?: string; connection_id?: string; connection_options?: Array<{ id: string; label: string; key_configured?: boolean; key_help_url?: string; pricing_hint?: string }> }
type Draft = { name: string; provider: string; protocol: string; base_url: string; api_key: string; capabilities: string[]; enabled: boolean; models: Model[]; default_model_id?: string }
const emptyDraft: Draft = { name: '', provider: 'openai_compatible', protocol: 'chat_completions', base_url: '', api_key: '', capabilities: ['live_insight'], enabled: true, models: [], default_model_id: '' }
const capabilityLabels = { live_insight: '直播 AI 洞察', transcribe_cloud: '音频云转写', live_transcribe_cloud: '直播云转写' }

export function ApiSettingsPanel() {
  const [profiles, setProfiles] = useState<ApiProfile[]>([])
  const [presets, setPresets] = useState<Preset[]>([])
  const [currentId, setCurrentId] = useState('')
  const [draft, setDraft] = useState<Draft>(emptyDraft)
  const [dirty, setDirty] = useState(false)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState('')
  const [presetTarget, setPresetTarget] = useState<Preset | null>(null)
  const [presetKey, setPresetKey] = useState('')
  const [mimoConnection, setMimoConnection] = useState('')
  const [mimoKey, setMimoKey] = useState('')
  const load = async () => {
    setLoading(true)
    try {
      const [profileResponse, presetResponse] = await Promise.all([api<ApiProfile[]>('/api/settings/api-profiles'), api<{ items?: Preset[] }>('/api/settings/api-profiles/presets', { silentAuth: true })])
      const list = Array.isArray(profileResponse.data) ? profileResponse.data : []
      setProfiles(list); setPresets(presetResponse.data.items || [])
      const presetList = presetResponse.data.items || []
      const mimo = presetList.find(item => item.preset_id === 'mimo_asr')
      if (mimo) setMimoConnection(current => current || mimo.connection_id || mimo.connection_options?.[0]?.id || '')
      if (!dirty) {
        const selected = list.find(item => item.profile_id === currentId) || list[0]
        if (selected) selectProfile(selected, true); else { setCurrentId(''); setDraft(emptyDraft) }
      }
    } catch (error) { notifyError('加载 API 配置失败', error) } finally { setLoading(false) }
  }
  useEffect(() => { void load() }, [])
  function selectProfile(profile: ApiProfile, force = false) {
    if (!force && dirty && currentId === profile.profile_id) return
    if (!force && dirty && !window.confirm('当前 API 修改尚未保存，确定放弃并切换配置吗？')) return
    setCurrentId(profile.profile_id); setDirty(false)
    setDraft({ name: profile.name, provider: profile.provider, protocol: profile.protocol, base_url: profile.base_url || '', api_key: '', capabilities: [...(profile.capabilities || [])], enabled: profile.enabled, models: (profile.models || []).map(model => ({ ...model })), default_model_id: profile.default_model_id || '' })
  }
  const newProfile = () => {
    if (dirty && !window.confirm('当前 API 修改尚未保存，确定放弃并新建配置吗？')) return
    setCurrentId(''); setDraft(emptyDraft); setDirty(false)
  }
  const update = <K extends keyof Draft>(key: K, value: Draft[K]) => { setDraft(current => ({ ...current, [key]: value })); setDirty(true) }
  const updateModel = (index: number, key: keyof Model, value: string | boolean) => { setDraft(current => ({ ...current, models: current.models.map((model, position) => position === index ? { ...model, [key]: value } : model) })); setDirty(true) }
  const currentProfile = profiles.find(item => item.profile_id === currentId)
  const locked = Boolean(currentProfile?.preset_id)
  const changeProvider = (provider: string) => {
    setDraft(current => ({ ...current, provider, protocol: provider === 'dashscope' ? 'qwen_audio_sse' : 'chat_completions', base_url: provider === 'dashscope' && !current.base_url ? 'https://dashscope.aliyuncs.com' : current.base_url, capabilities: provider === 'dashscope' ? [...new Set([...current.capabilities, 'transcribe_cloud', 'live_transcribe_cloud'])] : current.capabilities }))
    setDirty(true)
  }
  const save = async () => {
    if (!draft.name.trim()) return void toast.error('API 名称不能为空')
    if (!draft.models.length || draft.models.some(model => !model.model_id.trim())) return void toast.error('模型 ID 不能为空')
    if (!draft.capabilities.length) return void toast.error('请至少选择一个使用场景')
    setBusy('save')
    try {
      const originalDefault = currentProfile?.default_model_id
      const payload: Record<string, unknown> = { name: draft.name.trim(), provider: draft.provider, protocol: draft.protocol, base_url: draft.base_url.trim(), models: draft.models, default_model_id: draft.models.some(model => model.model_id === originalDefault) ? originalDefault : draft.models.find(model => model.enabled !== false)?.model_id || '', capabilities: draft.capabilities, enabled: currentProfile?.enabled ?? true }
      if (!currentId || draft.api_key.trim()) payload.credentials = { api_key: draft.api_key.trim() }
      const response = await api<{ profile_id: string }>(currentId ? `/api/settings/api-profiles/${encodeURIComponent(currentId)}` : '/api/settings/api-profiles', { method: currentId ? 'PATCH' : 'POST', body: JSON.stringify(payload) })
      setCurrentId(response.data.profile_id); setDirty(false); setDraft(current => ({ ...current, api_key: '' })); toast.success('API 配置已保存'); await load()
    } catch (error) { notifyError('保存失败', error) } finally { setBusy('') }
  }
  const remove = async () => {
    if (!currentId || !window.confirm('确定删除该 API 配置吗？')) return
    setBusy('delete'); try { await api(`/api/settings/api-profiles/${encodeURIComponent(currentId)}`, { method: 'DELETE' }); setCurrentId(''); setDirty(false); toast.success('API 配置已删除'); await load() } catch (error) { notifyError('删除失败', error) } finally { setBusy('') }
  }
  const discover = async () => {
    if (!draft.base_url.trim() || !draft.api_key.trim()) return void toast.error('请先填写 API URL 和 API Key')
    setBusy('discover'); try { const response = await api<{ models?: Model[] }>('/api/settings/api-models/discover', { method: 'POST', body: JSON.stringify({ provider: draft.provider, protocol: draft.protocol, base_url: draft.base_url.trim(), credentials: { api_key: draft.api_key.trim() } }) }); const discovered = response.data.models || []; setDraft(current => ({ ...current, models: [...current.models, ...discovered.filter(item => !current.models.some(model => model.model_id === item.model_id)).map(item => ({ ...item, source: 'discovered', enabled: true }))] })); setDirty(true); toast.success(`获取到 ${discovered.length} 个可用模型`) } catch (error) { notifyError('获取模型失败', error) } finally { setBusy('') }
  }
  const test = async () => {
    if (!currentId) return
    setBusy('test'); try { const response = await api<{ message?: string; ok?: boolean }>(`/api/settings/api-profiles/${encodeURIComponent(currentId)}/test`, { method: 'POST', body: JSON.stringify({ model_id: draft.models.find(model => model.enabled !== false)?.model_id || '' }) }); toast.success(response.data.message || '连接测试成功') } catch (error) { notifyError('连接测试失败', error) } finally { setBusy('') }
  }
  const savePresetKey = async () => {
    if (!presetTarget || !presetKey.trim()) return void toast.error('API Key 不能为空')
    setBusy('preset'); try { await api(`/api/settings/api-profiles/presets/${encodeURIComponent(presetTarget.preset_id)}`, { method: 'POST', body: JSON.stringify({ api_key: presetKey.trim() }) }); toast.success(`${presetTarget.name} 已保存`); setPresetTarget(null); setPresetKey(''); await load() } catch (error) { notifyError('保存预设失败', error) } finally { setBusy('') }
  }
  const mimo = presets.find(item => item.preset_id === 'mimo_asr')
  const mimoOption = mimo?.connection_options?.find(item => item.id === mimoConnection)
  const saveMimo = async () => {
    if (!mimoOption) return
    const key = mimoKey.trim()
    if (!key && !mimoOption.key_configured) return void toast.error('请填写所选计费方式的 API Key')
    if (key && mimoOption.id !== 'pay_as_you_go' && !/^(tp-|ttp-)/.test(key)) return void toast.error('API Key 与计费方式不匹配')
    setBusy('mimo'); try { await api('/api/settings/api-profiles/presets/mimo_asr', { method: 'POST', body: JSON.stringify({ connection_id: mimoOption.id, api_key: key }) }); setMimoKey(''); toast.success('MiMo 配置已保存'); await load() } catch (error) { notifyError('MiMo 保存失败', error) } finally { setBusy('') }
  }
  return <>
    {presets.length > 0 && <div className="mb-5 space-y-3">{presets.map(preset => preset.preset_id === 'mimo_asr' ? <Card key={preset.preset_id}><CardHeader className="border-b"><CardTitle>{preset.name}</CardTitle><CardDescription>文件转写与直播转写共用此配置。当前：{preset.label} · {preset.installed ? preset.key_configured ? '已就绪' : '缺 API Key' : '未配置'}</CardDescription></CardHeader><CardContent><div className="grid gap-4 sm:grid-cols-2"><Field label="计费方式与区域"><SelectControl value={mimoConnection} onValueChange={value => { setMimoConnection(value); setMimoKey('') }}>{preset.connection_options?.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}</SelectControl></Field><Field label="API Key" hint={mimoOption?.key_configured ? '此方式已保存 Key，留空即可切换使用；填写可替换' : mimoOption?.pricing_hint}><Input type="password" value={mimoKey} onChange={event => setMimoKey(event.target.value)} autoComplete="new-password" maxLength={300} placeholder={mimoOption?.key_configured ? '已保存，留空沿用' : '请输入所选方式的 API Key'} /></Field></div><div className="mt-4 flex flex-wrap items-center gap-3"><Button onClick={saveMimo} disabled={busy === 'mimo'}><KeyRound />{busy === 'mimo' ? '保存中…' : '保存 MiMo 配置'}</Button>{mimoOption?.key_help_url && <a href={mimoOption.key_help_url} target="_blank" rel="noopener noreferrer" className="text-sm underline underline-offset-4">获取 API Key</a>}</div></CardContent></Card> : <Card key={preset.preset_id} size="sm"><CardContent className="flex items-center gap-4"><div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><span className="font-medium">{preset.name}</span><span className={`rounded-full px-2 py-0.5 text-xs ${preset.installed && preset.key_configured ? 'bg-emerald-500/10 text-emerald-700' : 'bg-muted text-muted-foreground'}`}>{preset.installed ? preset.key_configured ? '已就绪' : '缺 API Key' : '未安装'}</span></div><p className="mt-1 text-xs text-muted-foreground">{preset.description}{preset.pricing_hint && ` · ${preset.pricing_hint}`}</p></div><Button variant="outline" size="sm" onClick={() => { setPresetTarget(preset); setPresetKey('') }}>{preset.installed ? '更新 API Key' : '添加并填 Key'}</Button></CardContent></Card>)}</div>}
    <div className="grid gap-5 xl:grid-cols-[300px_1fr]">
      <Card className="self-start"><CardHeader className="border-b"><CardTitle>API 配置</CardTitle><CardDescription>{profiles.length} 个服务</CardDescription><CardAction><Button size="sm" onClick={newProfile}><Plus />新增 API</Button></CardAction></CardHeader><CardContent>{loading && !profiles.length ? <p className="py-8 text-center text-sm text-muted-foreground">正在加载…</p> : profiles.length ? <div className="space-y-2">{profiles.map(profile => <button key={profile.profile_id} type="button" className={`flex w-full items-center gap-3 rounded-xl border p-3 text-left transition-colors ${currentId === profile.profile_id ? 'border-primary/40 bg-primary/5' : 'hover:bg-muted/50'}`} onClick={() => selectProfile(profile)}><div className="min-w-0 flex-1"><div className="flex items-center gap-2"><span className="truncate text-sm font-medium">{profile.name}</span>{profile.preset_id && <span className="text-[10px] text-muted-foreground">预设</span>}</div><p className="mt-1 text-xs text-muted-foreground">{profile.provider} · {profile.models.length} 个模型</p></div><span className={`size-2 rounded-full ${profile.enabled ? 'bg-emerald-500' : 'bg-muted-foreground/40'}`} /><ChevronRight className="size-4 text-muted-foreground" /></button>)}</div> : <EmptyState title="暂无 API 配置" description="点击新增 API，或使用上方一键预设。" className="min-h-28" />}</CardContent></Card>
      <Card><CardHeader className="border-b"><CardTitle>{currentProfile?.name || '新增 API'}</CardTitle><CardDescription>凭证只保存在本机，不会在列表接口中回显</CardDescription><CardAction><div className="flex gap-2"><Button variant="outline" size="sm" disabled={!currentId || busy === 'test'} onClick={test}>{busy === 'test' ? <LoaderCircle className="animate-spin" /> : <Check />}测试连接</Button>{!locked && <Button size="sm" disabled={busy === 'save'} onClick={save}><Save />{busy === 'save' ? '保存中…' : '保存'}</Button>}</div></CardAction></CardHeader><CardContent className="space-y-5">
        {locked && <p className="rounded-lg bg-amber-500/10 p-3 text-xs leading-5 text-amber-800 dark:text-amber-300">预设配置的端点、协议和模型不可修改；API Key 请使用上方预设卡片更新。</p>}
        <div className="grid gap-4 sm:grid-cols-2"><Field label="API 名称"><Input value={draft.name} disabled={locked} maxLength={100} onChange={event => update('name', event.target.value)} placeholder="例如：生产环境 OpenAI" /></Field><Field label="提供商"><SelectControl value={draft.provider} disabled={locked} onValueChange={changeProvider}><option value="openai_compatible">OpenAI 兼容</option><option value="dashscope">DashScope（阿里云）</option><option value="custom">自定义</option></SelectControl></Field><Field label="协议"><SelectControl value={draft.protocol} disabled={locked} onValueChange={value => update('protocol', value)}><option value="chat_completions">Chat Completions</option><option value="qwen_audio_sse">qwen 音频（DashScope）</option></SelectControl></Field><Field label="API URL"><Input value={draft.base_url} disabled={locked} maxLength={500} onChange={event => update('base_url', event.target.value)} placeholder="https://api.example.com/v1" /></Field></div>
        {!locked && <Field label="API Key" hint="编辑时留空则保留已保存的 Key"><Input type="password" value={draft.api_key} onChange={event => update('api_key', event.target.value)} autoComplete="new-password" placeholder="留空则保留已保存的 Key" /></Field>}
        <Field label="使用场景"><div className="flex flex-wrap gap-x-6 gap-y-3 rounded-xl border p-4">{Object.entries(capabilityLabels).map(([value, label]) => <CheckControl key={value} checked={draft.capabilities.includes(value)} disabled={locked} onCheckedChange={checked => update('capabilities', checked ? [...new Set([...draft.capabilities, value])] : draft.capabilities.filter(item => item !== value))} label={label} />)}</div></Field>
        <div><div className="mb-3 flex flex-wrap items-center justify-between gap-3"><div><h3 className="text-sm font-medium">模型</h3><p className="mt-1 text-xs text-muted-foreground">填写 Key 和 URL 后可获取模型，也可手动添加</p></div><div className="flex gap-2"><Button variant="outline" size="sm" disabled={locked || busy === 'discover'} onClick={discover}>{busy === 'discover' ? <LoaderCircle className="animate-spin" /> : <RefreshCw />}获取可用模型</Button><Button variant="ghost" size="sm" disabled={locked} onClick={() => { setDraft(current => ({ ...current, models: [...current.models, { model_id: '', display_name: '', source: 'custom', enabled: true, capabilities: [] }] })); setDirty(true) }}><Plus />添加模型</Button></div></div><div className="space-y-2">{draft.models.length ? draft.models.map((model, index) => <div key={index} className="grid gap-2 rounded-xl border p-3 sm:grid-cols-[1fr_1fr_auto_auto]"><Input value={model.model_id} disabled={locked} onChange={event => updateModel(index, 'model_id', event.target.value)} placeholder="模型 ID（必填）" /><Input value={model.display_name || ''} disabled={locked} onChange={event => updateModel(index, 'display_name', event.target.value)} placeholder="显示名称（可选）" /><CheckControl checked={model.enabled !== false} disabled={locked} onCheckedChange={checked => updateModel(index, 'enabled', checked)} label="启用" /><Button variant="ghost" size="icon" disabled={locked} aria-label="删除模型" onClick={() => { setDraft(current => ({ ...current, models: current.models.filter((_, position) => position !== index) })); setDirty(true) }}><X /></Button></div>) : <EmptyState title="尚未添加模型" className="min-h-24" />}</div></div>
        {currentId && <div className="border-t pt-4"><Button variant="destructive" size="sm" disabled={busy === 'delete'} onClick={remove}><Trash2 />{busy === 'delete' ? '删除中…' : '删除 API'}</Button></div>}
      </CardContent></Card>
    </div>
    <Dialog open={Boolean(presetTarget)} onOpenChange={open => { if (!open) setPresetTarget(null) }}><DialogContent><DialogHeader><DialogTitle>{presetTarget?.name} · 配置 API Key</DialogTitle><DialogDescription>端点、协议与模型由预设自动填写，只需填写 Key。</DialogDescription></DialogHeader><Field label={presetTarget?.key_label || 'API Key'}><Input type="password" value={presetKey} onChange={event => setPresetKey(event.target.value)} autoComplete="new-password" autoFocus /></Field>{presetTarget?.key_help_url && <a href={presetTarget.key_help_url} target="_blank" rel="noopener noreferrer" className="text-sm underline underline-offset-4">如何获取 API Key？</a>}<DialogFooter><Button variant="outline" onClick={() => setPresetTarget(null)}>取消</Button><Button disabled={busy === 'preset'} onClick={savePresetKey}>{busy === 'preset' ? '保存中…' : '保存'}</Button></DialogFooter></DialogContent></Dialog>
  </>
}
