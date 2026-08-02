"""Tests for deployment-security settings: ALLOWED_HOSTS parsing + enforcement."""

import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import PLACEHOLDER_SECRET_KEY, Settings, get_settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ("   ", []),
        (",  ,", []),
        ("assets.example-corp.com", ["assets.example-corp.com"]),
        ("https://assets.example-corp.com", ["assets.example-corp.com"]),
        ("http://assets.example-corp.com/path/x", ["assets.example-corp.com"]),
        ("127.0.0.1:8901", ["127.0.0.1"]),
        ("*.example-corp.com", ["*.example-corp.com"]),
        ("  HTTPS://Example.COM:443/x  ", ["example.com"]),
        ("a.com, b.com ,, c.com", ["a.com", "b.com", "c.com"]),
    ],
)
def test_parsed_allowed_hosts(raw, expected):
    assert Settings(allowed_hosts=raw).parsed_allowed_hosts() == expected


def _app_with_allowed_hosts(monkeypatch, value):
    settings = Settings(allowed_hosts=value)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    return main.create_app()


# Host checking runs before routing, so any path exercises it; /api/openapi.json
# is used instead of /api/v1/healthz because healthz is deliberately exempt.
PROTECTED_PATH = "/api/openapi.json"


def test_allowed_hosts_enforced(monkeypatch):
    app = _app_with_allowed_hosts(monkeypatch, "assets.example.com")
    with TestClient(app) as client:
        disallowed = client.get(PROTECTED_PATH, headers={"Host": "evil.example.net"})
        assert disallowed.status_code == 400

        allowed = client.get(PROTECTED_PATH, headers={"Host": "assets.example.com"})
        assert allowed.status_code == 200


def test_allowed_hosts_strips_port_from_request(monkeypatch):
    app = _app_with_allowed_hosts(monkeypatch, "assets.example.com")
    with TestClient(app) as client:
        # The port on the incoming Host header is ignored during matching.
        resp = client.get(PROTECTED_PATH, headers={"Host": "assets.example.com:8443"})
        assert resp.status_code == 200


def test_empty_allowed_hosts_accepts_any_host(monkeypatch):
    app = _app_with_allowed_hosts(monkeypatch, "")
    with TestClient(app) as client:
        resp = client.get(PROTECTED_PATH, headers={"Host": "anything.example.com"})
        assert resp.status_code == 200


def test_healthz_answers_despite_unlisted_host(monkeypatch):
    """The container HEALTHCHECK reaches the app over 127.0.0.1, never a listed host."""
    app = _app_with_allowed_hosts(monkeypatch, "assets.example.com")
    with TestClient(app) as client:
        resp = client.get("/api/v1/healthz", headers={"Host": "127.0.0.1:8080"})
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/api/v1/healthz/", "/api/v1/healthzz", "/api/v1"])
def test_only_the_exact_healthz_path_is_exempt(monkeypatch, path):
    app = _app_with_allowed_hosts(monkeypatch, "assets.example.com")
    with TestClient(app) as client:
        assert client.get(path, headers={"Host": "127.0.0.1:8080"}).status_code == 400


def test_placeholder_secret_key_rejected_in_production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SECRET_KEY", PLACEHOLDER_SECRET_KEY)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="placeholder"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_placeholder_secret_key_allowed_in_development(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("SECRET_KEY", PLACEHOLDER_SECRET_KEY)
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.secret_key == PLACEHOLDER_SECRET_KEY
    finally:
        get_settings.cache_clear()
