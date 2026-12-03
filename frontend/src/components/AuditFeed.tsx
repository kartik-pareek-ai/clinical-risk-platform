import { useEffect, useState } from 'react'
import { apiGet } from '../api'
import type { AuditEntry, AuditFeedResponse } from '../types'

function timeAgo(iso: string | undefined): string {
  if (!iso) return '—'
  const then = new Date(iso).getTime()
  if (Number.isNaN(then)) return '—'
  const s = Math.max(0, Math.floor((Date.now() - then) / 1000))
  if (s < 60) return `${s}s ago`
  if (s < 3600) return `${Math.floor(s / 60)}m ago`
  return new Date(iso).toLocaleTimeString()
}

function probabilityCell(e: AuditEntry): string {
  if (e.p_sepsis_onset1 == null) return '—'
  return `${(e.p_sepsis_onset1 * 100).toFixed(1)}%`
}

export function AuditFeed() {
  const [data, setData] = useState<AuditFeedResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [alertsOnly, setAlertsOnly] = useState(false)

  useEffect(() => {
    let active = true
    let inFlight = false
    const qs = alertsOnly ? '?limit=50&alert_only=true' : '?limit=50'
    const fetchFeed = () => {
      if (inFlight) return
      inFlight = true
      apiGet<AuditFeedResponse>(`/api/v1/audit/scores${qs}`)
        .then((d) => {
          if (!active) return
          setData(d)
          setError(null)
        })
        .catch((e) => {
          if (active) setError(e instanceof Error ? e.message : 'Request failed')
        })
        .finally(() => {
          inFlight = false
        })
    }
    fetchFeed()
    const timer = setInterval(fetchFeed, 10_000)
    return () => {
      active = false
      clearInterval(timer)
    }
  }, [alertsOnly])

  const entries: AuditEntry[] = data?.entries ?? []

  return (
    <section
      aria-labelledby="audit-heading"
      className="rounded-xl border border-neutral-200 bg-white dark:border-neutral-800 dark:bg-neutral-900"
    >
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-neutral-200 px-5 py-3 dark:border-neutral-800">
        <div>
          <h2 id="audit-heading" className="text-sm font-semibold">
            Recent triage activity
          </h2>
          <p className="text-xs text-neutral-500">
            Scoring audit feed · {data ? `${data.total} entr${data.total === 1 ? 'y' : 'ies'} for this tenant` : 'loading…'}
          </p>
        </div>
        <label className="flex cursor-pointer items-center gap-2 text-xs font-medium text-neutral-600 dark:text-neutral-400">
          <input
            type="checkbox"
            checked={alertsOnly}
            onChange={(e) => setAlertsOnly(e.target.checked)}
            className="h-4 w-4 rounded border-neutral-300 accent-red-600"
          />
          Alerts only
        </label>
      </div>

      {error && (
        <p role="alert" className="m-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700 dark:bg-red-950 dark:text-red-300">
          {error} — check the API token and clinician/admin role.
        </p>
      )}

      {entries.length === 0 && !error ? (
        <p className="px-5 py-6 text-sm text-neutral-500">
          No scoring events yet. Run a score above or ingest a FHIR bundle.
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[640px] text-sm">
            <thead>
              <tr className="border-b border-neutral-200 text-left text-xs font-medium uppercase tracking-wide text-neutral-500 dark:border-neutral-800">
                <th className="px-5 py-2 font-medium">Time</th>
                <th className="px-3 py-2 font-medium">Patient</th>
                <th className="px-3 py-2 font-medium">P(sepsis)</th>
                <th className="px-3 py-2 font-medium">Alert</th>
                <th className="px-3 py-2 font-medium">Mode</th>
                <th className="px-5 py-2 font-medium">Latency</th>
              </tr>
            </thead>
            <tbody>
              {entries.map((e, i) => (
                <tr
                  key={`${e.request_id ?? 'req'}-${e.ts ?? i}`}
                  className="border-b border-neutral-100 last:border-0 dark:border-neutral-800/60"
                >
                  <td className="whitespace-nowrap px-5 py-2.5 tabular-nums text-neutral-600 dark:text-neutral-400">
                    {timeAgo(e.ts)}
                    <span className="ml-1 text-[11px] text-neutral-400">
                      {e.ts ? new Date(e.ts).toLocaleTimeString() : ''}
                    </span>
                  </td>
                  <td className="max-w-40 truncate px-3 py-2.5 font-mono text-xs text-neutral-600 dark:text-neutral-400">
                    {e.patient_token ?? e.fhir_patient_ref ?? '—'}
                  </td>
                  <td className="px-3 py-2.5 tabular-nums">{probabilityCell(e)}</td>
                  <td className="px-3 py-2.5">
                    {e.tier_a_alert ? (
                      <span className="rounded-full bg-red-100 px-2 py-0.5 text-xs font-semibold text-red-800 dark:bg-red-950 dark:text-red-300">
                        ALERT
                      </span>
                    ) : (
                      <span className="rounded-full bg-neutral-100 px-2 py-0.5 text-xs font-medium text-neutral-600 dark:bg-neutral-800 dark:text-neutral-400">
                        ok
                      </span>
                    )}
                  </td>
                  <td className="px-3 py-2.5 text-xs text-neutral-500">
                    {e.fallback ? (
                      <span className="text-amber-700 dark:text-amber-400">fallback</span>
                    ) : (
                      <span>{e.endpoint ?? 'score'}</span>
                    )}
                  </td>
                  <td className="px-5 py-2.5 tabular-nums text-neutral-500">
                    {e.latency_ms != null ? `${e.latency_ms.toFixed(1)} ms` : '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
