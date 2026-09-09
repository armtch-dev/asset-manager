import hashlib
import hmac
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models import Category, License, Webhook, WebhookDelivery, utcnow
from app.schemas.assets import AssetCreate
from app.schemas.webhooks import WebhookCreate
from app.services import assets as assets_service
from app.services import webhooks as webhooks_module
from app.services.auth import Actor

ACTOR = Actor(kind="user", id=1, label="tester@test.local", role="admin")
SECRET = "supersecrethmackey123"


class InlineExecutor:
    """Runs submitted deliveries synchronously in the caller's thread."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)


class PostRecorder:
    """Stand-in for httpx.post that records every call."""

    def __init__(self, responder=None):
        self.calls: list[dict] = []
        self.responder = responder or (lambda call: httpx.Response(200))

    def __call__(self, url, *, content=None, headers=None, timeout=None):
        call = {"url": url, "content": content, "headers": headers, "timeout": timeout}
        self.calls.append(call)
        result = self.responder(call)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture()
def wh_env(db, engine, monkeypatch):
    """Fresh webhook sessions on the test engine; inline executor; no backoff sleeps."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(webhooks_module, "get_session_factory", lambda: factory)
    monkeypatch.setattr(webhooks_module, "_executor", InlineExecutor())
    monkeypatch.setattr(webhooks_module, "BACKOFF_SECONDS", (0.0, 0.0))
    return factory


@pytest.fixture()
def recorder(monkeypatch):
    rec = PostRecorder()
    monkeypatch.setattr(httpx, "post", rec)
    return rec


def make_webhook(db, name="n8n", url="https://n8n.example.com/hook", secret=None,
                 events=("asset.created",), enabled=True) -> Webhook:
    payload = WebhookCreate(name=name, url=url, secret=secret, events=list(events),
                            enabled=enabled)
    return webhooks_module.create_webhook(db, payload, ACTOR)


def deliveries_for(db, webhook_id: int) -> list[WebhookDelivery]:
    db.expire_all()  # deliveries are written by a different session
    return list(db.scalars(
        select(WebhookDelivery).where(WebhookDelivery.webhook_id == webhook_id)
        .order_by(WebhookDelivery.id.asc())
    ))


# --- CRUD + masking ----------------------------------------------------------------


def test_api_crud_and_secret_masking(admin_client):
    created = admin_client.post("/api/v1/webhooks", json={
        "name": "n8n prod",
        "url": "https://n8n.example.com/webhook/assets",
        "secret": SECRET,
        "events": ["asset.created", "sync.failed"],
    })
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["secret"] == "•••" + SECRET[-4:]
    assert SECRET not in created.text
    assert body["events"] == ["asset.created", "sync.failed"]
    assert body["enabled"] is True
    assert body["last_delivery_at"] is None

    webhook_id = body["id"]
    detail = admin_client.get(f"/api/v1/webhooks/{webhook_id}")
    assert detail.status_code == 200
    assert SECRET not in detail.text

    listing = admin_client.get("/api/v1/webhooks")
    assert listing.status_code == 200
    assert SECRET not in listing.text

    # Patch without a secret keeps the stored one.
    patched = admin_client.patch(f"/api/v1/webhooks/{webhook_id}",
                                 json={"events": ["person.created"], "enabled": False})
    assert patched.status_code == 200
    assert patched.json()["events"] == ["person.created"]
    assert patched.json()["enabled"] is False
    assert patched.json()["secret"] == "•••" + SECRET[-4:]

    # An empty string clears the secret.
    cleared = admin_client.patch(f"/api/v1/webhooks/{webhook_id}", json={"secret": ""})
    assert cleared.status_code == 200
    assert cleared.json()["secret"] is None

    assert admin_client.delete(f"/api/v1/webhooks/{webhook_id}").status_code == 204
    assert admin_client.get(f"/api/v1/webhooks/{webhook_id}").status_code == 404


def test_duplicate_name_conflicts(admin_client):
    payload = {"name": "n8n", "url": "https://n8n.example.com/hook", "events": []}
    assert admin_client.post("/api/v1/webhooks", json=payload).status_code == 201
    assert admin_client.post("/api/v1/webhooks", json=payload).status_code == 409


@pytest.mark.parametrize("url", [
    "http://example.com/hook",  # public plain http
    "http://n8n.mycompany.io/hook",
    "ftp://example.com/hook",
    "https://",  # no host
    "not a url",
])
def test_invalid_urls_rejected(admin_client, url):
    response = admin_client.post("/api/v1/webhooks",
                                 json={"name": f"bad {url}", "url": url, "events": []})
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("url", [
    "https://n8n.example.com/hook",
    "http://localhost:5678/webhook/x",
    "http://127.0.0.1/hook",
    "http://10.0.0.5:5678/hook",
    "http://192.168.1.20/hook",
    "http://n8n.internal/hook",
    "http://automation.local/hook",
])
def test_private_and_https_urls_accepted(admin_client, url):
    response = admin_client.post("/api/v1/webhooks",
                                 json={"name": f"ok {url}", "url": url, "events": []})
    assert response.status_code == 201, response.text


