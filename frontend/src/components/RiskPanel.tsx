import type { ScoreResponse } from '../types'

const SAS_FIELDS: { key: keyof ScoreResponse; label: string }[] = [
  { key: 'P_SEPSIS_ONSET0', label: 'P(SEPSIS_ONSET=0)' },
  { key: 'P_SEPSIS_ONSET1', label: 'P(SEPSIS_ONSET=1)' },
  { key: 'EM_EVENTPROBABILITY', label: 'EM_EVENTPROBABILITY' },
  { key: 'EM_PROBABILITY', label: 'EM_PROBABILITY' },
  { key: 'I_SEPSIS_ONSET', label: 'I_SEPSIS_ONSET' },
  { key: 'EM_CLASSIFICATION', label: 'EM_CLASSIFICATION' },
]

function fmt(v: unknown): string {
  if (typeof v === 'number') return v.toFixed(4)
  return String(v ?? '—')
}

function ProbabilityBar({ p1, threshold }: { p1: number; threshold?: number }) {
  const pct = Math.min(100, Math.max(0, p1 * 100))
  const marker = threshold != null ? Math.min(100, threshold * 100) : null
  return (
    <div>
      <div className="relative h-3 w-full overflow-hidden rounded-full bg-neutral-200 dark:bg-neutral-800">
        <div
          className={`h-full rounded-full transition-[width] duration-300 ${
            p1 >= (threshold ?? 0.5)
              ? 'bg-red-600'
              : p1 >= 0.2
                ? 'bg-amber-500'
                : 'bg-emerald-600'
          }`}
          style={{ width: `${pct}%` }}
        />
        {marker != null && (
          <div
            className="absolute top-0 h-full w-0.5 bg-neutral-900/70 dark:bg-neutral-100/70"
            style={{ left: `${marker}%` }}
            aria-hidden="true"
          />
        )}
      </div>
      <div className="mt-1 flex justify-between text-[11px] text-neutral-500">
        <span>0%</span>
        {marker != null && <span>alert threshold {(threshold! * 100).toFixed(0)}%</span>}
        <span>100%</span>
      </div>
    </div>
  )
}

export function RiskPanel({ result }: { result: ScoreResponse | null }) {
  if (!result) {
    return (
      <section
        aria-labelledby="risk-heading"
        className="flex min-h-64 items-center justify-center rounded-xl border border-dashed border-neutral-300 bg-neutral-50/60 p-5 dark:border-neutral-700 dark:bg-neutral-900/40"
      >
        <p className="max-w-xs text-center text-sm text-neutral-500">
          Enter vitals or pick a preset, then score to see the Tier-A risk
          assessment and per-feature attribution.
        </p>
      </section>
    )
  }

  const p1 = result.P_SEPSIS_ONSET1 ?? 0
  const threshold = result.alert_threshold ?? 0.5
  const features = result.explainability?.features ?? []
  const maxDelta = Math.max(...features.map((f) => Math.abs(f.delta_p_sepsis)), 0.0001)

  return (
    <section
      aria-labelledby="risk-heading"
      className="rounded-xl border border-neutral-200 bg-white p-5 dark:border-neutral-800 dark:bg-neutral-900"
    >
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <h2 id="risk-heading" className="text-sm font-semibold">
          Risk assessment
        </h2>
        <div className="flex items-center gap-2">
          {result.fallback && (
            <span className="rounded-full bg-amber-100 px-2.5 py-1 text-xs font-medium text-amber-800 dark:bg-amber-950 dark:text-amber-300">
              fallback priors
            </span>
          )}
          <span
            className={`rounded-full px-2.5 py-1 text-xs font-semibold ${
              result.TIER_A_ALERT
                ? 'bg-red-100 text-red-800 dark:bg-red-950 dark:text-red-300'
                : 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300'
            }`}
          >
            {result.TIER_A_ALERT ? 'TIER_A_ALERT' : 'No alert'}
          </span>
        </div>
      </div>

      {result.fallback && result.fallback_reason && (
        <p className="mb-3 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-800 dark:bg-amber-950 dark:text-amber-300">
          Incomplete or invalid vitals — scored with fallback priors (
          {result.fallback_reason}).
        </p>
      )}

      <div className="mb-1 flex items-baseline justify-between">
        <span className="text-xs font-medium text-neutral-500">
          P(SEPSIS_ONSET=1)
        </span>
        <span className="text-2xl font-semibold tabular-nums">
          {(p1 * 100).toFixed(1)}%
        </span>
      </div>
      <ProbabilityBar p1={p1} threshold={threshold} />
      <p className="mt-1 text-[11px] text-neutral-500">
        Predicted class {result.I_SEPSIS_ONSET} · request{' '}
        <span className="font-mono">{result.request_id.slice(0, 8)}</span>
        {result.model_id && (
          <>
            {' '}· {result.model_id} v{result.model_version}
          </>
        )}
        {result.latency_ms != null && <> · {result.latency_ms.toFixed(1)} ms</>}
      </p>

      <h3 className="mb-2 mt-5 text-xs font-semibold uppercase tracking-wide text-neutral-500">
        SAS output contract
      </h3>
      <dl className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-sm sm:grid-cols-3">
        {SAS_FIELDS.map((f) => (
          <div key={f.key} className="flex items-baseline justify-between gap-2">
            <dt className="truncate font-mono text-[11px] text-neutral-500" title={f.label}>
              {f.key}
            </dt>
            <dd className="tabular-nums text-neutral-900 dark:text-neutral-100">
              {fmt(result[f.key])}
            </dd>
          </div>
        ))}
      </dl>

      <h3 className="mb-2 mt-5 text-xs font-semibold uppercase tracking-wide text-neutral-500">
        Feature attribution
      </h3>
      {features.length === 0 ? (
        <p className="text-xs text-neutral-500">
          {result.explainability?.note ?? 'Attribution unavailable for this result.'}
        </p>
      ) : (
        <ul className="space-y-2">
          {features.map((f) => {
            const width = Math.min(100, (Math.abs(f.delta_p_sepsis) / maxDelta) * 100)
            const dir =
              f.direction === 'increases_risk'
                ? 'bg-red-500'
                : f.direction === 'decreases_risk'
                  ? 'bg-emerald-500'
                  : 'bg-neutral-300 dark:bg-neutral-600'
            return (
              <li key={f.feature}>
                <div className="mb-0.5 flex items-baseline justify-between gap-2 text-xs">
                  <span className="font-mono font-medium">{f.feature}</span>
                  <span className="tabular-nums text-neutral-500">
                    {f.value != null ? f.value : '—'}
                    {f.reference != null && <> / ref {f.reference}</>}
                    {' · '}
                    <span className={f.direction === 'increases_risk' ? 'text-red-600 dark:text-red-400' : ''}>
                      {f.direction === 'increases_risk' ? '↑' : f.direction === 'decreases_risk' ? '↓' : '·'}{' '}
                      {(f.delta_p_sepsis * 100).toFixed(1)} pts
                    </span>
                  </span>
                </div>
                <div className="h-1.5 w-full rounded-full bg-neutral-200 dark:bg-neutral-800">
                  <div className={`h-full rounded-full ${dir}`} style={{ width: `${width}%` }} />
                </div>
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}
