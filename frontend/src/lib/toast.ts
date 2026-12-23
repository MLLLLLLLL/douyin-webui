export type ToastTone = 'success' | 'error' | 'info'
export type ToastItem = { id: number; message: string; tone: ToastTone }
type Listener = (items: ToastItem[]) => void

let items: ToastItem[] = []
let nextId = 1
const listeners = new Set<Listener>()
const timers = new Map<number, number>()

function emit() {
  listeners.forEach(listener => listener([...items]))
}

export function dismissToast(id: number) {
  const timer = timers.get(id)
  if (timer !== undefined) window.clearTimeout(timer)
  timers.delete(id)
  items = items.filter(item => item.id !== id)
  emit()
}

function push(message: string, tone: ToastTone) {
  const id = nextId++
  items = [...items, { id, message, tone }].slice(-5)
  emit()
  const timer = window.setTimeout(() => dismissToast(id), tone === 'error' ? 8000 : 4500)
  timers.set(id, timer)
  return id
}

export const toast = Object.assign((message: string) => push(message, 'info'), {
  success: (message: string) => push(message, 'success'),
  error: (message: string) => push(message, 'error'),
  info: (message: string) => push(message, 'info'),
})

export function subscribeToasts(listener: Listener) {
  listeners.add(listener)
  listener([...items])
  return () => { listeners.delete(listener) }
}
