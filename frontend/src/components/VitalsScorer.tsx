import { useState } from 'react'
import { apiPost } from '../api'
import type { ScoreResponse, Vitals } from '../types'
import { VITAL_FIELDS, PRESETS, type Preset } from './scorerConfig'

function parseField(raw: string): number | undefined {
  const trimmed = raw.trim()
  if (trimmed === '') return undefined
  const n = Number(trimmed)
  return Number.isFinite(n) ? n : undefined
}

export function VitalsScorer({
  onResult,
}: {
  onResult: (r: ScoreResponse | null) => void
}) {
  const [fields, setFields] = useState<Record<keyof Vitals, string>>({
    SPO2: '',
    SYSTOLIC_BP: '',
    TEMPERATURE: '',
    WBC: '',
  })
  const [patientToken, setPatientToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const applyPreset = (p: Preset) => {
    setFields({
      SPO2: p.values.SPO2?.toString() ?? '',
      SYSTOLIC_BP: p.values.SYSTOLIC_BP?.toString() ?? '',
      TEMPERATURE: p.values.TEMPERATURE?.toString() ?? '',
      WBC: p.values.WBC?.toString() ?? '',
    })
  }

  const submit = async () => {
    setBusy(true)
    setError(null)
    // Clear the previous patient's assessment up front — a failed
    // rescore must not leave stale results on screen.
    onResult(null)
    try {
      const body: Record<string, unknown> = {}
      for (const f of VITAL_FIELDS) {
        const v = parseField(fields[f.key])
        if (v !== undefined) body[f.key] = v
      }
      const token = patientToken.trim()
      if (token) body.patient_token = token
      const result = await apiPost<ScoreResponse>('/api/v1/score', body)
      onResult(result)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Request failed')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section
      aria-labelledby="scorer-heading"
      className="rounded-xl border border-neutral-200 bg-white p-5 dark:border-neutral-800 dark:bg-neutral-900"
    >
      <div className="mb-4 flex items-baseline justify-between gap-3">
        <h2 id="scorer-heading" className="text-sm font-semibold">
          Live vitals scorer
        </h2>
        <span className="text-xs text-neutral-500">POST /api/v1/score</span>
      </div>

      <div className="mb-4 flex flex-wrap gap-2" role="group" aria-label="Clinical presets">
        {PRESETS.map((p) => (
          <button
            key={p.name}
            type="button"
            title={p.hint}
            onClick={() => applyPreset(p)}
            className="rounded-md border border-neutral-300 px-2.5 py-1 text-xs font-medium text-neutral-700 transition-colors hover:border-neutral-500 hover:bg-neutral-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 dark:border-neutral-700 dark:text-neutral-300 dark:hover:bg-neutral-800"
          >
            {p.name}
          </button>
        ))}
      </div>

      <div className="grid grid-cols-2 gap-3">
        {VITAL_FIELDS.map((f) => (
          <label key={f.key} className="block">
            <span className="mb-1 flex items-baseline justify-between text-xs font-medium text-neutral-600 dark:text-neutral-400">
              <span>
                {f.label} <span className="font-normal text-neutral-400">{f.unit}</span>
              </span>
              <span className="font-mono text-[10px] text-neutral-400">{f.loinc}</span>
            </span>
            <input
              type="number"
              inputMode="decimal"
              step="any"
              value={fields[f.key]}
              onChange={(e) =>
                setFields((prev) => ({ ...prev, [f.key]: e.target.value }))
              }
              placeholder={f.normal}
              aria-label={`${f.label} (${f.unit})`}
              className="w-full rounded-md border border-neutral-300 bg-white px-2.5 py-1.5 text-sm tabular-nums text-neutral-900 focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-blue-600 dark:border-neutral-700 dark:bg-neutral-950 dark:text-neutral-100"
            />
          </label>
        ))}
      </div>

      <label className="mt-3 block">
        <span className="mb-1 block text-xs font-medium text-neutral-600 dark:text-neutral-400">
          Patient token <span className="font-normal text-neutral-400">(optional)</span>
        </span>
        <input
          type="text"
          value={patientToken}
          onChange={(e) => setPatientToken(e.target.value)}
          placeholder="pt-…"
          className="w-full rounded-md border border-neutral-300 bg-white px-2.5 py-1.5 font-mono text-sm text-neutral-900 focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-blue-600 dark:border-neutral-700 dark:bg-neutral-950 dark:text-neutral-100"
        />
      </label>

      {error && (
        <p role="alert" className="mt-3 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700 dark:bg-red-950 dark:text-red-300">
          {error}
        </p>
      )}

      <button
        type="button"
        onClick={submit}
        disabled={busy}
        className="mt-4 w-full rounded-md bg-blue-700 px-4 py-2 text-sm font-semibold text-white transition-colors hover:bg-blue-800 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 active:bg-blue-900 disabled:cursor-not-allowed disabled:opacity-60 dark:bg-blue-600 dark:hover:bg-blue-500"
      >
        {busy ? 'Scoring…' : 'Score patient'}
      </button>
    </section>
  )
}
