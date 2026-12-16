"""Approval flows use real local writes, a GET-only JumpCloud mock and captured events."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Barrier

import pytest
from sqlalchemy import select

from app.integrations import decrypt_settings, encrypt_settings
from app.models import (
    Asset,
    Assignment,
    AuditLog,
    Integration,
    Location,
    RegisterDecision,
    SourceLink,
)
from app.services.sync import run_sync
from tests.test_register_preview import page, preview, record  # noqa: F401


@pytest.fixture
def approvals(db, preview, monkeypatch):  # noqa: F811
    path, routes, calls = preview
    feed = db.scalar(select(Integration))
    feed.settings_encrypted = encrypt_settings({**decrypt_settings(feed.settings_encrypted),
                                                "assets_approvals": True})
    db.commit()
    events = []
    monkeypatch.setattr("app.services.register_decisions.emit", lambda k, v: events.append((k, v)))
    routes["field-configurations"]["results"].append({
        "id": "pd", "scope": "Device", "label": "Purchase Date", "default": True, "mandatory": False,
    })
    routes["field-configurations"]["totalCount"] += 1
    routes["devices"] = page(record("one", "sys1", **{
        "Name": "Laptop", "Purchase Cost": {"amount": 123.45, "currency": "CAD"},
        "Date Deployed": "2026-03-01", "Purchase Date": "2026-02-01",
        "Warranty Expiry Date": "2029-03-01", "Serial Number": "SER-1",
        "Owner": {"id": "user1", "type": "user", "name": "Pat"},
        "Location": {"id": "loc1", "type": "location", "name": "Office"},
    }))
    return "/api/v1" + path, routes, calls, events


def review(client, url):
    response = client.get(url + "/review")
    assert response.status_code == 200, response.text
    return response.json()


def decide(client, url, field, action, *, token=None, status=200, **extra):
    data = {"field": field, "action": action, "reason": "Checked invoice",
            "token": token or review(client, url)["token"], **extra}
    response = client.post(url + "/decisions", json=data)
    assert response.status_code == status, response.text
    return response.json()


def test_link_approve_and_unlink_preserve_custody(db, admin_client, approvals):
    root, routes, _, events = approvals
    url = root + "/devices/one"
    asset = db.scalar(select(Asset))
    asset.status = "in_repair"
    asset.custom_fields = {"manual": True}
    db.commit()
    assert list(review(admin_client, url)["choices"]) == ["link"]
    decide(admin_client, url, "link", "link", target_id=asset.id)
    proposal = review(admin_client, url)
    assert proposal["owner_suggestion"] == "Pat"
    assert "location" not in proposal["choices"]
    assert "owner" not in proposal["choices"] and "status" not in proposal["choices"]
    for field in ("cost", "deployed_date", "purchase_date", "warranty_expires"):
        decide(admin_client, url, field, "accept")
    routes["locations"] = page(record("loc1", Name="Office"))
    location = Location(name="Local office")
    db.add(location)
    db.commit()
    decide(admin_client, root + "/locations/loc1", "link", "link", target_id=location.id)
    decide(admin_client, url, "location", "accept")
    db.refresh(asset)
    assert (asset.cost, asset.currency) == (Decimal("123.45"), "CAD")
    assert asset.custom_fields == {"manual": True, "deployed_date": "2026-03-01"}
    assert asset.purchase_date == date(2026, 2, 1) and asset.warranty_expires == date(2029, 3, 1)
    assert asset.status == "in_repair" and asset.location_id == location.id
    detail = admin_client.get(f"/assets/{asset.id}").text
    assert "2026-03-01" in detail and "Only a local handover" in detail
    assert db.scalar(select(Assignment)) is None
    routes["devices"]["results"][0]["fields"]["Date Deployed"]["value"] = "2026-04-01"
    assert "deployed_date" not in review(admin_client, url)["choices"]
    decide(admin_client, url, "link", "unlink")
    db.refresh(asset)
    assert asset.external_id == "sys1" and asset.asset_tag == "AT-001" and asset.cost
    logs = db.scalars(select(AuditLog).where(AuditLog.action == "register_decision")).all()
    assert len(events) == len(logs) == 8
    assert all(log.diff["reason"] == "Checked invoice" for log in logs)
    assert all(k == "register.decided" and "reason" not in v for k, v in events)


@pytest.mark.parametrize("action", ["ignore", "reject", "pin"])
def test_decision_lifetime_and_reset(db, admin_client, approvals, action):
    root, routes, _, _ = approvals
    url = root + "/devices/one"
    asset = db.scalar(select(Asset))
    decide(admin_client, url, "link", "link", target_id=asset.id)
    decide(admin_client, url, "cost", action)
    assert review(admin_client, url)["choices"]["cost"]["actions"] == ["reset"]
    report = admin_client.get(root).json()["rows"][0]
    assert "Purchase cost differs" not in report["issues"] and report["decisions"]["cost"]
    routes["devices"]["results"][0]["fields"]["Purchase Cost"]["value"]["amount"] = 500
    actions = review(admin_client, url)["choices"]["cost"]["actions"]
    if action == "pin":
        assert actions == ["reset"]
        decide(admin_client, url, "cost", "accept", status=409)
        decide(admin_client, url, "cost", "reset")
    else:
        assert "accept" in actions
    db.refresh(asset)
    assert asset.cost is None


def test_review_rejects_stale_local_remote_or_replayed_payload(db, admin_client, approvals):
    root, routes, _, events = approvals
    url = root + "/devices/one"
    asset = db.scalar(select(Asset))
    decide(admin_client, url, "link", "link", target_id=asset.id)
    token = review(admin_client, url)["token"]
    asset.cost = Decimal("1.00")
    db.commit()
    decide(admin_client, url, "cost", "accept", token=token, status=409)
    token = review(admin_client, url)["token"]
    routes["devices"]["results"][0]["fields"]["Purchase Cost"]["value"]["amount"] = 888
    decide(admin_client, url, "cost", "accept", token=token, status=409)
    decide(admin_client, url, "cost", "accept", token="bogus", status=409)
    decide(admin_client, url, "cost", "accept", amount=42, status=422)
    decide(admin_client, url, "cost", "accept", reason=" ", status=422)
    token = review(admin_client, url)["token"]
    decide(admin_client, url, "cost", "accept", token=token)
    decide(admin_client, url, "cost", "accept", token=token, status=409)
    assert len(events) == 2
    db.refresh(asset)
    assert asset.cost == 888


def test_import_accessory_once_and_audit(db, admin_client, approvals):
    root, routes, _, events = approvals
    routes["accessories"] = page(record("dock", Name="USB Dock"))
    url = root + "/accessories/dock"
    token = review(admin_client, url)["token"]
    action = decide(admin_client, url, "link", "import", token=token)
    decide(admin_client, url, "link", "import", token=token, status=409)
    assert db.scalars(select(Asset).where(Asset.name == "USB Dock")).one().id == action["target_id"]
    assert db.scalar(select(SourceLink)).asset_id == action["target_id"]
    assert [event for event, _ in events] == ["register.decided", "asset.created"]
    decide(admin_client, url, "link", "unlink")
    assert "import" not in review(admin_client, url)["choices"]["link"]["actions"]


def test_concurrent_accessory_import_is_atomic(db, admin_client, approvals):
    root, routes, _, events = approvals
    routes["accessories"] = page(record("dock", Name="Office Dock"))
    url = root + "/accessories/dock"
    payload = {"token": review(admin_client, url)["token"], "field": "link",
               "action": "import", "reason": "Verified the dock"}
    barrier = Barrier(2)

    def submit(_):
        barrier.wait(timeout=5)
        return admin_client.post(url + "/decisions", json=payload).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, range(2))) == [200, 409]
    assert db.scalars(select(Asset).where(Asset.name == "Office Dock")).one()
    assert len(events) == 2


def test_replacement_cannot_bypass_existing_link_or_pin(db, admin_client, approvals):
    root, routes, _, _ = approvals
    url = root + "/devices/one"
    new = root + "/devices/replacement"
    asset = db.scalar(select(Asset))
    decide(admin_client, url, "link", "link", target_id=asset.id)
    decide(admin_client, url, "cost", "pin")
    original = routes["devices"]["results"][0]
    routes["devices"] = page({**original, "id": "replacement"})
    assert not review(admin_client, new)["choices"]
    routes["devices"] = page(original)
    decide(admin_client, url, "link", "unlink")
    routes["devices"] = page({**original, "id": "replacement"})
    decide(admin_client, new, "link", "link", target_id=asset.id)
    assert review(admin_client, new)["choices"]["cost"]["state"] == "pinned"
    decide(admin_client, new, "cost", "reset")
    decide(admin_client, new, "cost", "accept")


def test_approvals_keep_primary_user_suggestion_only(db, approvals, monkeypatch):
    _, routes, _, _ = approvals
    routes["/api/systemusers"] = page({"_id": "user1", "activated": True, "suspended": False,
                                       "email": "pat@example.com"})
    routes["/api/systems"] = page({"_id": "sys1", "primarySystemUser": {"id": "user1"}})
    for path in ("systeminsights/system_info", "systeminsights/interface_details",
                 "systeminsights/disk_info", "systeminsights/mounts", "applemdms"):
        routes["/api/v2/" + path] = []
    monkeypatch.setattr("app.services.sync.emit", lambda *args: None)
    run = run_sync(db, db.scalar(select(Integration)))
    assert run.status == "success" and run.summary["assignments"] == 0
    assert db.scalar(select(Assignment)) is None
    assert db.scalar(select(Asset.status)) == "in_stock"


def test_foreign_link_stops_legacy_sync_and_review(db, admin_client, approvals, monkeypatch):
    root, _, calls, _ = approvals
    feed = db.scalar(select(Integration))
    asset = db.scalar(select(Asset))
    db.add(SourceLink(integration_id=feed.id, organization_id="f" * 24, resource_kind="system",
                      external_id="sys1", asset_id=asset.id))
    db.commit()
    monkeypatch.setattr("app.services.sync.emit", lambda *args: None)
    assert run_sync(db, feed).status == "error"
    assert not calls
    assert admin_client.get(root + "/devices/one/review").status_code == 409
    db.refresh(asset)
    assert not asset.custom_fields


def test_changed_candidate_cannot_be_linked(db, admin_client, approvals):
    root, _, _, _ = approvals
    url = root + "/devices/one"
    asset = db.scalar(select(Asset))
    asset.source = "manual"
    asset.external_id = None
    db.commit()
    token = review(admin_client, url)["token"]
    asset.serial_number = "CHANGED-1"
    db.commit()
    decide(admin_client, url, "link", "link", target_id=asset.id, token=token, status=409)
    assert not db.scalar(select(SourceLink))


def test_ambiguous_values_cannot_be_approved(db, admin_client, approvals):
    root, routes, _, _ = approvals
    url = root + "/devices/one"
    decide(admin_client, url, "link", "link", target_id=db.scalar(select(Asset.id)))
    original = routes["field-configurations"]["results"]
    extra = {**original[0], "id": "extra", "scope": "Device"}
    routes["field-configurations"] = page(*original, {**extra, "label": "purchase_cost"})
    choices = review(admin_client, url)["choices"]
    assert "cost" not in choices and "purchase_date" in choices
    decide(admin_client, url, "cost", "accept", status=409)
    routes["field-configurations"] = page(*original, {**extra, "label": "serialNumber"})
    assert admin_client.get(url + "/review").status_code == 409
    assert db.scalar(select(Asset.cost)) is None


def test_no_approvals_without_opt_in(db, preview, admin_client):  # noqa: F811
    path, _, calls = preview
    url = "/api/v1" + path + "/devices/one"
    assert admin_client.get(url + "/review").status_code == 409
    assert not calls and db.scalar(select(RegisterDecision)) is None


def test_viewer_blocked_and_web_flow(db, admin_client, viewer_client, approvals):
    root, _, calls, _ = approvals
    api = root + "/devices/one"
    assert viewer_client.get(api + "/review").status_code == 403
    assert viewer_client.post(api + "/decisions", json={}).status_code == 403
    assert not calls
    url = api.removeprefix("/api/v1")
    html = admin_client.get(url + "/review").text
    token = re.search('name="token" value="([^"]+)"', html)[1]
    payload = {"token": token, "field": "link", "action": "link", "reason": "Verified",
               "target_id": db.scalar(select(Asset.id))}
    response = admin_client.post(url + "/decisions", data=payload)
    assert response.status_code == 200 and response.headers["HX-Redirect"].endswith("?kind=devices")
    assert admin_client.post(url + "/decisions", data=payload).status_code == 409
