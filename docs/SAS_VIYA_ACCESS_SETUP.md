# SAS Viya Access Setup — Verified Evidence & Remaining Phase-2 Checks

**Status:** PARTIALLY UNBLOCKED — interactive OAuth verified; machine-to-machine + CAS REST scoring NOT yet verified · **Last updated:** 2026-12-04

The platform's Tier-B hot path (`HOT_PATH_SCORER=auto|tier_b`) performs live
scoring against SAS Viya via Cloud Analytic Services (CAS) REST — the
published scoring artifact is invoked as a CAS actionset; the Model
Repository is *not* on the scoring path (it is used only for model
publication/export, a separate step). The adapter is fully implemented
and tested against a local mock —
but **backend REST scoring against this tenant is not yet verified**.

## Verified access evidence (confirmed 2026-12-04)

| Item | Result |
|---|---|
| Deployment | SAS Viya for Learners, **LTS 2026.03** at `https://vfl-033.engage.sas.com` |
| CAS server | `cas-shared-default` |
| Interactive OAuth Bearer auth | **WORKS** — a Bearer token was obtained and used successfully in an interactive context. (This corrects the earlier assessment that Viya for Learners issues no standalone Bearer tokens; it does issue them for interactive OAuth flows.) |
| OAuth discovery (`GET /`) | HTTP 200; advertises token endpoint `/SASLogon/oauth/token` with `grantTypes`: `client_credentials`, `authorization_code`, `refresh_token`, `password`, and others. **`client_credentials` is advertised but a usable registered client is NOT yet confirmed.** |
| Current-user identity API | Accessible |
| Job Execution API | Accessible |
| Compute Contexts API + compute session creation | Accessible |
| Scoring artifact | `CASUSER.SEPSIS_CHAMPION_ASTORE` exists; `astore.describe` lists **5 inputs: `HEART_RATE`, `RESPIRATORY_RATE`, `SPO2`, `SYSTOLIC_BP`, `TEMPERATURE`** |
| CAS scoring (SAS Studio) | `astore.score` executed successfully on 3 synthetic rows → `CASUSER.SEPSIS_TEST_SCORED` |

## Explicitly NOT yet verified

- Whether `astin/runAstinScore` (the adapter's default action) **exists** on
  this tenant, and what the actual supported CAS REST scoring
  action/payload is (`SAS_VIYA_SCORE_ACTIONSET` / `SAS_VIYA_SCORE_ACTION`
  are configurable for exactly this reason).
- Whether **service-level** OAuth — client-credentials or JWT-bearer for a
  non-interactive backend — is supported, vs. the interactive token flow
  already proven.
- **CAS REST scoring** (`cas-shared-default-http` action transactions)
  using the authenticated API context. SAS Studio `astore.score`
  success is *not* evidence of REST scoring — it is a different transport.
  CAS REST attempts so far return **404**, meaning the base path is
  wrong — see "CAS REST routing" below before retrying.
- **Model Repository REST** access (`/modelPublicationModels` etc.) and any
  network egress restrictions on the tenant.
- Token lifetime/refresh semantics for any service credential.

## Feature-contract discrepancy — must be resolved before live scoring

`SEPSIS_CHAMPION_ASTORE` expects **5 inputs including `HEART_RATE` and
`RESPIRATORY_RATE`, and no `WBC`**. The platform's serving contract (ONNX
Tier-A, `sas/models/sepsis_train.sas`, `/api/v1/score` payload) is
**4 features: `[SPO2, SYSTOLIC_BP, TEMPERATURE, WBC]`**. Before Tier-B can
score, one of the following must happen:

1. Retrain/publish a champion ASTORE on the platform's 4-feature contract
   (preferred — keeps one contract across Tier-A/Tier-B), or
2. Extend the platform contract to the 5-vital ASTORE schema and update
   the scorer payload, ONNX export contract, and `sepsis_train.sas`.

This is tracked as an open Phase-2 decision; do not score live traffic
until the contract is aligned.

## What we know about the remaining unknowns