def test_unknown_event_rejected(admin_client):
    response = admin_client.post("/api/v1/webhooks", json={
        "name": "n8n", "url": "https://n8n.example.com/hook", "events": ["asset.exploded"],
    })
    assert response.status_code == 422
    assert "asset.exploded" in response.json()["detail"]


def test_events_catalog_endpoint(admin_client):
    response = admin_client.get("/api/v1/webhooks/events")
    assert response.status_code == 200
    assert response.json() == list(webhooks_module.EVENTS)


def test_viewer_forbidden_on_mutations(admin_client, viewer_client):
    created = admin_client.post("/api/v1/webhooks", json={
        "name": "n8n", "url": "https://n8n.example.com/hook", "events": [],
    }).json()
    url = f"/api/v1/webhooks/{created['id']}"

    assert viewer_client.get("/api/v1/webhooks").status_code == 200
    assert viewer_client.get(url).status_code == 200
    assert viewer_client.get(f"{url}/deliveries").status_code == 200

    payload = {"name": "viewer hook", "url": "https://n8n.example.com/x", "events": []}
    assert viewer_client.post("/api/v1/webhooks", json=payload).status_code == 403
    assert viewer_client.patch(url, json={"enabled": False}).status_code == 403
    assert viewer_client.delete(url).status_code == 403
    assert viewer_client.post(f"{url}/test").status_code == 403


# --- emit: targeting, signing, retries, persistence ----------------------------------


def test_emit_targets_only_subscribed_enabled_webhooks(db, wh_env, recorder):
    subscribed = make_webhook(db, name="subscribed", url="https://a.example.com/hook")
    other_event = make_webhook(db, name="other-event", url="https://b.example.com/hook",
                               events=("person.created",))
    disabled = make_webhook(db, name="disabled", url="https://c.example.com/hook",
                            enabled=False)

    webhooks_module.emit("asset.created", {"id": 1}, wait=True)

    assert [call["url"] for call in recorder.calls] == ["https://a.example.com/hook"]
    assert len(deliveries_for(db, subscribed.id)) == 1
    assert deliveries_for(db, other_event.id) == []
    assert deliveries_for(db, disabled.id) == []

    refreshed = db.get(Webhook, subscribed.id)
    assert refreshed.last_delivery_status == "success"
    assert refreshed.last_delivery_at is not None


def test_emit_success_records_delivery_and_payload_envelope(db, wh_env, recorder):
    webhook = make_webhook(db)
    webhooks_module.emit("asset.created", {"id": 7, "asset_tag": "IT-0007"}, wait=True)

    call = recorder.calls[0]
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["headers"]["X-AssetManager-Event"] == "asset.created"
    assert call["timeout"] == webhooks_module.DELIVERY_TIMEOUT
    payload = json.loads(call["content"])
    assert payload["event"] == "asset.created"
    assert payload["app"] == "asset-manager"
    assert payload["version"]
    assert payload["timestamp"]
    assert payload["data"] == {"id": 7, "asset_tag": "IT-0007"}

    (delivery,) = deliveries_for(db, webhook.id)
    assert delivery.event == "asset.created"
    assert delivery.status == "success"
    assert delivery.attempts == 1
    assert delivery.response_code == 200
    assert delivery.payload["data"]["asset_tag"] == "IT-0007"


def test_hmac_signature_verifies_against_raw_body(db, wh_env, recorder):
    make_webhook(db, secret=SECRET)
    webhooks_module.emit("asset.created", {"id": 1}, wait=True)

    call = recorder.calls[0]
    signature = call["headers"]["X-AssetManager-Signature"]
    assert signature.startswith("sha256=")
    expected = hmac.new(SECRET.encode(), call["content"], hashlib.sha256).hexdigest()
    assert signature == f"sha256={expected}"


def test_no_signature_header_without_secret(db, wh_env, recorder):
    make_webhook(db)
    webhooks_module.emit("asset.created", {"id": 1}, wait=True)
    assert "X-AssetManager-Signature" not in recorder.calls[0]["headers"]


def test_persistent_500_retries_then_records_failure(db, wh_env, recorder):
    recorder.responder = lambda call: httpx.Response(500)
    webhook = make_webhook(db)

    webhooks_module.emit("asset.created", {"id": 1}, wait=True)  # must not raise

    assert len(recorder.calls) == 3  # 3 attempts
    (delivery,) = deliveries_for(db, webhook.id)
    assert delivery.status == "failed"
    assert delivery.attempts == 3
    assert delivery.response_code == 500
    assert db.get(Webhook, webhook.id).last_delivery_status == "failed"


