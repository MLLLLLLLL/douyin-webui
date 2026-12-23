export type ApiResponse<T> = {
  data: T
  elapsed_sec?: number
  message?: string
  code?: number
}

export class ApiError extends Error {
  status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

type ApiOptions = RequestInit & {
  timeout?: number
  silentAuth?: boolean
}

async function responseError(response: Response) {
  const text = await response.text()
  let message = text
  try {
    const payload = JSON.parse(text)
    message = typeof payload.detail === 'string'
      ? payload.detail
      : typeof payload.detail?.message === 'string'
        ? payload.detail.message
        : typeof payload.message === 'string' ? payload.message : text
  } catch {
    // Non-JSON error responses are already readable.
  }
  return new ApiError(message || `HTTP ${response.status}`, response.status)
}

export async function api<T>(path: string, options: ApiOptions = {}): Promise<ApiResponse<T>> {
  const { timeout = 60_000, silentAuth: _silentAuth, signal, ...init } = options
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeout)
  const abort = () => controller.abort()
  if (signal?.aborted) controller.abort()
  else signal?.addEventListener('abort', abort, { once: true })
  const headers = new Headers(init.headers)
  if (init.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  try {
    const response = await fetch(path, { ...init, headers, signal: controller.signal })
    if (!response.ok) {
      if (response.status === 401 && path !== '/auth/session') window.location.replace('/login')
      throw await responseError(response)
    }
    const text = await response.text()
    return (text ? JSON.parse(text) : { data: null }) as ApiResponse<T>
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(`请求已取消或超时（${Math.round(timeout / 1000)} 秒）`, 408)
    }
    throw error
  } finally {
    window.clearTimeout(timer)
    signal?.removeEventListener('abort', abort)
  }
}

export async function downloadFile(path: string, fallbackName: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers)
  if (init.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  const response = await fetch(path, { ...init, headers })
  if (!response.ok) {
    if (response.status === 401) window.location.replace('/login')
    throw await responseError(response)
  }
  const disposition = response.headers.get('content-disposition') || ''
  const encoded = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
  const quoted = disposition.match(/filename="?([^";]+)"?/i)?.[1]
  let filename = encoded || quoted || fallbackName
  if (encoded) {
    try { filename = decodeURIComponent(encoded) } catch { filename = encoded }
  }
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  return filename
}

export function downloadBlob(content: string, filename: string, mime = 'text/plain') {
  const blob = new Blob(['\uFEFF', content], { type: `${mime};charset=utf-8` })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
}

export function safeDownloadUrl(value: unknown) {
  const raw = String(value || '')
  if (raw.startsWith('/api/') && !raw.startsWith('//') && !raw.includes('\\')) return raw
  try {
    const url = new URL(raw, window.location.origin)
    return url.origin === window.location.origin && url.pathname.startsWith('/api/')
      ? `${url.pathname}${url.search}` : '#'
  } catch {
    return '#'
  }
}

export function readableError(error: unknown) {
  return error instanceof Error ? error.message : String(error || '未知错误')
}
