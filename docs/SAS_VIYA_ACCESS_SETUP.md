# SAS Viya Access Setup — What's Needed for Live Tier-B Scoring

**Status:** BLOCKED on credentials · **Last updated:** 2026-12-04

The platform's Tier-B hot path (`HOT_PATH_SCORER=auto|tier_b`) performs live
scoring against SAS Viya via Cloud Analytic Services (CAS) REST — the
published scoring artifact is invoked as a CAS actionset; the Model
Repository is *not* on the scoring path (it is used only for model
publication/export, a separate step). The adapter is fully implemented
and tested against a local mock —
but a **real SAS Viya endpoint with API credentials is required** before it
can score production traffic.

## What we know about the available environment

| Item | Finding |
|---|---|
| Deployment | SAS Viya for Learners (`vfl-*.engage.sas.com`) — university-affiliated account |
| Auth for interactive use | Browser session cookies + `X-Csrf-Token` (SAS Logon Manager web flow) |
| Standalone OAuth Bearer tokens | **Not issued** by Viya for Learners — confirmed empirically; the platform's `Authorization: Bearer` CAS calls cannot authenticate |
| CAS REST (`cas-shared-default-http`) | Reachable in principle behind the same session auth — no token path available |
| Model Manager / Model Repository | UI access exists in Studio; REST API access unverified (likely session-bound) |

**Conclusion:** Viya for Learners is a *learning* environment. It does not
expose the service-account/OAuth surface that a server-to-server scoring
integration requires. This is an intentional SAS restriction, not a
misconfiguration — it must not be bypassed (no cookie/session scraping,
no credential sharing).

## What the platform needs (exact requirements)

For `TierBViyaScorer` to authenticate, **one** of the following must be
provided by whoever administers the Viya deployment:

### Option A — Enterprise SAS Viya / Viya 4 (preferred)

1. A Viya deployment (4.x or Managed/Enterprise tier) with:
   - SAS Logon Manager OAuth 2.0 authorization server enabled
   - A **confidential OAuth client** registered for this application
     (authorization-code or client-credentials grant)
   - Scopes: `cas` (Cloud Analytic Services — required for scoring);
     `modelRepository` only if model publication/export via REST is
     also wanted (not required for scoring)
2. From the admin, we need:
   - `SAS_VIYA_BASE_URL` — e.g. `https://viya.example.com`
   - OAuth client credentials → exchanged for a Bearer token, **or** a
     long-lived service token if the deployment issues them
   - Confirmation that the CAS HTTP action set
     (`cas-shared-default-http`) is reachable from the app network
   - The published scoring artifact name (ASTORE `.astore` or Model
     Manager model ID, e.g. `_XXXX.astore`) via `SAS_VIYA_ASTORE_NAME`

### Option B — Viya for Learners / university tenant (if admin can enable)

Ask the university SAS administrator to confirm/provide **all** of:

1. Whether the tenant supports **OAuth 2.0 client-credentials** or
   **JWT bearer** assertion for service accounts (SAS Viya 3.5+/4).
2. Whether an **API access profile / client** can be registered for
   `clinical-risk-platform` (SAS Administrator → OAuth Clients, or the
   tenant's IdP app registration).
3. Whether **CAS access is enabled for API clients** (not just Studio
   users) — `cas-shared-default-http` actionset permissions.
4. Whether the account can publish to **Model Manager** and expose the
   model artifact (separate from scoring). The scorer also needs the
   published `.astore` name in CAS **and** a scoring action compatible
   with the adapter's payload (`model` + `outTable` fields). The
   adapter default is `astin/runAstinScore` — **not yet verified
   against a live Viya tenant**; the tenant may expose a different
   actionset/action (configurable via `SAS_VIYA_SCORE_ACTIONSET` /
   `SAS_VIYA_SCORE_ACTION`).
5. The correct **token endpoint** (e.g.
   `https://<tenant>/SASLogon/oauth/token`) and required scopes/audience.
6. Network egress allowance from the hosting environment to the Viya
   tenant (many university tenants are IP-allowlisted or VPN-only).

If any of (1)–(3) is "no," Tier-B live scoring is **not possible** on
that tenant — the fallback is `HOT_PATH_SCORER=auto` serving Tier-A
ONNX when the ONNX artifact (`models/sepsis_tier_a.onnx`) is present.
This is a technical fallback only — Tier-A is **not clinically
validated**, and clinical validation remains required before clinical
use. With neither Viya nor the artifact configured, `/api/v1/score`
returns 503 by design.

## Exact request to send the administrator

> We are building a clinical decision-support integration that scores
> patient vitals through SAS Viya. Our service needs **machine-to-machine
> API access** to CAS for batch scoring via the `astin` actionset
> (required), and optionally the SAS Model Repository if the model is to
> be published/exported via REST (not required for scoring).
>
> Please confirm:
> 1. Does this Viya deployment support OAuth2 client-credentials (or JWT
>    bearer) for non-interactive service accounts?
> 2. Can you register an OAuth client for us, or provide a service
>    account token endpoint + credentials?
> 3. Is `cas-shared-default-http` (CAS actionsets) accessible to API
>    clients, and which CASLIB should scoring tables use?
> 4. Which scoring actionset/action should the published model be invoked
>    through (our default is `astin/runAstinScore`), and what request
>    payload does it expect? If it differs from `model` + `outTable`
>    inputs, the adapter needs a small change before live scoring.
> 5. (Optional, not needed for scoring) Can the model also be published
>    to Model Manager / exposed via `/modelRepository` REST for
>    lifecycle management?
> 6. What are the network/egress requirements (IP allowlist, VPN)?
>
> We do **not** need interactive user credentials — only a service-level
> token suitable for a backend integration.

## Once credentials arrive — integration checklist

1. Set env vars (`.env` / K8s secret):
   `SAS_VIYA_BASE_URL`, `SAS_VIYA_USER_TOKEN` (or OAuth client id/secret
   + token endpoint once supported — see note below), `SAS_VIYA_ASTORE_NAME`,
   `SAS_VIYA_MODEL_VERSION`, `SAS_VIYA_SCORE_CASLIB`.
2. Run `HOT_PATH_SCORER=tier_b` against the endpoint; verify
   `scoring.tier_b: "configured"` in `/health` and a real
   `scoring_tier: "tier_b"` response **with `fallback: false`** from
   `/api/v1/score` — `tier_b` mode returns flagged fallback priors on
   Viya failure, so `fallback: false` is required to prove live
   scoring actually succeeded (a rejected token still reports
   `configured` in `/health`, which does not contact Viya).
3. Record a sanitized request/response pair (no PHI, no tokens) as a
   contract fixture in `backend/tests/`.
4. Validate ROW_ID correlation, CAS table cleanup, and breaker behavior
   under induced latency.
5. Update `docs/viya-phase2.md` and this file's status.

> **OAuth client-credentials note:** `TierBViyaScorer` currently sends a
> static `Authorization: Bearer` token (`SAS_VIYA_USER_TOKEN`). If the
> enterprise Viya issues short-lived OAuth tokens via client credentials,
> a token-exchange step must be added to `ViyaRestAdapter` (tracked as a
> Phase-2 engineering task — do not paste expiring tokens into env).

## What is explicitly out of scope

- Browser-session/cookie-based automation against Viya for Learners.
- Sharing personal SAS credentials.
- Claiming Tier-B works without a verified live endpoint — the platform
  labels every response `scoring_tier` and `fallback` honestly.
