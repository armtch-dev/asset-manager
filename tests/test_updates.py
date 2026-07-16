"""Tests for the sidebar update-check (app.services.updates)."""

import time

import httpx
import pytest

from app.config import get_settings
from app.services import updates as updates_module
from app.web import templates
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Every test starts from a cold, non-refreshing cache."""
    updates_module._cache["latest"] = None
    updates_module._cache["state"] = "unknown"
    updates_module._cache["checked_at"] = 0.0
    updates_module._cache["refreshing"] = False
    updates_module._warned = False
    yield


@pytest.fixture()
def web_admin(client):
    response = client.post(
        "/login", data={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return client


def _enable_update_check(monkeypatch, *, token: str = "") -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "update_check", True)
    monkeypatch.setattr(settings, "update_check_token", token)


# --- version parsing / comparison ---------------------------------------------------


@pytest.mark.parametrize(
    "current,latest,expected",
    [
        ("0.9.9", "v0.10.0", "update_available"),
        ("0.10.0", "v0.9.9", "up_to_date"),
        ("0.3.1", "v0.3.1", "up_to_date"),
        ("0.3.1", "v0.3.2", "update_available"),
        ("1.0.0", "1.0.0", "up_to_date"),
    ],
)
def test_compare_versions(current, latest, expected):
    assert updates_module._compare(current, latest) == expected


@pytest.mark.parametrize("tag", [None, "", "v", "garbage", "v1.2.x", "not-a-version"])
def test_parse_version_junk_returns_none(tag):
    assert updates_module._parse_version(tag) is None


def test_parse_version_strips_leading_v():
    assert updates_module._parse_version("v0.10.0") == (0, 10, 0)
    assert updates_module._parse_version("0.10.0") == (0, 10, 0)


def test_compare_unparseable_tag_is_unknown():
    assert updates_module._compare("garbage", "v1.0.0") == "unknown"
    assert updates_module._compare("1.0.0", "garbage") == "unknown"


# --- _fetch_latest_tag / _refresh ----------------------------------------------------


def test_fetch_latest_tag_parses_tag_name(monkeypatch):
    _enable_update_check(monkeypatch)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json={"tag_name": "v9.9.9"}))
    assert updates_module._fetch_latest_tag() == "v9.9.9"


def test_fetch_latest_tag_unauthorized_returns_none(monkeypatch):
    _enable_update_check(monkeypatch)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(401))
    assert updates_module._fetch_latest_tag() is None


def test_fetch_latest_tag_network_error_returns_none(monkeypatch):
    _enable_update_check(monkeypatch)

    def boom(*a, **k):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(httpx, "get", boom)
    assert updates_module._fetch_latest_tag() is None


def test_fetch_latest_tag_sends_bearer_token_when_set(monkeypatch):
    _enable_update_check(monkeypatch, token="s3cr3t")
    captured = {}

    def fake_get(url, *, headers=None, timeout=None):
        captured["headers"] = headers
        return httpx.Response(200, json={"tag_name": "v1.0.0"})

    monkeypatch.setattr(httpx, "get", fake_get)
    updates_module._fetch_latest_tag()
    assert captured["headers"]["Authorization"] == "Bearer s3cr3t"
    assert captured["headers"]["Accept"] == "application/vnd.github+json"


def test_fetch_latest_tag_omits_auth_header_when_no_token(monkeypatch):
    _enable_update_check(monkeypatch, token="")
    captured = {}

    def fake_get(url, *, headers=None, timeout=None):
        captured["headers"] = headers
        return httpx.Response(200, json={"tag_name": "v1.0.0"})

    monkeypatch.setattr(httpx, "get", fake_get)
    updates_module._fetch_latest_tag()
    assert "Authorization" not in captured["headers"]


def test_refresh_sets_update_available_when_newer(monkeypatch):
    _enable_update_check(monkeypatch)
    monkeypatch.setattr(updates_module, "_current_version", lambda: "0.3.0")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json={"tag_name": "v0.4.0"}))
    updates_module._refresh()
    assert updates_module._cache["state"] == "update_available"
    assert updates_module._cache["latest"] == "v0.4.0"
    assert updates_module._cache["refreshing"] is False


def test_refresh_sets_up_to_date_when_equal(monkeypatch):
    _enable_update_check(monkeypatch)
    monkeypatch.setattr(updates_module, "_current_version", lambda: "0.3.0")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json={"tag_name": "v0.3.0"}))
    updates_module._refresh()
    assert updates_module._cache["state"] == "up_to_date"


def test_refresh_sets_unknown_on_unauthorized(monkeypatch):
    _enable_update_check(monkeypatch)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(401))
    updates_module._refresh()
    assert updates_module._cache["state"] == "unknown"
    assert updates_module._cache["latest"] is None


def test_refresh_sets_unknown_on_network_error(monkeypatch):
    _enable_update_check(monkeypatch)

    def boom(*a, **k):
        raise httpx.ConnectError("nope")

    monkeypatch.setattr(httpx, "get", boom)
    updates_module._refresh()
    assert updates_module._cache["state"] == "unknown"


def test_warn_once_logs_a_single_warning(monkeypatch, caplog):
    _enable_update_check(monkeypatch)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(401))
    with caplog.at_level("WARNING", logger="app.services.updates"):
        updates_module._refresh()
        updates_module._cache["checked_at"] = 0.0  # force staleness again
        updates_module._refresh()
    assert len(caplog.records) == 1


# --- get_update_status: caching / single-flight / disabled --------------------------


def test_disabled_returns_unknown_with_zero_http(monkeypatch):
    monkeypatch.setattr(get_settings(), "update_check", False)
    calls = []
    monkeypatch.setattr(httpx, "get", lambda *a, **k: calls.append(1))
    status = updates_module.get_update_status()
    assert status["state"] == "unknown"
    assert status["latest"] is None
    assert calls == []


def test_fresh_cache_returned_without_http(monkeypatch):
    _enable_update_check(monkeypatch)
    updates_module._cache.update(
        {"latest": "v0.3.0", "state": "up_to_date", "checked_at": time.time(), "refreshing": False}
    )
    calls = []
    monkeypatch.setattr(httpx, "get", lambda *a, **k: calls.append(1))
    status = updates_module.get_update_status()
    assert status["latest"] == "v0.3.0"
    assert status["state"] == "up_to_date"
    assert calls == []


def test_stale_cache_returns_immediately_and_refreshes_once_in_background(monkeypatch):
    _enable_update_check(monkeypatch)
    updates_module._cache.update(
        {"latest": None, "state": "unknown", "checked_at": 0.0, "refreshing": False}
    )
    calls = []

    def fake_get(*a, **k):
        calls.append(1)
        return httpx.Response(200, json={"tag_name": "v9.0.0"})

    monkeypatch.setattr(httpx, "get", fake_get)
    # Patch the thread-spawning indirection to run the refresh inline so the
    # test can observe its effect deterministically instead of racing a thread.
    monkeypatch.setattr(updates_module, "_start_refresh", updates_module._refresh)

    status = updates_module.get_update_status()

    assert status["state"] == "unknown"  # stale/unknown value returned immediately
    assert len(calls) == 1  # exactly one refresh fired

    # Cache is now warm; a second call must not fire another refresh.
    status2 = updates_module.get_update_status()
    assert status2["latest"] == "v9.0.0"
    assert status2["state"] == "update_available"
    assert len(calls) == 1


def test_no_stacked_refresh_when_one_already_in_flight(monkeypatch):
    _enable_update_check(monkeypatch)
    updates_module._cache.update(
        {"latest": None, "state": "unknown", "checked_at": 0.0, "refreshing": True}
    )
    started = []
    monkeypatch.setattr(updates_module, "_start_refresh", lambda: started.append(1))
    updates_module.get_update_status()
    assert started == []


# --- footer rendering ----------------------------------------------------------------


def test_footer_renders_up_to_date(web_admin, monkeypatch):
    monkeypatch.setitem(
        templates.env.globals, "get_update_status",
        lambda: {"current": "0.3.0", "latest": None, "state": "up_to_date"},
    )
    response = web_admin.get("/")
    assert response.status_code == 200
    assert "v0.3.0" in response.text
    assert "Up to date" in response.text


def test_footer_renders_update_available_with_release_link(web_admin, monkeypatch):
    monkeypatch.setitem(
        templates.env.globals, "get_update_status",
        lambda: {"current": "0.3.0", "latest": "v0.4.0", "state": "update_available"},
    )
    response = web_admin.get("/")
    assert response.status_code == 200
    assert "v0.4.0 available" in response.text
    assert "https://github.com/armtch-dev/asset-manager/releases" in response.text


def test_footer_shows_no_indicator_when_unknown(web_admin, monkeypatch):
    monkeypatch.setitem(
        templates.env.globals, "get_update_status",
        lambda: {"current": "0.3.0", "latest": None, "state": "unknown"},
    )
    response = web_admin.get("/")
    assert response.status_code == 200
    assert "v0.3.0" in response.text
    assert "Up to date" not in response.text
    assert "available" not in response.text
