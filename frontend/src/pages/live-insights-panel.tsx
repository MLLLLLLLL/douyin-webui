import { useEffect, useState } from 'react'
import { BrainCircuit, Download, LoaderCircle, Play, Sparkles } from 'lucide-react'
import { toast } from '@/lib/toast'
import { CheckControl, EmptyState, SelectControl, StatusBadge } from '@/components/common'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Progress } from '@/components/ui/progress'
import { usePolling } from '@/hooks/use-polling'
import { api, downloadBlob, readableError } from '@/lib/api'
import type { ModelOption } from '@/types'

type Evidence = { message_time?: string; user?: string; text?: string }
type Topic = { name: string; kind?: string; count?: number; evidence?: Evidence[]; note?: string }
type Insight = { empty?: boolean; message?: string; monitor_id?: string; room_name?: string; generated_at?: string; method?: string; returned_count?: number; total_available?: number; is_truncated?: boolean; sample?: Record<string, number | string>; sentiment?: { positive_ratio?: number; neutral_ratio?: number; negative_ratio?: number; evidence?: { positive?: Evidence[]; negative?: Evidence[] } }; engagement?: Record<string, number>; topics?: Topic[]; highlights?: string[]; limitations?: string[]; confidence_label?: string }
type AiInsight = { summary?: { sentiment_overall?: string; sentiment_note?: string; topics?: Topic[]; highlights?: string[]; risks?: string[]; suggestions?: string[] }; ai_sentiment?: { positive_ratio?: number; neutral_ratio?: number; negative_ratio?: number }; disagreements?: Array<{ text?: string; rule_label?: string; llm_label?: string }>; method?: string; sampled_count?: number; labeled_count?: number; sample_window_start?: string; sample_window_end?: string; monitor_count?: number }
const encodeModel = (item: ModelOption) => JSON.stringify([item.profile_id, item.model_id])
const decodeModel = (value: string) => { try { const item = JSON.parse(value); return { profileId: item[0] || '', modelId: item[1] || '' } } catch { return { profileId: '', modelId: '' } } }
const number = (value: unknown) => Number(value) || 0

function EvidenceList({ items }: { items?: Evidence[] }) {
  if (!items?.length) return <p className="py-4 text-center text-xs text-muted-foreground">暂无证据</p>
  return <div className="space-y-2">{items.map((item, index) => <div key={index} className="rounded-lg bg-muted/35 p-3 text-xs leading-5"><span className="mr-2 font-mono text-muted-foreground">{item.message_time}</span><span className="mr-1 font-medium text-primary">{item.user || '观众'}</span>：{item.text}</div>)}</div>
}

