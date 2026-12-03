import { useState } from 'react'
import { AuditFeed } from './components/AuditFeed'
import { HealthBadge } from './components/HealthBadge'
import { PipelineScores } from './components/PipelineScores'
import { RiskPanel } from './components/RiskPanel'
import { VitalsScorer } from './components/VitalsScorer'
import type { ScoreResponse } from './types'
import './index.css'

export default function App() {
  const [result, setResult] = useState<ScoreResponse | null>(null)

  return (
    <div className="min-h-screen bg-neutral-50 text-neutral-900 dark:bg-neutral-950 dark:text-neutral-100">
      <header className="border-b border-neutral-200 bg-white dark:border-neutral-800 dark:bg-neutral-900">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-6 py-4">
          <div>
            <h1 className="text-lg font-semibold">Clinical Risk Platform</h1>
            <p className="text-xs text-neutral-500">
              Tier-A sepsis scoring · decision support only — not a diagnostic device
            </p>
          </div>
          <div className="flex items-center gap-3">
            <HealthBadge />
            <input
              type="password"
              placeholder="API token (dev)"
              aria-label="API token"
              className="w-44 rounded-md border border-neutral-300 bg-transparent px-2 py-1 text-xs focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-blue-600 dark:border-neutral-700"
              onChange={(e) => sessionStorage.setItem('api_token', e.target.value)}
            />
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-7xl space-y-6 px-6 py-6">
        <div className="grid gap-6 lg:grid-cols-12">
          <div className="lg:col-span-5">
            <VitalsScorer onResult={setResult} />
          </div>
          <div className="lg:col-span-7">
            <RiskPanel result={result} />
          </div>
        </div>
        <AuditFeed />
        <PipelineScores />
      </main>
    </div>
  )
}
