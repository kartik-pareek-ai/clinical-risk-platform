# OIDC / Identity Provider Setup

The API validates bearer tokens as **JWTs against a JWKS endpoint**
(`app/auth/oidc.py`). Any OIDC provider works — the claims contract is:

| Claim | Required | Meaning |
|---|---|---|
| `iss` | yes (prod) | must equal `OIDC_ISSUER` |
| `aud` | yes (prod) | must equal `OIDC_AUDIENCE` |
| `sub` | yes | user identifier → audit `actor` |
| `tenant_id` | yes | tenant scope (also enforced by Postgres RLS) |
| `role` | yes | `admin` / `clinician` / `auditor` / `viewer` / `integration` / `breakglass` |
| `attributes` | optional | ABAC claims (department, unit, clearance…) |
| `mfa_verified` | optional | bool |

## Option A — Free real OIDC tenant (Auth0)

1. Create a free Auth0 tenant → **Applications → Create Application** (SPA or M2M).
2. Note **Domain** (e.g. `dev-xxx.us.auth0.com`), **Client ID**, **Client Secret**.
3. **Actions → Login** (or a post-login Action) to inject custom claims:

   ```js
   exports.onExecutePostLogin = async (event, api) => {
     api.idToken.setCustomClaim("tenant_id", event.user.app_metadata?.tenant_id || "00000000-0000-0000-0000-000000000001");
     api.idToken.setCustomClaim("role", event.user.app_metadata?.role || "clinician");
   };
   ```

   Set `tenant_id`/`role` in each user's `app_metadata` (User Management → user → app_metadata).
4. Get a token: `POST https://{domain}/oauth/token` (client_credentials for M2M, or authorization_code for SPA).
5. Configure `.env`:

   ```
   OIDC_ISSUER=https://{domain}/
   OIDC_JWKS_URL=https://{domain}/.well-known/jwks.json
   OIDC_AUDIENCE=https://api.clinical-risk.local
   OIDC_CLIENT_ID={client-id}
   ```

   Ensure the access token's `aud` matches `OIDC_AUDIENCE` (create an API in Auth0 → "APIs" → set Identifier to that audience).

## Option B — Okta

Same pattern: Authorization Server → metadata at
`https://{domain}/oauth2/{authServerId}/.well-known/openid-configuration`;
JWKS at `.../v1/keys`. Use a **Custom Authorization Server** and an
**Access Policy + Rule** to emit `tenant_id`/`role` claims.

## Option C — Microsoft Entra ID

JWKS: `https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys`.
Use **App Roles** or **Claims Mapping** to emit `tid`/`roles`; map `tid`
→ `tenant_id` in the token via optional claims or a claims-transformation
policy. `verify_iss` accepts the v2 issuer pattern.

## Option D — Local dev (no cloud account)

```bash
python scripts/mint_dev_token.py --init
python scripts/mint_dev_token.py --serve-jwks   # JWKS on :8901
python scripts/mint_dev_token.py --role clinician  # prints JWT
```

`.env`:

```
OIDC_ISSUER=http://localhost:8901
OIDC_JWKS_URL=http://localhost:8901/dev_jwks.json
OIDC_AUDIENCE=clinical-risk-api
```

Dev keys live in `backend/keys/` (gitignored). Never reuse them outside
dev — they are unsigned-trust local material.

## Production checklist

- `APP_ENV=production` → API **refuses to start serving auth** unless
  issuer + JWKS URL + audience are all set, and the dev static token is
  ignored entirely.
- Rotate `DEV_STATIC_TOKEN` out of `.env` — it is dev-only by design.
- Enforce MFA at the IdP; the API records `mfa_verified` for break-glass
  decisions but does not itself enforce MFA (Phase 4 adds step-up auth
  for `breakglass` role grants).
