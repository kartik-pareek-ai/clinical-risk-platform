import { useEffect, useState } from 'react'
import './index.css'

type RiskRow = {
  patient_token: string
  model_id: string
  model_version: string
  score: number
  risk_band: 'low' | 'moderate' | 'high' | 'critical'
  reason_codes: { code: string; feature: string; contribution: number; direction: string }[]
  scored_at: string
}

const BAND_STYLES: Record<RiskRow['risk_band'], string> = {
  low: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  moderate: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  high: 'bg-orange-100 text-orange-800 dark:bg-orange-950 dark:text-orange-300',
  critical: 'bg-red-100 text-red-800 dark:bg-red-950 dark:text-red-300',
}

function RiskCard({ row }: { row: RiskRow }) {
  const [open, setOpen] = useState(false)
  return (
    <li className="rounded-lg border border-neutral-200 dark:border-neutral-800 bg-white dark:bg-neutral-900 p-4">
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
          className="mt-3 text-xs font-medium text-blue-600 hover:text-blue-800 dark:text-blue-400"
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

function authHeaders(): Record<string, string> {
  // Phase 0: token sourced from VITE_API_TOKEN (build-time) or a token the
  // user pasted into session storage during local dev. Phase 4 replaces
  // this with a real OIDC sign-in flow.
  const token =
    import.meta.env.VITE_API_TOKEN ??
    (typeof sessionStorage !== 'undefined' ? sessionStorage.getItem('api_token') : null)
  return token ? { Authorization: `Bearer ${token}` } : {}
}

export default function App() {
  const [rows, setRows] = useState<RiskRow[]>([])
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    const load = () => {
      fetch('/api/v1/risk?limit=50', { headers: authHeaders() })
        .then((r) => {
          if (!r.ok) throw new Error(`HTTP ${r.status}`)
          return r.json()
        })
        .then((d) => {
          if (!cancelled) {
            setRows(d.patients ?? [])
            setError(null)
          }
        })
        .catch((e) => {
          if (!cancelled) setError(e.message)
        })
    }
    load()
    const timer = setInterval(load, 10_000)
    return () => {
      cancelled = true
      clearInterval(timer)
    }
  }, [])

  return (
    <div className="min-h-screen bg-neutral-50 dark:bg-neutral-950 text-neutral-900 dark:text-neutral-100">
      <header className="border-b border-neutral-200 dark:border-neutral-800 bg-white dark:bg-neutral-900">
        <div className="mx-auto flex max-w-5xl items-center justify-between px-6 py-4">
          <div>
            <h1 className="text-lg font-semibold">Clinical Risk Dashboard</h1>
            <p className="text-xs text-neutral-500">Sepsis early warning · decision support only</p>
          </div>
          <div className="flex items-center gap-3">
            <input
              type="password"
              placeholder="API token (dev)"
              className="w-44 rounded-md border border-neutral-300 bg-transparent px-2 py-1 text-xs dark:border-neutral-700"
              onChange={(e) => sessionStorage.setItem('api_token', e.target.value)}
            />
            <span className="rounded-full bg-neutral-100 dark:bg-neutral-800 px-3 py-1 text-xs text-neutral-500">
              tenant: clinical
            </span>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-5xl px-6 py-6">
        {error && (
          <p className="mb-4 rounded-md bg-red-50 dark:bg-red-950 px-4 py-2 text-sm text-red-700 dark:text-red-300">
            {error} — sign in to view live risk data.
          </p>
        )}
        <h2 className="mb-3 text-sm font-medium uppercase tracking-wide text-neutral-500">
          Patient risk scores
        </h2>
        {rows.length === 0 && !error ? (
          <p className="text-sm text-neutral-500">No scores yet. Ingest a FHIR Bundle to begin.</p>
        ) : (
          <ul className="space-y-3">
            {rows.map((r) => (
              <RiskCard key={`${r.patient_token}-${r.scored_at}`} row={r} />
            ))}
          </ul>
        )}
      </main>
    </div>
  )
}
