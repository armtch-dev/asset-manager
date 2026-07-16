"""Tests for deployment-security settings: ALLOWED_HOSTS parsing + enforcement."""

import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import Settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ("   ", []),
        (",  ,", []),
        ("assets.aromatech.org", ["assets.aromatech.org"]),
        ("https://assets.aromatech.org", ["assets.aromatech.org"]),
        ("http://assets.aromatech.org/path/x", ["assets.aromatech.org"]),
        ("127.0.0.1:8901", ["127.0.0.1"]),
        ("*.aromatech.org", ["*.aromatech.org"]),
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


def test_allowed_hosts_enforced(monkeypatch):
    app = _app_with_allowed_hosts(monkeypatch, "assets.example.com")
    with TestClient(app) as client:
        disallowed = client.get("/api/v1/healthz", headers={"Host": "evil.example.net"})
        assert disallowed.status_code == 400

        allowed = client.get("/api/v1/healthz", headers={"Host": "assets.example.com"})
        assert allowed.status_code == 200


def test_allowed_hosts_strips_port_from_request(monkeypatch):
    app = _app_with_allowed_hosts(monkeypatch, "assets.example.com")
    with TestClient(app) as client:
        # The port on the incoming Host header is ignored during matching.
        resp = client.get("/api/v1/healthz", headers={"Host": "assets.example.com:8443"})
        assert resp.status_code == 200


def test_empty_allowed_hosts_accepts_any_host(monkeypatch):
    app = _app_with_allowed_hosts(monkeypatch, "")
    with TestClient(app) as client:
        resp = client.get("/api/v1/healthz", headers={"Host": "anything.example.com"})
        assert resp.status_code == 200
