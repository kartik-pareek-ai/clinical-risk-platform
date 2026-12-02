import { useEffect, useState } from 'react'
import { apiGet } from '../api'
import type { RiskRow } from '../types'

const BAND_STYLES: Record<RiskRow['risk_band'], string> = {
  low: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  moderate: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  high: 'bg-orange-100 text-orange-800 dark:bg-orange-950 dark:text-orange-300',
  critical: 'bg-red-100 text-red-800 dark:bg-red-950 dark:text-red-300',
}

function RiskCard({ row }: { row: RiskRow }) {
  const [open, setOpen] = useState(false)
  return (
    <li className="rounded-lg border border-neutral-200 bg-white p-4 dark:border-neutral-800 dark:bg-neutral-900">
      <div className="flex items-center justify-between gap-4">
        <div className="min-w-0">
          <p className="truncate font-mono text-sm text-neutral-500 dark:text-neutral-400">
            {row.patient_token}
          </p>
          <p className="text-xs text-neutral-400">
            {row.model_id} v{row.model_version} · {new Date(row.scored_at).toLocaleString()}
          </p>
        </div>
        <div className="flex items-center gap-3">
          <span className="text-lg font-semibold tabular-nums">{(row.score * 100).toFixed(1)}%</span>
          <span className={`rounded-full px-2.5 py-1 text-xs font-medium ${BAND_STYLES[row.risk_band]}`}>
            {row.risk_band}
          </span>
        </div>
      </div>
      {row.reason_codes?.length > 0 && (
        <button
          onClick={() => setOpen((v) => !v)}
          className="mt-3 text-xs font-medium text-blue-600 hover:text-blue-800 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 dark:text-blue-400"
        >
          {open ? 'Hide' : 'Show'} clinical reason codes
        </button>
      )}
      {open && (
        <ul className="mt-2 space-y-1 text-sm">
          {row.reason_codes.map((r) => (
            <li key={r.code} className="flex justify-between text-neutral-600 dark:text-neutral-300">
              <span className="font-mono text-xs">{r.feature}</span>
              <span>
                {r.direction === 'increases_risk' ? '↑' : '↓'} {(r.contribution * 100).toFixed(1)}%
              </span>
            </li>
          ))}
        </ul>
      )}
    </li>
  )
}

export function PipelineScores() {
  const [rows, setRows] = useState<RiskRow[]>([])
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    let timer: number | undefined
    const load = () => {
      apiGet<{ patients?: RiskRow[] }>('/api/v1/risk?limit=50')
        .then((d) => {
          if (cancelled) return
          setRows(d.patients ?? [])
          setError(null)
        })
        .catch((e) => {
          if (!cancelled) setError(e instanceof Error ? e.message : 'Request failed')
        })
        .finally(() => {
          // Schedule the next poll only after this request settles, so a
          // slow response can never be invalidated by a newer tick.
          if (!cancelled) timer = window.setTimeout(load, 10_000)
        })
    }
    load()
    return () => {
      cancelled = true
      if (timer !== undefined) clearTimeout(timer)
    }
  }, [])

  return (
    <section aria-labelledby="pipeline-heading">
      <div className="mb-3 flex items-baseline justify-between">
        <h2 id="pipeline-heading" className="text-sm font-semibold">
          Pipeline risk scores
        </h2>
        <span className="text-xs text-neutral-500">async FHIR ingest → SAS scoring</span>
      </div>
      {error && (
        <p className="mb-3 rounded-md bg-red-50 px-4 py-2 text-sm text-red-700 dark:bg-red-950 dark:text-red-300">
          {error}
        </p>
      )}
      {rows.length === 0 && !error ? (
        <p className="rounded-lg border border-dashed border-neutral-300 px-4 py-6 text-sm text-neutral-500 dark:border-neutral-700">
          No scores yet. Ingest a FHIR Bundle via POST /api/v1/fhir/ingest.
        </p>
      ) : (
        <ul className="grid gap-3 md:grid-cols-2">
          {rows.map((r) => (
            <RiskCard key={`${r.patient_token}-${r.scored_at}`} row={r} />
          ))}
        </ul>
      )}
    </section>
  )
}
