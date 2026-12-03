// Abort stalled requests (including stalled response-body reads) so a
// hung connection can never wedge a polling loop forever.
const REQUEST_TIMEOUT_MS = 15_000

export function authHeaders(): Record<string, string> {
  // Dev-only: session-scoped token pasted into the header input. Never a
  // build-time variable — Vite embeds VITE_* values into the public bundle.
  const token =
    typeof sessionStorage !== 'undefined' ? sessionStorage.getItem('api_token') : null
  return token ? { Authorization: `Bearer ${token}` } : {}
}

export async function apiGet<T>(path: string): Promise<T> {
  const res = await fetch(path, {
    headers: authHeaders(),
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  })
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return res.json() as Promise<T>
}

export async function apiPost<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  })
  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    try {
      const data = await res.json()
      if (typeof data?.detail === 'string') detail = data.detail
    } catch {
      // keep default detail
    }
    throw new Error(detail)
  }
  return res.json() as Promise<T>
}
