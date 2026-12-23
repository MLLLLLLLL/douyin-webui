import { useEffect, useState } from 'react'
import { CircleCheckIcon, InfoIcon, OctagonXIcon, XIcon } from 'lucide-react'
import { cn } from 'cn'
import { dismissToast, subscribeToasts, type ToastItem } from '@/lib/toast'

const icons = {
  success: CircleCheckIcon,
  info: InfoIcon,
  error: OctagonXIcon,
}

export function Toaster() {
  const [items, setItems] = useState<ToastItem[]>([])
  useEffect(() => subscribeToasts(setItems), [])
  return (
    <div className="pointer-events-none fixed top-4 right-4 z-[100] flex w-[min(380px,calc(100vw-32px))] flex-col gap-2" aria-live="polite" aria-atomic="false">
      {items.map(item => {
        const Icon = icons[item.tone]
        return (
          <div key={item.id} role={item.tone === 'error' ? 'alert' : 'status'} className={cn('pointer-events-auto flex items-start gap-3 rounded-xl border bg-popover p-4 text-sm text-popover-foreground shadow-lg ring-1 ring-foreground/10', item.tone === 'success' && 'border-emerald-500/25', item.tone === 'error' && 'border-destructive/30')}>
            <Icon className={cn('mt-0.5 size-4 shrink-0', item.tone === 'success' && 'text-emerald-600', item.tone === 'error' && 'text-destructive', item.tone === 'info' && 'text-blue-600')} />
            <p className="min-w-0 flex-1 break-words leading-5">{item.message}</p>
            <button type="button" className="rounded-md p-0.5 text-muted-foreground hover:bg-muted hover:text-foreground" aria-label="关闭提示" onClick={() => dismissToast(item.id)}><XIcon className="size-3.5" /></button>
          </div>
        )
      })}
    </div>
  )
}
