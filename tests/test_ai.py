"""AI provider layer + import-assistant tests (httpx.MockTransport, no live calls)."""

import json

import httpx
import pytest

from app.config import Settings, get_settings
from app.services import ai as ai_service
from tests.helpers import category_id, create_asset, create_person

PROVIDER_JSON = {
    "choices": [
        {
            "message": {
                "content": json.dumps(
                    {
                        "name": "MacBook Pro 14",
                        "brand": "Apple",
                        "model": "A2442",
                        "serial_number": "C02XL0GHJGH5",
                        "category": "Laptop",
                        "vendor": "Acme Resellers",
                        "cost": "1999.00",
                        "currency": "usd",
                        "purchase_date": "2026-01-15",
                        "condition": "good",
                    }
                )
            }
        }
    ]
}


@pytest.fixture
def ai_configured(monkeypatch):
    """Point the AI client at a mock transport and enable the settings."""
    settings = get_settings()
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "ai_base_url", "https://mock-ai.example/v1")
    monkeypatch.setattr(settings, "ai_model", "mock/model")
    monkeypatch.setattr(ai_service, "RETRY_BACKOFF_SECONDS", 0.0)
    return settings


def _mock_client(handler):
    transport = httpx.MockTransport(handler)
    return httpx.Client(base_url="https://mock-ai.example/v1", transport=transport)


@pytest.fixture
def mock_provider(monkeypatch, ai_configured):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=PROVIDER_JSON)

    client = _mock_client(handler)
    monkeypatch.setattr(ai_service, "_client", lambda: client)
    return calls


def test_ai_disabled_endpoints_404(admin_client):
    assert admin_client.post("/api/v1/ai/test").status_code == 404
    assert (
        admin_client.post("/api/v1/ai/import-assistant", json={"text": "a laptop"}).status_code
        == 404
    )


def test_ai_endpoints_require_auth(client):
    assert client.post("/api/v1/ai/test").status_code == 401
    assert (
        client.post("/api/v1/ai/import-assistant", json={"text": "a laptop"}).status_code
        == 401
    )


def test_test_endpoint_reports_ok(admin_client, mock_provider):
    response = admin_client.post("/api/v1/ai/test")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["model"] == "mock/model"
    assert "responded in" in body["message"]


def test_import_assistant_resolves_lookups_and_validates(admin_client, db, mock_provider):
    response = admin_client.post(
        "/api/v1/ai/import-assistant", json={"text": "3× MacBook Pro 14 invoice"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    proposal = body["proposal"]
    assert proposal["name"] == "MacBook Pro 14"
    assert proposal["serial_number"] == "C02XL0GHJGH5"
    assert proposal["category_id"] == category_id(admin_client)  # "Laptop" resolved
    assert proposal["cost"] == "1999.00"
    assert proposal["currency"] == "USD"
    assert proposal["purchase_date"] == "2026-01-15"
    assert proposal["condition"] == "good"
    assert "vendor_id" not in proposal  # unknown vendor -> warning, never auto-created
    assert any("Acme Resellers" in warning for warning in body["warnings"])

    # An ai_request audit entry was written for the generation.
    from sqlalchemy import select

    from app.models import AuditLog

    entries = db.scalars(
        select(AuditLog).where(AuditLog.action == "ai_request").order_by(AuditLog.id)
    ).all()
    assert entries[-1].entity_type == "ai"
    assert entries[-1].diff["after"]["kind"] == "asset_import_assistant"


def test_import_assistant_unparseable_response(admin_client, monkeypatch, ai_configured):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})

    monkeypatch.setattr(ai_service, "_client", lambda: _mock_client(handler))
    response = admin_client.post("/api/v1/ai/import-assistant", json={"text": "x"})
    assert response.status_code == 422


def test_import_assistant_upstream_500_is_502(admin_client, monkeypatch, ai_configured):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    monkeypatch.setattr(ai_service, "_client", lambda: _mock_client(handler))
    response = admin_client.post("/api/v1/ai/import-assistant", json={"text": "x"})
    assert response.status_code == 502


def test_import_assistant_retries_on_429(admin_client, monkeypatch, ai_configured):
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json=PROVIDER_JSON)

    monkeypatch.setattr(ai_service, "_client", lambda: _mock_client(handler))
    response = admin_client.post("/api/v1/ai/import-assistant", json={"text": "x"})
    assert response.status_code == 200
    assert attempts["count"] == 2


def test_import_assistant_input_size_cap(admin_client, monkeypatch, ai_configured, mock_provider):
    monkeypatch.setattr(get_settings(), "ai_max_input_chars", 10)
    response = admin_client.post("/api/v1/ai/import-assistant", json={"text": "x" * 11})
    assert response.status_code == 422


def test_import_assistant_empty_text_rejected(admin_client, mock_provider):
    assert (
        admin_client.post("/api/v1/ai/import-assistant", json={"text": ""}).status_code
        == 422
    )


# --- Web flow ------------------------------------------------------------------------


def test_ai_import_web_flow_creates_asset(admin_client, mock_provider):
    modal = admin_client.get("/assets/ai-import")
    assert modal.status_code == 200
    assert "AI import" in modal.text

    draft = admin_client.post("/assets/ai-import", data={"text": "MacBook invoice"})
    assert draft.status_code == 200
    assert "Review AI draft" in draft.text
    assert 'value="MacBook Pro 14"' in draft.text

    save = admin_client.post(
        "/assets/ai-import/save",
        data={"name": "MacBook Pro 14", "category_id": category_id(admin_client)},
    )
    assert save.status_code == 200
    location = save.headers.get("HX-Redirect", "")
    assert location.startswith("/assets/")
    new_id = int(location.rsplit("/", 1)[1])
    detail = admin_client.get(f"/api/v1/assets/{new_id}")
    assert detail.status_code == 200
    assert detail.json()["name"] == "MacBook Pro 14"


