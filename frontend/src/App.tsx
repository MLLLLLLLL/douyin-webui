import { lazy, Suspense, useEffect, useState } from 'react'
import { ThemeProvider } from 'next-themes'
import { AppShell } from '@/components/app-shell'
import { LoadingState } from '@/components/common'
import { Toaster } from '@/components/ui/sonner'
const CollectionPage = lazy(async () => ({ default: (await import('@/pages/collection-page')).CollectionPage }))
const DashboardPage = lazy(async () => ({ default: (await import('@/pages/dashboard-page')).DashboardPage }))
const DownloadsPage = lazy(async () => ({ default: (await import('@/pages/downloads-page')).DownloadsPage }))
const HistoryPage = lazy(async () => ({ default: (await import('@/pages/history-page')).HistoryPage }))
const LivePage = lazy(async () => ({ default: (await import('@/pages/live-page')).LivePage }))
const ProgressPage = lazy(async () => ({ default: (await import('@/pages/progress-page')).ProgressPage }))
const SettingsPage = lazy(async () => ({ default: (await import('@/pages/settings-page')).SettingsPage }))
const TranscribePage = lazy(async () => ({ default: (await import('@/pages/transcribe-page')).TranscribePage }))
import type { PageKey } from '@/types'

const pages: PageKey[] = ['live', 'collect', 'transcribe', 'progress', 'history', 'downloads', 'dashboard', 'settings']

function pageFromHash(): PageKey {
  const value = window.location.hash.replace(/^#\/?/, '')
  if (value === 'data-fetch') return 'collect'
  return pages.includes(value as PageKey) ? value as PageKey : 'live'
}

export default function App() {
  const [page, setPage] = useState<PageKey>(pageFromHash)
  useEffect(() => {
    const change = () => setPage(pageFromHash())
    window.addEventListener('hashchange', change)
    return () => window.removeEventListener('hashchange', change)
  }, [])
  const navigate = (next: PageKey) => {
    if (next === page) return
    window.location.hash = `/${next}`
    setPage(next)
  }
  return (
    <ThemeProvider attribute="class" defaultTheme="light" enableSystem storageKey="douyin_get_theme">
        <AppShell page={page} onNavigate={navigate}>
          <Suspense fallback={<LoadingState label="正在加载页面…" />}>
          {page === 'dashboard' && <DashboardPage onNavigate={navigate} />}
          {page === 'collect' && <CollectionPage onNavigate={navigate} />}
          {page === 'progress' && <ProgressPage />}
          {page === 'history' && <HistoryPage />}
          {page === 'downloads' && <DownloadsPage />}
          {page === 'live' && <LivePage onNavigate={navigate} />}
          {page === 'transcribe' && <TranscribePage onNavigate={navigate} />}
          {page === 'settings' && <SettingsPage />}
          </Suspense>
        </AppShell>
        <Toaster />
    </ThemeProvider>
  )
}
