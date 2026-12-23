import { useEffect, useRef } from 'react'

export function usePolling(callback: () => void | Promise<void>, interval: number, enabled = true) {
  const saved = useRef(callback)
  useEffect(() => { saved.current = callback }, [callback])
  useEffect(() => {
    if (!enabled) return
    let active = true
    let running = false
    let failures = 0
    let timer: number | undefined
    const schedule = (delay: number) => {
      if (active) timer = window.setTimeout(tick, delay)
    }
    const tick = async () => {
      timer = undefined
      if (!active || running) return
      // 后台标签不产生轮询；重新可见时由 visibilitychange 立即补一次。
      if (document.visibilityState === 'hidden') return
      running = true
      try {
        await saved.current()
        failures = 0
      } catch (error) {
        failures += 1
        console.error('[polling]', error)
      } finally {
        running = false
        const backoff = failures ? Math.min(interval * 2 ** Math.min(failures, 5), 60_000) : interval
        schedule(backoff)
      }
    }
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible' && !running && timer === undefined) void tick()
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    void tick()
    return () => {
      active = false
      if (timer !== undefined) window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [enabled, interval])
}