def test_ai_import_web_flow_invalid_save_rerenders(admin_client, mock_provider):
    save = admin_client.post("/assets/ai-import/save", data={"name": ""})
    assert save.status_code == 422
    assert "Review AI draft" in save.text
    assert "field is required" in save.text or "required" in save.text


def test_ai_import_web_requires_admin(client, viewer_client, mock_provider):
    # Unauthenticated (no session cookie) -> redirect to login.
    anon = client.get("/assets/ai-import", follow_redirects=False)
    assert anon.status_code == 303
    # Viewer role with a bearer token but no session cookie -> same redirect
    # (the web deps only read the session cookie, not the Authorization header).
    assert viewer_client.get("/assets/ai-import", follow_redirects=False).status_code == 303


# --- Config validation ---------------------------------------------------------------


def test_ai_settings_validation():
    from app.config import normalize_ai_base_url, validate_ai_settings

    settings = Settings(ai_enabled=False)
    validate_ai_settings(settings)  # no-op when disabled

    settings = Settings(ai_enabled=True, ai_base_url="", ai_model="m")
    with pytest.raises(RuntimeError, match="AI_BASE_URL"):
        validate_ai_settings(settings)

    settings = Settings(ai_enabled=True, ai_base_url="https://x.example/v1", ai_model="")
    with pytest.raises(RuntimeError, match="AI_MODEL"):
        validate_ai_settings(settings)

    settings = Settings(
        ai_enabled=True, ai_base_url="openrouter.ai/api/v1", ai_model="m"
    )
    validate_ai_settings(settings)
    assert settings.ai_base_url == "https://openrouter.ai/api/v1"

    assert normalize_ai_base_url("http://localhost:11434/v1") == "http://localhost:11434/v1"
    with pytest.raises(RuntimeError):
        normalize_ai_base_url("ftp://nope.example")


def test_assignment_dialog_preserves_draft_but_excludes_current_holder(admin_client):
    asset = create_asset(admin_client)
    owner = create_person(admin_client)
    other = create_person(admin_client, email="other@example.com")
    url = f"/assets/{asset['id']}"
    admin_client.post(f"{url}/assign", data={"person_id": owner["id"]})
    # Simulate a stale picker: this person already holds the asset.
    conflict = admin_client.post(
        f"{url}/reassign", data={"person_id": owner["id"], "note": "replace <cable>"}
    )
    assert conflict.status_code == 409
    assert 'role="alert"' in conflict.text
    assert "replace &lt;cable&gt;</textarea>" in conflict.text
    assert f'<option value="{owner["id"]}"' not in conflict.text
    assert f'<option value="{other["id"]}"' in conflict.text
    # A competing assignment keeps the still-eligible selection.
    conflict = admin_client.post(f"{url}/assign", data={"person_id": other["id"]})
    assert conflict.status_code == 409
    assert f'<option value="{other["id"]}" selected>' in conflict.text


def test_disabled_ai_has_no_source_form_or_action(admin_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_enabled", False)
    assert '/assets/ai-import' not in admin_client.get("/assets").text
    modal = admin_client.get("/assets/ai-import")
    assert "AI is not enabled" in modal.text
    assert "<textarea" not in modal.text
    for suffix in ("", "/save"):
        response = admin_client.post(f"/assets/ai-import{suffix}", data={"text": "invoice"})
        assert response.status_code == 404
        assert "Generate draft" not in response.text
        assert "invoice" not in response.text


def test_ai_source_can_be_corrected_and_retried(admin_client, ai_configured, monkeypatch):
    assert 'hx-get="/assets/ai-import"' in admin_client.get("/assets").text
    asset = create_asset(admin_client)
    monkeypatch.setattr(ai_configured, "ai_max_input_chars", 5)
    for url in ("/assets/ai-import", f"/assets/{asset['id']}/warranty/paste"):
        response = admin_client.post(url, data={"text": "invoice </textarea>"})
        assert response.status_code == 422
        assert 'role="alert"' in response.text
        assert response.text.index("configured AI provider") < response.text.index("<textarea")
        assert "invoice &lt;/textarea&gt;</textarea>" in response.text
        assert f'hx-post="{url}"' in response.text


def test_ai_review_shows_inline_errors_without_losing_fields(admin_client, ai_configured):
    response = admin_client.post(
        "/assets/ai-import/save",
        data={"name": "Desk", "category_id": category_id(admin_client), "model": "m" * 151},
    )
    assert response.status_code == 422
    assert 'value="Desk"' in response.text
    assert 'aria-invalid="true" aria-describedby="model-error"' in response.text
    assert 'id="model-error"' in response.text


def test_slow_ai_form_does_not_block_other_requests(admin_client, monkeypatch, ai_configured):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()

    def slow_proposal(*args):
        entered.set()
        release.wait(timeout=5)
        return {"name": "Draft"}, []

    monkeypatch.setattr(ai_service, "asset_import_proposal", slow_proposal)
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(admin_client.post, "/assets/ai-import", data={"text": "invoice"})
        try:
            assert entered.wait(timeout=2), "AI request never reached the service"
            health = executor.submit(admin_client.get, "/api/v1/healthz")
            assert health.result(timeout=2).status_code == 200
            assert not pending.done(), "AI service should still be waiting"
        finally:
            release.set()
        assert pending.result(timeout=2).status_code == 200
