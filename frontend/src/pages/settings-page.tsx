import { useEffect, useState } from 'react'
import { Cookie, MonitorCog, Settings2 } from 'lucide-react'
import { PageHeader } from '@/components/common'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { ApiSettingsPanel } from './api-settings-panel'
import { CookiePanel } from './cookie-panel'

export function SettingsPage() {
  const [tab, setTab] = useState('api')
  const desktop = (window as unknown as { desktop?: { getVersion?: () => Promise<string> } }).desktop
  const [version, setVersion] = useState('—')
  const [updateStatus, setUpdateStatus] = useState('采集数据、Cookie 与模型保存在用户数据目录，更新与卸载都不会删除。')
  const loadDesktop = () => {
    if (!desktop) return
    void desktop.getVersion?.().then(value => setVersion(`v${value}`)).catch(() => {})
  }
  useEffect(() => {
    const shell = desktop as unknown as { onUpdateStatus?: (callback: (payload: { status?: string; version?: string; message?: string }) => void) => void } | undefined
    shell?.onUpdateStatus?.(payload => {
      const messages: Record<string, string> = {
        checking: '正在检查更新…',
        none: '当前已是最新版本。',
        available: `发现新版本 ${payload.version || ''}，请在弹窗中确认。`,
        declined: `已推迟更新到 ${payload.version || ''}。`,
        downloading: `正在下载 ${payload.version || ''}…`,
        installing: `下载完成，即将安装 ${payload.version || ''} 并重启。`,
        error: `检查更新失败：${payload.message || '未知错误'}`,
      }
      if (payload.status) setUpdateStatus(messages[payload.status] || payload.status)
    })
  }, [])
  return (
    <>
      <PageHeader eyebrow="Settings" title="设置" description="统一管理第三方 API、识别模型、Cookie 与桌面版" />
      <Tabs value={tab} onValueChange={value => { setTab(value); if (value === 'desktop') loadDesktop() }}>
        <TabsList className="mb-5"><TabsTrigger value="api"><Settings2 />API 配置</TabsTrigger><TabsTrigger value="cookie"><Cookie />Cookie 管理</TabsTrigger>{desktop?.getVersion && <TabsTrigger value="desktop"><MonitorCog />桌面版</TabsTrigger>}</TabsList>
        <TabsContent value="api"><ApiSettingsPanel /></TabsContent>
        <TabsContent value="cookie"><CookiePanel /></TabsContent>
        {desktop?.getVersion && <TabsContent value="desktop"><div className="max-w-2xl rounded-xl border bg-card p-6"><h2 className="font-medium">桌面版</h2><p className="mt-1 text-sm text-muted-foreground">程序版本、数据目录与自动更新</p><div className="mt-6"><p className="text-xs text-muted-foreground">当前版本</p><p className="mt-1 font-mono text-sm">{version}</p></div><div className="mt-5 flex flex-wrap gap-2"><button className="h-8 rounded-lg border px-3 text-sm" onClick={() => { const shell = desktop as unknown as { openDataDir?: () => Promise<void> }; void shell.openDataDir?.().catch(error => setUpdateStatus(`打开数据目录失败：${error.message}`)) }}>打开数据目录</button><button className="h-8 rounded-lg bg-primary px-3 text-sm text-primary-foreground" onClick={() => { const shell = desktop as unknown as { checkForUpdates?: () => Promise<void> }; setUpdateStatus('正在检查更新…'); void shell.checkForUpdates?.().catch(error => setUpdateStatus(`检查更新失败：${error.message}`)) }}>检查更新</button></div><p className="mt-4 text-sm text-muted-foreground">{updateStatus}</p></div></TabsContent>}
      </Tabs>
    </>
  )
}
