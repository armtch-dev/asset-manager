"""Identity choices apply only to the exact duplicate evidence reviewed by an admin."""

import re

import pytest
from sqlalchemy import select

from app.models import Asset, Assignment, AuditLog, IdentityConflict, SourceLink
from app.services.sync import run_sync
from tests.test_jumpcloud_safety import SYSTEMS, jc, page  # noqa: F401

INFO = "/api/v2/systeminsights/system_info"
OLD = {"_id": "old", "serialNumber": "DEVICE-999", "hostname": "first", "lastContact": "2025-01-01T00:00:00Z"}
NEW = {**OLD, "_id": "new", "hostname": "current", "lastContact": "2026-01-01T00:00:00Z"}


def sync(db, feed):
    db.expire_all()
    run = run_sync(db, feed)
    assert run.status == "success", run.log
    return run


@pytest.fixture
def duplicate(db, jc):  # noqa: F811
    feed, routes, _ = jc
    routes[SYSTEMS] = page(OLD)
    sync(db, feed)
    asset = db.scalar(select(Asset))
    asset.notes = "manual note"
    asset.status = "in_repair"
    db.commit()
    routes[SYSTEMS] = page(OLD, NEW)
    assert sync(db, feed).summary["warnings"] == 2
    return feed, routes, asset, f"/api/v1/integrations/{feed.id}/conflicts"


def decision(group, action="primary", **values):
    return {"action": action, "reason": "Verified on device", "token": group["token"], **values}


def test_primary_relinks_exact_asset_and_reopens(db, admin_client, duplicate):
    feed, routes, asset, url = duplicate
    group, = admin_client.get(url).json()
    assert group["asset_id"] == asset.id and group["can_primary"] and not group["can_separate"]
    assert [c["system_id"] for c in group["candidates"] if c["recommended"]] == ["new"]
    assert "DEVICE-999" not in str(group)
    assert "JumpCloud identity conflicts" in admin_client.get("/").text
    post = f"{url}/{group['id']}"
    assert admin_client.post(post, json=decision(group, primary_id="other")).status_code == 409
    payload = decision(group, primary_id="new")
    assert admin_client.post(post, json=payload).status_code == 200
    assert admin_client.post(post, json=payload).status_code == 409
    routes[SYSTEMS] = page(NEW, OLD)
    for _ in range(2):
        run = sync(db, feed)
        assert run.summary["warnings"] == 0 and run.skipped_count >= 1
        assert db.scalars(select(Asset)).one() is asset
        assert asset.external_id == "new" and asset.computer_detail.hostname == "current"
        assert asset.status == "in_repair" and asset.notes == "manual note"
        assert not db.scalar(select(Assignment))
    resolved, = admin_client.get(url).json()
    assert resolved["state"] == "primary" and resolved["primary_id"] == "new"
    assert admin_client.post(post, json=decision(resolved, "reopen")).is_success
    assert sync(db, feed).summary["warnings"] == 2
    assert db.scalar(select(IdentityConflict)).state == "open"
    assert db.scalar(select(AuditLog).filter_by(action="identity_relink")).diff["reason"] == "Verified on device"


def test_reopen_after_relink_allows_immediate_correction(db, admin_client, duplicate):
    _, _, asset, url = duplicate
    group, = admin_client.get(url).json()
    post = f"{url}/{group['id']}"
    for action, extra in [("primary", {"primary_id": "new"}), ("reopen", {}),
                          ("primary", {"primary_id": "old"})]:
        current, = admin_client.get(url).json()
        assert admin_client.post(post, json=decision(current, action, **extra)).is_success
    db.refresh(asset)
    assert asset.external_id == "old"


def test_stale_tampered_and_viewer_requests(db, admin_client, viewer_client, duplicate):
    feed, routes, asset, url = duplicate
    group, = admin_client.get(url).json()
    post = f"{url}/{group['id']}"
    assert viewer_client.get(url).status_code == 403
    assert viewer_client.post(post, json=decision(group)).status_code == 403
    assert admin_client.post(post, json=decision(group, token="invalid")).status_code == 409
    assert admin_client.post(post, json=decision(group, reason=" ")).status_code == 422
    asset.notes = "changed"
    db.commit()
    assert admin_client.post(post, json=decision(group, primary_id="new")).status_code == 409
    routes[SYSTEMS] = page(OLD, NEW, {**NEW, "_id": "third"})
    sync(db, feed)
    assert admin_client.post(post, json=decision(group, primary_id="new")).status_code == 404
    assert asset.external_id == "old"


def test_web_decision_is_invalidated_by_changed_evidence(db, admin_client, duplicate):
    feed, routes, asset, url = duplicate
    path = url.removeprefix("/api/v1")
    html = admin_client.get(path).text
    assert "Set primary" in html and "current" in html
    token = re.search('name="token" value="([^"]+)"', html)[1]
    group = db.scalar(select(IdentityConflict))
    result = admin_client.post(f"{path}/{group.id}", data={"token": token, "action": "primary",
                               "primary_id": "old", "reason": "Physical check"}, follow_redirects=False)
    assert result.status_code == 303
    routes[INFO] = [{"system_id": "old", "uuid": "different"}]
    assert sync(db, feed).summary["warnings"] == 2
    assert group.state == "open" and not group.primary_id
    assert asset.external_id == "old"
    assert db.scalar(select(AuditLog).filter_by(action="identity_reopened"))


