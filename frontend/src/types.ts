export type Vitals = {
  SPO2?: number
  SYSTOLIC_BP?: number
  TEMPERATURE?: number
  WBC?: number
}

export type ExplainFeature = {
  feature: string
  value: number | null
  reference: number | null
  delta_p_sepsis: number
  direction: 'increases_risk' | 'decreases_risk' | 'neutral'
}

export type ScoreResponse = {
  request_id: string
  patient_token: string | null
  P_SEPSIS_ONSET0: number
  P_SEPSIS_ONSET1: number
  EM_EVENTPROBABILITY: number
  EM_PROBABILITY: number
  I_SEPSIS_ONSET: string
  EM_CLASSIFICATION: string
  TIER_A_ALERT: boolean
  alert_threshold?: number
  model_id?: string
  model_version?: string
  latency_ms?: number
  fallback?: boolean
  fallback_reason?: string | null
  explainability?: {
    baseline_p1: number
    features: ExplainFeature[]
    note?: string
  }
}

export type AuditEntry = {
  ts: string
  request_id?: string
  endpoint?: string
  actor?: string
  tenant_id?: string
  patient_token?: string | null
  fhir_patient_ref?: string | null
  input_vitals?: Record<string, number | null>
  p_sepsis_onset1?: number | null
  tier_a_alert?: boolean
  fallback?: boolean
  latency_ms?: number | null
}

export type AuditFeedResponse = {
  entries: AuditEntry[]
  count: number
  total: number
  limit: number
  offset: number
}

export type HealthResponse = {
  status: string
  scoring?: { tier_a?: string }
}

export type RiskRow = {
  patient_token: string
  model_id: string
  model_version: string
  score: number
  risk_band: 'low' | 'moderate' | 'high' | 'critical'
  reason_codes: { code: string; feature: string; contribution: number; direction: string }[]
  scored_at: string
}