def test_connection_error_retries_then_records_failure(db, wh_env, recorder):
    recorder.responder = lambda call: httpx.ConnectError("connection refused")
    webhook = make_webhook(db)

    webhooks_module.emit("asset.created", {"id": 1}, wait=True)

    assert len(recorder.calls) == 3
    (delivery,) = deliveries_for(db, webhook.id)
    assert delivery.status == "failed"
    assert delivery.attempts == 3
    assert delivery.response_code is None


def test_deliveries_pruned_to_cap(db, wh_env, recorder, monkeypatch):
    assert webhooks_module.MAX_DELIVERIES == 200  # spec default
    monkeypatch.setattr(webhooks_module, "MAX_DELIVERIES", 5)  # keep the test fast
    webhook = make_webhook(db)

    for i in range(8):
        webhooks_module.emit("asset.created", {"id": i}, wait=True)

    rows = deliveries_for(db, webhook.id)
    assert len(rows) == 5
    assert [row.payload["data"]["id"] for row in rows] == [3, 4, 5, 6, 7]  # newest kept


def test_unknown_event_is_dropped_not_raised(db, wh_env, recorder):
    make_webhook(db)
    webhooks_module.emit("asset.vaporized", {"id": 1}, wait=True)  # logs, no raise
    assert recorder.calls == []


# --- emit points in the originating services ----------------------------------------


def test_asset_created_emit_fires_on_service_create(db, wh_env, recorder):
    make_webhook(db, events=("asset.created", "asset.assigned"))
    category = db.scalar(select(Category).where(Category.name == "Laptop"))

    asset = assets_service.create_asset(
        db, AssetCreate(name="MacBook Pro 14", category_id=category.id), ACTOR
    )

    # Delivery ran through the (inline) executor, i.e. the non-blocking path.
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["headers"]["X-AssetManager-Event"] == "asset.created"
    payload = json.loads(call["content"])
    assert payload["data"]["asset_tag"] == asset.asset_tag
    assert payload["data"]["name"] == "MacBook Pro 14"


def test_assign_and_return_emit_events(db, wh_env, recorder):
    from app.models import Person

    make_webhook(db, events=("asset.assigned", "asset.returned"))
    category = db.scalar(select(Category).where(Category.name == "Laptop"))
    asset = assets_service.create_asset(
        db, AssetCreate(name="Loaner", category_id=category.id), ACTOR
    )
    person = Person(full_name="Ada Lovelace", email="ada@example.com")
    db.add(person)
    db.commit()

    assets_service.assign_asset(db, asset.id, person.id, None, ACTOR)
    assets_service.return_asset(db, asset.id, ACTOR)

    events = [call["headers"]["X-AssetManager-Event"] for call in recorder.calls]
    assert events == ["asset.assigned", "asset.returned"]
    assigned_payload = json.loads(recorder.calls[0]["content"])
    assert assigned_payload["data"]["assigned_to"] == person.id


# --- license.renewal_due scheduler check ---------------------------------------------


def test_renewal_due_fires_once_per_threshold(db, wh_env, recorder, monkeypatch):
    make_webhook(db, events=("license.renewal_due",))
    today = utcnow().date()
    license_ = License(software_name="Slack", status="active",
                       renewal_date=today + timedelta(days=25))
    expired = License(software_name="Old Tool", status="active",
                      renewal_date=today - timedelta(days=1))
    db.add_all([license_, expired])
    db.commit()

    # 25 days out -> the 60 and 30 day thresholds fire; 7 does not. Past dates never fire.
    assert webhooks_module.check_license_renewals() == 2
    thresholds = sorted(
        json.loads(call["content"])["data"]["threshold_days"] for call in recorder.calls
    )
    assert thresholds == [30, 60]
    for call in recorder.calls:
        data = json.loads(call["content"])["data"]
        assert data["license_id"] == license_.id
        assert data["software_name"] == "Slack"
        assert data["days_left"] == 25

    # Second run: both thresholds already delivered -> nothing new.
    assert webhooks_module.check_license_renewals() == 0
    assert len(recorder.calls) == 2

    # Crossing the 7-day threshold later fires exactly the missing one.
    later = utcnow() + timedelta(days=19)
    monkeypatch.setattr(webhooks_module, "utcnow", lambda: later)
    assert webhooks_module.check_license_renewals() == 1
    assert json.loads(recorder.calls[-1]["content"])["data"]["threshold_days"] == 7