| Item | Finding |
|---|---|
| Deployment | SAS Viya for Learners (`vfl-*.engage.sas.com`) — university-affiliated account, LTS 2026.03 |
| Auth for interactive use | **OAuth Bearer tokens work** in an interactive context |
| Standalone/machine-to-machine tokens | **Unverified** — client-credentials and JWT-bearer support unknown on this tenant |
| CAS REST (`cas-shared-default-http`) | Actionsets reachable in principle; scoring action/payload unverified |
| Model Manager / Model Repository | UI access exists in Studio; REST API access unverified |

## CAS REST routing — why attempts 404 and what to try

Per SAS documentation, CAS REST is exposed on Viya through **two**
possible routes; the 404s almost certainly mean the wrong base path was
used, not that CAS REST is unavailable:

1. **HTTP ingress path (most common on Viya):**
   `https://vfl-033.engage.sas.com/cas-shared-default-http/`
   CAS REST endpoints hang off this prefix, e.g.:
   - `GET .../cas-shared-default-http/cas/nodeNames`
   - `GET .../cas-shared-default-http/cas/actions` (lists actionsets)
   - `POST .../cas-shared-default-http/cas/sessions` then
     `POST .../cas-shared-default-http/cas/sessions/{id}/actions/{actionName}`
   SWAT connects to exactly this URL form.
2. **Viya proxy route:** `https://{viya-host}/cas/...` per the CAS REST
   API reference (`POST /cas/cas/sessions` → full path
   `https://vfl-033.engage.sas.com/cas/cas/sessions`).
3. **Direct CAS REST port:** `http://<cas-controller>:8777` — internal
   cluster only; not reachable from outside the Viya deployment.

The ingress can be disabled by the Viya administrator
(`cas-disable-http-ingress.yaml`), so a 404 on both (1) and (2) would
indicate that — an admin question, not a client bug.

### Probe sequence (authenticated, sanitized)

```
GET  https://vfl-033.engage.sas.com/cas-shared-default-http/cas/nodeNames
GET  https://vfl-033.engage.sas.com/cas-shared-default-http/cas/actions
GET  https://vfl-033.engage.sas.com/cas/cas/nodeNames        # alt route
```

A 200 on `nodeNames` proves CAS REST reachability; `cas/actions` then
enumerates the real actionsets so the scoring action can be identified
from evidence instead of guessing `astin/runAstinScore`.

## Remaining Phase-2 verification checklist

Each item below must be verified **with evidence** (sanitized request/
response, no tokens/PHI) before Tier-B is declared integrated:

1. **Scoring action discovery** — first prove CAS REST reachability with
   the probe sequence above, then enumerate actionsets via
   `cas/actions` and confirm whether `astin/runAstinScore` exists;
   if not, identify the supported action (e.g. an `astore` actionset or
   Model Studio publish-score action) and record its exact request
   payload. Result feeds `SAS_VIYA_SCORE_ACTIONSET`/`_ACTION`.
2. **CAS REST scoring proof** — issue a `cas-shared-default-http`
   `table`/`action` transaction via REST (not Studio) that scores a
   small synthetic table through the champion ASTORE; confirm output
   table contents and ROW_ID correlation.
3. **Service auth** — determine whether client-credentials or JWT-bearer
   is supported for non-interactive callers; if only interactive tokens
   exist, document token lifetime and whether a refresh flow is usable
   for a backend (long-lived interactive tokens are not acceptable for
   production). **For whichever auth type works, also verify the token
   lifecycle**: how the backend obtains a new token after expiry
   (client-credentials exchange, refresh token, or re-auth) — Tier-B is
   not integrated until renewal is proven, not just first issuance.
4. **Model Repository REST** — check `/modelPublicationModels` (or the
   LTS-2026.03 equivalent) accessibility with the same auth context;
   record separately from scoring since it is not on the hot path.
5. **Egress** — confirm the hosting environment can reach
   `vfl-033.engage.sas.com` (no IP allowlist/VPN requirement) or document
   the required network path.
6. **Contract alignment** — resolve the 5-input ASTORE vs 4-feature
   platform contract discrepancy (see above) before any live scoring.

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
