import type { ReactNode } from 'react'
import { AlertCircle, Inbox, LoaderCircle, RefreshCw } from 'lucide-react'
import { toast } from '@/lib/toast'
import { cn } from 'cn'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Label } from '@/components/ui/label'
import { readableError } from '@/lib/api'
import { statusLabels } from '@/lib/format'

export function PageHeader({ eyebrow, title, description, actions }: {
  eyebrow: string
  title: string
  description: string
  actions?: ReactNode
}) {
  return (
    <div className="mb-6 flex flex-col justify-between gap-4 sm:flex-row sm:items-end">
      <div>
        <div className="mb-1 text-[11px] font-semibold tracking-[0.18em] text-primary uppercase">{eyebrow}</div>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground sm:text-[28px]">{title}</h1>
        <p className="mt-1 text-sm text-muted-foreground">{description}</p>
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  )
}

export function EmptyState({ title, description, action, className }: {
  title: string
  description?: string
  action?: ReactNode
  className?: string
}) {
  return (
    <div className={cn('flex min-h-40 flex-col items-center justify-center rounded-xl border border-dashed bg-muted/20 px-6 py-10 text-center', className)}>
      <div className="mb-3 grid size-10 place-items-center rounded-full bg-muted text-muted-foreground"><Inbox className="size-5" /></div>
      <p className="font-medium">{title}</p>
      {description && <p className="mt-1 max-w-md text-sm leading-6 text-muted-foreground">{description}</p>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  )
}

export function LoadingState({ label = '正在加载…' }: { label?: string }) {
  return <div className="flex min-h-32 items-center justify-center gap-2 text-sm text-muted-foreground"><LoaderCircle className="size-4 animate-spin" />{label}</div>
}

export function ErrorState({ error, retry }: { error: unknown; retry?: () => void }) {
  return (
    <div className="flex min-h-32 flex-col items-center justify-center gap-3 rounded-xl border border-destructive/20 bg-destructive/5 p-6 text-center">
      <AlertCircle className="size-5 text-destructive" />
      <p className="text-sm text-destructive">{readableError(error)}</p>
      {retry && <Button variant="outline" size="sm" onClick={retry}><RefreshCw />重试</Button>}
    </div>
  )
}

export function StatusBadge({ status, label }: { status?: string | null; label?: string }) {
  const value = status || 'unknown'
  const success = ['success', 'completed', 'done', 'ready', 'connected', 'downloaded'].includes(value)
  const danger = ['failed', 'error', 'interrupted', 'degraded'].includes(value)
  const warning = ['warning', 'partial_failed', 'waiting', 'pending', 'cancelled', 'paused', 'cancelling'].includes(value)
  return (
    <Badge
      variant={danger ? 'destructive' : success ? 'default' : 'secondary'}
      className={cn('font-normal', success && 'bg-emerald-600 text-white hover:bg-emerald-600', warning && 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300')}
    >
      {label || statusLabels[value] || value}
    </Badge>
  )
}

export function Field({ label, hint, children, className }: { label: string; hint?: string; children: ReactNode; className?: string }) {
  return (
    <div className={cn('space-y-2', className)}>
      <Label className="text-[13px] font-medium">{label}</Label>
      {children}
      {hint && <p className="text-xs leading-5 text-muted-foreground">{hint}</p>}
    </div>
  )
}

export function SelectControl({ value, onValueChange, children, disabled, className, ...props }: {
  value: string
  onValueChange: (value: string) => void
  children: ReactNode
  disabled?: boolean
  className?: string
  'aria-label'?: string
}) {
  return (
    <select
      value={value}
      disabled={disabled}
      onChange={event => onValueChange(event.target.value)}
      className={cn('h-9 w-full rounded-lg border border-input bg-background px-3 text-sm shadow-xs outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/30 disabled:cursor-not-allowed disabled:opacity-50', className)}
      {...props}
    >{children}</select>
  )
}

export function CheckControl({ checked, onCheckedChange, label, disabled, className }: {
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  label: string
  disabled?: boolean
  className?: string
}) {
  return (
    <label className={cn('flex cursor-pointer items-center gap-2 text-sm leading-5', disabled && 'cursor-not-allowed opacity-50', className)}>
      <Checkbox checked={checked} disabled={disabled} onCheckedChange={value => onCheckedChange(value === true)} />
      <span>{label}</span>
    </label>
  )
}

export function RefreshButton({ onClick, loading = false, children = '刷新' }: {
  onClick: () => void
  loading?: boolean
  children?: ReactNode
}) {
  return <Button variant="outline" size="sm" onClick={onClick} disabled={loading}><RefreshCw className={loading ? 'animate-spin' : ''} />{children}</Button>
}

export function notifyError(prefix: string, error: unknown) {
  toast.error(`${prefix}：${readableError(error)}`)
}