export function LiveInsightsPanel({ monitorId }: { monitorId: string }) {
  const [data, setData] = useState<Insight | null>(null)
  const [aiData, setAiData] = useState<AiInsight | null>(null)
  const [busy, setBusy] = useState(false)
  const [aiBusy, setAiBusy] = useState(false)
  const [liveWatch, setLiveWatch] = useState(false)
  const [models, setModels] = useState<ModelOption[]>([])
  const [model, setModel] = useState('')
  const [consent, setConsent] = useState(false)
  const [topic, setTopic] = useState(0)
  useEffect(() => { void api<{ items?: ModelOption[] }>('/api/settings/model-options?capability=live_insight', { silentAuth: true }).then(response => { const items = response.data.items || []; setModels(items); if (items.length === 1) setModel(encodeModel(items[0])) }).catch(() => {}) }, [])
  useEffect(() => { setData(null); setAiData(null); setTopic(0); setLiveWatch(false); setConsent(false) }, [monitorId])
  const generate = async (silent = false) => {
    if (!monitorId || busy) return
    setBusy(true)
    try { const params = new URLSearchParams({ limit: '20000', monitor_id: monitorId }); const response = await api<Insight>(`/api/insights/live?${params}`, { silentAuth: silent }); setData(response.data); setTopic(0); if (!silent) toast.success(response.data.empty ? '暂无足够日志' : '洞察已生成') } catch (error) { if (!silent) toast.error(`洞察生成失败：${readableError(error)}`) } finally { setBusy(false) }
  }
  usePolling(() => generate(true), 5000, liveWatch && Boolean(monitorId))
  const generateAi = async () => {
    if (!monitorId || aiBusy) return
    if (!consent) return void toast.info('请先勾选「弹幕发送至云端 AI」')
    const selected = decodeModel(model)
    if (!selected.profileId) return void toast.error('请先选择已配置的 AI 模型')
    setAiBusy(true)
    try { const response = await api<AiInsight>('/api/insights/live/ai', { method: 'POST', body: JSON.stringify({ monitor_id: monitorId, limit: 20000, consent: true, api_profile_id: selected.profileId, api_model_id: selected.modelId }) }); setAiData(response.data); toast.success('AI 精析完成') } catch (error) { toast.error(`AI 精析失败：${readableError(error)}`) } finally { setAiBusy(false) }
  }
  const sentiment = data?.sentiment || {}
  const topics = data?.topics || []
  const sample = data?.sample || {}
  const evidence = topics[topic]?.evidence?.length ? topics[topic].evidence : sentiment.evidence?.positive
  const ratio = (value?: number) => Math.round((value || 0) * 100)
  const exportJson = () => { if (!data) return; downloadBlob(JSON.stringify(data, null, 2), `直播洞察_${data.monitor_id || 'all'}_${Date.now()}.json`, 'application/json'); toast.success('洞察 JSON 已导出') }
  const aiSection = (title: string, items?: Array<string | Topic>) => items?.length ? <div className="rounded-xl border bg-card p-4"><h3 className="mb-3 text-sm font-medium">{title}</h3><div className="space-y-2">{items.map((item, index) => <p key={index} className="rounded-lg bg-muted/35 p-3 text-sm leading-6">{typeof item === 'string' ? item : `${item.name}：${item.note || ''}`}</p>)}</div></div> : null
  return <div className="space-y-4 p-4 sm:p-6">
    <div className="flex flex-wrap items-center gap-2 rounded-xl border bg-card p-4"><Button onClick={() => generate()} disabled={!monitorId || busy}>{busy ? <LoaderCircle className="animate-spin" /> : <Play />}{busy ? '分析中…' : '生成洞察'}</Button><CheckControl checked={liveWatch} onCheckedChange={setLiveWatch} label="实时监测（每 5 秒）" /><Button variant="outline" onClick={exportJson} disabled={!data}><Download />导出 JSON</Button><div className="mx-2 hidden h-6 w-px bg-border sm:block" /><SelectControl value={model} onValueChange={setModel} className="w-56" aria-label="选择 AI 精析模型"><option value="">请选择 AI 模型</option>{models.map(item => <option key={encodeModel(item)} value={encodeModel(item)}>{item.label}</option>)}</SelectControl><CheckControl checked={consent} onCheckedChange={setConsent} label="弹幕发送至云端 AI" /><Button variant="secondary" onClick={generateAi} disabled={!monitorId || aiBusy}>{aiBusy ? <LoaderCircle className="animate-spin" /> : <Sparkles />}{aiBusy ? 'AI 分析中…' : 'AI 精析'}</Button>{data?.confidence_label && <StatusBadge status={data.confidence_label === '高' ? 'success' : 'running'} label={`置信度 ${data.confidence_label}`} />}</div>
    {!monitorId ? <EmptyState title="请先选择正在监听的直播间" /> : !data ? <EmptyState title="尚未生成洞察" description="本地规则分析不调用外部模型；AI 精析为可选云端能力，昵称默认脱敏。" action={<BrainCircuit className="size-5" />} /> : data.empty ? <EmptyState title={data.message || '暂无可用直播日志'} description="请先监听直播并积累弹幕，或选择有历史日志的直播间。" /> : <>
      <div className="text-xs leading-5 text-muted-foreground">直播间 {data.room_name || data.monitor_id} · 方法 {data.method || 'rule'} · 原始弹幕 {number(sample.raw_chat_count ?? sample.chat_count)} 条 · 有效 {number(sample.analyzed_chat_count)} 条 · 事件 {number(sample.total_events)} · {data.generated_at ? new Date(data.generated_at).toLocaleTimeString('zh-CN', { hour12: false }) : ''}</div>
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">{[['原始弹幕', number(sample.raw_chat_count ?? sample.chat_count)], ['有效弹幕', number(sample.analyzed_chat_count)], ['礼物', number(data.engagement?.gift_units ?? sample.gift_events)], ['点赞', number(data.engagement?.like_units ?? sample.like_events)]].map(([label, value]) => <div key={label} className="rounded-xl border bg-card p-4"><p className="text-xs text-muted-foreground">{label}</p><p className="tabular mt-2 text-2xl font-semibold">{value}</p></div>)}</div>
      <div className="rounded-xl border bg-card p-4"><h3 className="mb-3 text-sm font-medium">内容摘要</h3>{data.highlights?.length ? <div className="space-y-2">{data.highlights.map((item, index) => <p key={index} className="rounded-lg bg-primary/5 p-3 text-sm leading-6">{item}</p>)}</div> : <p className="text-sm text-muted-foreground">暂无摘要</p>}</div>
      <div className="grid gap-4 lg:grid-cols-2"><div className="rounded-xl border bg-card p-4"><h3 className="mb-4 text-sm font-medium">情绪分布</h3><div className="space-y-4">{[['正向', ratio(sentiment.positive_ratio), 'bg-emerald-500'], ['中性', ratio(sentiment.neutral_ratio), 'bg-slate-400'], ['负向', ratio(sentiment.negative_ratio), 'bg-red-500']].map(([label, value, color]) => <div key={String(label)}><div className="mb-1.5 flex justify-between text-xs"><span>{label}</span><span>{value}%</span></div><Progress value={Number(value)} className={`h-2 [&_[data-slot=progress-indicator]]:${color}`} /></div>)}</div></div><div className="rounded-xl border bg-card p-4"><h3 className="mb-3 text-sm font-medium">热点话题</h3>{topics.length ? <div className="space-y-1">{topics.map((item, index) => <button key={`${item.name}-${index}`} type="button" onClick={() => setTopic(index)} className={`flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left text-sm ${topic === index ? 'bg-primary/8 text-primary' : 'hover:bg-muted'}`}><span className="flex-1">{item.name}</span><Badge variant="secondary">{item.kind || 'topic'}</Badge><span className="tabular">{item.count || 0}</span></button>)}</div> : <p className="text-sm text-muted-foreground">暂无话题</p>}</div></div>
      <div className="grid gap-4 lg:grid-cols-3"><div className="rounded-xl border bg-card p-4"><h3 className="mb-3 text-sm font-medium">话题证据</h3><EvidenceList items={evidence} /></div><div className="rounded-xl border bg-card p-4"><h3 className="mb-3 text-sm font-medium">正向证据</h3><EvidenceList items={sentiment.evidence?.positive} /></div><div className="rounded-xl border bg-card p-4"><h3 className="mb-3 text-sm font-medium">负向证据</h3><EvidenceList items={sentiment.evidence?.negative} /></div></div>
      {data.limitations?.length ? <p className="text-xs leading-5 text-muted-foreground">{data.limitations.map(item => `· ${item}`).join('  ')}</p> : null}
    </>}
    {aiData && <div className="space-y-4 border-t pt-5"><div className="rounded-xl border border-violet-500/20 bg-violet-500/5 p-4"><div className="flex items-center gap-2"><Badge>AI 精析</Badge><strong>{aiData.summary?.sentiment_overall || '—'}</strong></div><p className="mt-2 text-sm leading-6">{aiData.summary?.sentiment_note}</p></div><div className="grid gap-4 lg:grid-cols-2">{aiSection('高频话题', aiData.summary?.topics)}{aiSection('要点', aiData.summary?.highlights)}{aiSection('风险 / 争议', aiData.summary?.risks)}{aiSection('给主播的建议', aiData.summary?.suggestions)}</div><div className="rounded-xl border bg-card p-4"><h3 className="mb-3 text-sm font-medium">规则 / AI 标注分歧</h3>{aiData.disagreements?.length ? aiData.disagreements.map((item, index) => <div key={index} className="mb-2 rounded-lg bg-muted/35 p-3 text-sm"><p>{item.text}</p><div className="mt-2 flex gap-2"><Badge variant="outline">规则 {item.rule_label}</Badge><Badge variant="outline">AI {item.llm_label}</Badge></div></div>) : <p className="text-sm text-muted-foreground">规则与 AI 标注一致</p>}</div><p className="text-xs leading-5 text-muted-foreground">模型 {aiData.method} · 抽样 {aiData.sampled_count || 0} 条 · 标注 {aiData.labeled_count || 0} 条 · 昵称已脱敏 · 标注结果不落盘</p></div>}
  </div>
}
