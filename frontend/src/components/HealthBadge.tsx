import { useCallback, useEffect, useState } from 'react'
import { apiGet } from '../api'

export function HealthBadge() {
  const [state, setState] = useState<'checking' | 'ok' | 'degraded' | 'down'>('checking')
  const [tierA, setTierA] = useState<string | null>(null)

  const check = useCallback(() => {
    apiGet<{ status: string; scoring?: { tier_a?: string } }>('/health')
      .then((d) => {
        setState(d.status === 'ok' ? 'ok' : 'degraded')
        setTierA(d.scoring?.tier_a ?? null)
      })
      .catch(() => setState('down'))
  }, [])

  useEffect(() => {
    check()
    const timer = setInterval(check, 15_000)
    return () => clearInterval(timer)
  }, [check])

  const dot =
    state === 'ok'
      ? 'bg-emerald-500'
      : state === 'checking'
        ? 'bg-neutral-400'
        : 'bg-red-500'
  const label =
    state === 'ok'
      ? `API healthy${tierA ? ` · Tier-A ${tierA}` : ''}`
      : state === 'checking'
        ? 'Checking API…'
        : state === 'down'
          ? 'API unreachable'
          : 'API degraded'

  return (
    <span className="inline-flex items-center gap-2 rounded-full border border-neutral-300 px-3 py-1 text-xs font-medium text-neutral-600 dark:border-neutral-700 dark:text-neutral-400">
      <span className={`h-2 w-2 rounded-full ${dot}`} aria-hidden="true" />
      {label}
    </span>
  )
}