def test_conflicting_local_link_cannot_be_replaced(db, admin_client, duplicate):
    feed, _, asset, url = duplicate
    db.add(SourceLink(integration_id=feed.id, organization_id="single", resource_kind="system",
                      external_id="old", asset_id=asset.id))
    db.commit()
    group, = admin_client.get(url).json()
    assert admin_client.post(f"{url}/{group['id']}", json=decision(group, primary_id="new")).status_code == 409
    db.refresh(asset)
    assert asset.external_id == "old"


def test_distinct_linked_devices_can_ignore_only_the_reviewed_uuid(db, jc, admin_client):  # noqa: F811
    feed, routes, _ = jc
    distinct = {**NEW, "serialNumber": "DEVICE-123"}
    routes[SYSTEMS] = page(OLD, distinct)
    sync(db, feed)
    routes[INFO] = [{"system_id": item["_id"], "uuid": "same"} for item in (OLD, NEW)]
    assert sync(db, feed).summary["warnings"] == 2
    url = f"/api/v1/integrations/{feed.id}/conflicts"
    group, = admin_client.get(url).json()
    assert group["can_separate"] and not group["can_primary"]
    post = f"{url}/{group['id']}"
    assert admin_client.post(post, json=decision(group, primary_id="new")).status_code == 409
    assert admin_client.post(post, json=decision(group, "separate")).is_success
    routes[SYSTEMS] = page(OLD, {**distinct, "hostname": "refreshed"})
    assert not sync(db, feed).summary["warnings"]
    assert not sync(db, feed).summary["warnings"]
    assert db.scalar(select(Asset).filter_by(external_id="new")).computer_detail.hostname == "refreshed"
    routes[SYSTEMS] = page(OLD, {**distinct, "serialNumber": "CHANGED"})
    assert sync(db, feed).summary["warnings"] == 2
    assert db.scalar(select(IdentityConflict)).state == "open"


def test_disappearing_primary_does_not_promote_history(db, admin_client, duplicate):
    feed, routes, asset, url = duplicate
    routes[SYSTEMS] = page(OLD, NEW, {"_id": "other1"}, {"_id": "other2"})
    sync(db, feed)
    group, = admin_client.get(url).json()
    assert admin_client.post(f"{url}/{group['id']}", json=decision(group, primary_id="new")).is_success
    routes[SYSTEMS] = page(OLD, {"_id": "other1"}, {"_id": "other2"})
    run = sync(db, feed)
    assert "primary absent" in run.log and asset.external_id == "new"
    paused, = admin_client.get(url).json()
    assert paused["state"] == "open" and not paused["can_primary"]


def test_changed_local_serial_requires_new_sync_even_after_reloading(db, admin_client, duplicate):
    _, _, asset, url = duplicate
    asset.serial_number = "MANUAL-1"
    db.commit()
    group, = admin_client.get(url).json()
    assert not group["can_primary"]
    assert admin_client.post(f"{url}/{group['id']}", json=decision(group, primary_id="new")).status_code == 409


def test_unavailable_uuid_source_cannot_clear_collision(db, jc, admin_client):  # noqa: F811
    feed, routes, _ = jc
    routes[SYSTEMS] = page(OLD, {**NEW, "serialNumber": "OTHER-123"})
    sync(db, feed)
    routes[INFO] = [{"system_id": key, "uuid": "same"} for key in ("old", "new")]
    sync(db, feed)
    routes[INFO] = 403
    routes[SYSTEMS]["results"][1]["hostname"] = "wrong"
    run = sync(db, feed)
    assert "paused" in run.log
    group, = admin_client.get(f"/api/v1/integrations/{feed.id}/conflicts").json()
    assert not group["can_separate"]
    assert db.scalar(select(Asset).filter_by(external_id="new")).computer_detail.hostname == "current"


def test_uuid_owned_by_third_asset_blocks_exception(db, jc, admin_client):  # noqa: F811
    feed, routes, _ = jc
    routes[SYSTEMS] = page(OLD, {**NEW, "serialNumber": "OTHER-123"},
                           {"_id": "third", "serialNumber": "OTHER-456"})
    routes[INFO] = [{"system_id": "third", "uuid": "same"}]
    sync(db, feed)
    routes[INFO] = [{"system_id": key, "uuid": "same"} for key in ("old", "new")]
    sync(db, feed)
    group, = admin_client.get(f"/api/v1/integrations/{feed.id}/conflicts").json()
    assert not group["can_separate"]


def test_unlinked_or_contradictory_records_cannot_be_merged(db, jc, admin_client):  # noqa: F811
    feed, routes, _ = jc
    routes[SYSTEMS] = page(OLD, NEW)
    sync(db, feed)
    group, = admin_client.get(f"/api/v1/integrations/{feed.id}/conflicts").json()
    assert not group["can_primary"] and not group["can_separate"]
    assert not db.scalar(select(Asset))
