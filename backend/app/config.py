from functools import lru_cache
from typing import Literal
from urllib.parse import quote, urlsplit

from pydantic import Field, model_validator

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    app_name: str = "clinical-risk-platform"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    log_level: str = "INFO"

    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "clinical_risk"
    postgres_user: str = "app"
    postgres_password: str = ""          # bootstrap superuser (init only)
    postgres_app_password: str = ""      # runtime `app` role password
    database_url: str = ""

    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: str = ""
    redis_url: str = ""

    oidc_issuer: str = ""
    oidc_jwks_url: str = ""
    oidc_audience: str = "clinical-risk-api"
    oidc_client_id: str = "clinical-risk-web"
    dev_static_token: str = ""
    cors_allowed_origins: list[str] = []

    sas_viya_base_url: str = ""
    sas_viya_user_token: str = ""
    sas_cas_http_path: str = "/cas-shared-default-http/"
    sas_model_repository_path: str = "/modelRepository"
    sas_viya_model_version: str = ""        # reported as model_version on Tier-B scores
    sas_viya_astore_name: str = ""          # e.g. _9D11BA83DF49408F968B79D4986B2.astore
    # CAS REST v4 scoring action, expressed as "actionset.action".
    # astin/runAstinScore is confirmed UNAVAILABLE on the Viya for
    # Learners tenant — default targets astore.score, verified to
    # exist in SAS Studio on that tenant.
    sas_viya_score_actionset: str = "astore"
    sas_viya_score_action: str = "score"
    sas_viya_score_caslib: str = "CASUSER"
    # Optional JSON object merged into the score action args last —
    # escape hatch for tenant-specific astore.score argument names
    # while the live payload contract is still being verified.
    sas_viya_score_extra_args: str = ""

    scoring_adapter: str = "mock"  # mock | onnx | viya_rest
    # Synchronous hot path (/api/v1/score, /api/v1/fhir/score):
    #   auto   → Tier-B Viya when configured+reachable, else Tier-A ONNX
    #   tier_a → ONNX only (Phase 2 behavior)
    #   tier_b → Viya only; falls back to flagged priors when unreachable
    hot_path_scorer: str = "auto"
    drift_baseline_path: str = ""   # defaults to models/sepsis_baseline.json
    drift_min_samples: int = 30
    scoring_batch_size: int = Field(default=50, gt=0)
    scoring_batch_window_ms: int = Field(default=3000, ge=0, le=30000)
    sas_call_timeout_ms: int = 8000
    sas_breaker_failure_threshold: int = 5
    sas_breaker_reset_timeout_s: int = 30

    onnx_sepsis_model_path: str = "/models/sepsis_tier_a.onnx"
    # Optional operator-pinned SHA-256 of the ONNX artifact. When set,
    # the artifact is verified at load and a mismatch refuses to load.
    onnx_model_sha256: str = ""
    tier_a_alert_threshold: float = 0.5
    score_audit_log_path: str = "logs/scoring_audit.jsonl"
    score_audit_backend: Literal["postgres", "jsonl"] = "postgres"

    kms_provider: str = "local"  # local | aws | azure
    local_kek: str = ""           # "2:material" sets current KEK version 2
    local_kek_ring: str = ""      # "1:oldkey,2:olderkey" retained for decrypt
    phi_token_secret: str = ""   # HMAC secret for patient tokens — REQUIRED in prod
    work_envelope_secret: str = ""  # HMAC key signing Redis work envelopes — REQUIRED in prod
    aws_kms_key_id: str = ""
    aws_region: str = ""
    azure_key_vault_url: str = ""
    azure_kek_key_name: str = "phi-dek"

    audit_seal_interval_hours: int = 24
    data_retention_days: int = 2190
    # Per-process token-bucket limit for /api/* (per bearer-token hash or
    # client IP). Set 0 to disable — only for trusted internal use.
    rate_limit_requests_per_minute: int = 120

    @model_validator(mode="after")
    def validate_browser_and_identity_settings(self) -> "Settings":
        def split(value: str):
            if not value or any(ch.isspace() or ord(ch) < 32 for ch in value):
                raise ValueError("invalid URL")
            parsed = urlsplit(value)
            if not parsed.hostname or parsed.username is not None or parsed.fragment:
                raise ValueError("invalid URL")
            _ = parsed.port  # Validate a supplied port, including its range.
            return parsed

        if self.oidc_jwks_url:
            try:
                url = split(self.oidc_jwks_url)
                dev_loopback = (
                    not self.is_production and url.scheme == "http"
                    and url.hostname in {"localhost", "127.0.0.1", "::1"}
                )
                if url.scheme != "https" and not dev_loopback:
                    raise ValueError("insecure scheme")
            except ValueError:
                raise ValueError("OIDC_JWKS_URL must use HTTPS (HTTP loopback is allowed in dev/test)") from None

        for origin in self.cors_allowed_origins:
            try:
                url = split(origin)
                if (
                    url.scheme not in {"https", "http"}
                    or (self.is_production and url.scheme != "https")
                    or origin != f"{url.scheme}://{url.netloc}"
                    or "*" in url.netloc or "\\" in url.netloc
                ):
                    raise ValueError("not an explicit browser origin")
            except ValueError:
                raise ValueError("CORS_ALLOWED_ORIGINS must contain explicit origins (HTTPS in production)") from None
        return self

    @property
    def is_production(self) -> bool:
        # Anything not explicitly dev/test is treated as production so a
        # misspelled APP_ENV cannot silently enable dev-only controls.
        return self.app_env.lower() not in {"development", "dev", "test", "local"}

    @property
    def dsn(self) -> str:
        if self.database_url:
            return self.database_url
        app_password = self.postgres_app_password or self.postgres_password
        user = quote(self.postgres_user, safe="")
        password = quote(app_password, safe="")
        return (
            f"postgresql://{user}:{password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def redis_dsn(self) -> str:
        if self.redis_url:
            return self.redis_url
        auth = f":{quote(self.redis_password, safe='')}@" if self.redis_password else ""
        return f"redis://{auth}{self.redis_host}:{self.redis_port}/0"


@lru_cache
def get_settings() -> Settings:
    return Settings()
