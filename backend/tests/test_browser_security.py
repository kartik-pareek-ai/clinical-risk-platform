import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.main import app


@pytest.mark.parametrize("env,url", [
    ("staging", "http://localhost:8901/keys"),
    ("production", "http://keys.example.com/jwks"),
    ("development", "http://keys.example.com/jwks"),
    ("development", "file:///tmp/jwks.json"),
    ("production", "https://"),
])
def test_insecure_jwks_configuration_fails(env, url):
    with pytest.raises(ValidationError, match="OIDC_JWKS_URL"):
        Settings(_env_file=None, app_env=env, oidc_jwks_url=url)


@pytest.mark.parametrize("env,url", [
    ("test", "http://[::1]:8901/keys"),
    ("development", "http://localhost:8901/keys"),
    ("production", "https://keys.example.com/jwks"),
])
def test_supported_jwks_configuration(env, url):
    assert Settings(_env_file=None, app_env=env, oidc_jwks_url=url).oidc_jwks_url == url


def test_frames_are_denied_even_for_unauthorized_requests():
    response = TestClient(app).get("/api/v1/audit/scores")
    assert response.status_code in (401, 403)
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("origin", ["*", "https://*.example.com", "http://localhost", "https://host/path"])
def test_production_requires_explicit_https_origins(origin):
    with pytest.raises(ValidationError, match="CORS_ALLOWED_ORIGINS"):
        Settings(_env_file=None, app_env="production", cors_allowed_origins=[origin])