@pytest.mark.parametrize("prune", [False, True])
def test_renewal_dedupe_tracks_cycle_independently_of_delivery_history(
    db, wh_env, recorder, monkeypatch, prune,
):
    webhook = make_webhook(db, events=("license.renewal_due", "asset.created"))
    license_ = License(software_name="Annual", status="active",
                       renewal_date=utcnow().date() + timedelta(days=25))
    db.add(license_)
    db.commit()
    assert webhooks_module.check_license_renewals() == 2
    if prune:
        monkeypatch.setattr(webhooks_module, "MAX_DELIVERIES", 1)
        webhooks_module.emit("asset.created", {"id": 1}, wait=True)
        assert [row.event for row in deliveries_for(db, webhook.id)] == ["asset.created"]
        assert webhooks_module.check_license_renewals() == 0
    else:
        license_.renewal_date += timedelta(days=1)
        db.commit()
        assert webhooks_module.check_license_renewals() == 2
        assert webhooks_module.check_license_renewals() == 0


# --- Send test -----------------------------------------------------------------------


def test_send_test_success_and_http_error(db, wh_env, recorder):
    webhook = make_webhook(db, secret=SECRET)

    ok, message = webhooks_module.send_test(webhook)
    assert ok is True
    assert "200" in message
    call = recorder.calls[0]
    assert call["headers"]["X-AssetManager-Event"] == "test"
    assert json.loads(call["content"])["event"] == "test"
    assert "X-AssetManager-Signature" in call["headers"]

    recorder.responder = lambda call: httpx.Response(404)
    ok, message = webhooks_module.send_test(webhook)
    assert ok is False
    assert "404" in message
    assert deliveries_for(db, webhook.id) == []  # test sends are not recorded


def test_send_test_returns_failure_on_connection_error(db, wh_env, recorder):
    recorder.responder = lambda call: httpx.ConnectError("boom")
    webhook = make_webhook(db)
    ok, message = webhooks_module.send_test(webhook)
    assert ok is False
    assert message
    assert len(recorder.calls) == 1  # single attempt, no retries


def test_send_test_api_endpoint(admin_client, recorder):
    created = admin_client.post("/api/v1/webhooks", json={
        "name": "n8n", "url": "https://n8n.example.com/hook", "events": [],
    }).json()
    response = admin_client.post(f"/api/v1/webhooks/{created['id']}/test")
    assert response.status_code == 200
    assert response.json()["ok"] is True


# --- Delivery history API -------------------------------------------------------------


def test_deliveries_endpoint_lists_history(admin_client, db, wh_env, recorder):
    webhook = make_webhook(db)
    for i in range(3):
        webhooks_module.emit("asset.created", {"id": i}, wait=True)

    response = admin_client.get(f"/api/v1/webhooks/{webhook.id}/deliveries")
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 3
    assert rows[0]["payload"]["data"]["id"] == 2  # newest first
    assert rows[0]["status"] == "success"
    assert rows[0]["event"] == "asset.created"
    assert admin_client.get("/api/v1/webhooks/9999/deliveries").status_code == 404


# --- Admin web UI ---------------------------------------------------------------------


def test_admin_webhooks_tab_renders(admin_client, db, wh_env, recorder):
    admin_client.post("/api/v1/auth/login",
                      json={"email": "admin@test.local", "password": "admin-test-password"})
    make_webhook(db, name="visible-hook", secret=SECRET)
    webhooks_module.emit("asset.created", {"id": 1}, wait=True)

    page = admin_client.get("/admin", params={"tab": "webhooks"})
    assert page.status_code == 200
    assert "visible-hook" in page.text
    assert "asset.created" in page.text
    assert SECRET not in page.text

    tab = admin_client.get("/admin/tabs/webhooks")
    assert tab.status_code == 200
    assert "Delivery history" in tab.text


def test_renewal_claim_precedes_async_delivery_and_releases_on_submit_failure(
    db, wh_env, recorder, monkeypatch,
):
    license_ = License(software_name="Annual", status="active",
                       renewal_date=utcnow().date() + timedelta(days=45))
    db.add(license_)
    db.commit()
    assert webhooks_module.check_license_renewals() == 0  # no subscribers, no claim
    make_webhook(db, events=("license.renewal_due",))

    class PendingExecutor:
        def __init__(self):
            self.jobs = []
            self.fail = True

        def submit(self, fn, *args):
            if self.fail:
                raise RuntimeError("executor unavailable")
            self.jobs.append((fn, args))

    executor = PendingExecutor()
    monkeypatch.setattr(webhooks_module, "_executor", executor)
    assert webhooks_module.check_license_renewals() == 0
    executor.fail = False
    assert webhooks_module.check_license_renewals() == 1
    assert webhooks_module.check_license_renewals() == 0
    assert len(executor.jobs) == 1
    fn, args = executor.jobs[0]
    fn(*args)
    assert len(recorder.calls) == 1
