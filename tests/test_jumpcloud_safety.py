"""Ambiguous feeds and incomplete core pages block writes; optional failures do not."""

import httpx
import pytest
from sqlalchemy import select

from app.integrations import CONNECTORS, encrypt_settings
from app.integrations.jumpcloud import JumpCloudConnector
from app.models import Asset, Assignment, Category, Integration, Person
from app.services.sync import run_sync

SYSTEMS = "/api/systems"
USERS = "/api/systemusers"
USER = {"_id": "u1", "email": "one@example.com", "activated": True, "suspended": False}
BOUND = {"_id": "s1", "primarySystemUser": {"id": "u1"}}


def page(*rows):
    return {"results": rows, "totalCount": len(rows)}


def integration(db, name):
    feed = Integration(
        name=name, provider="jumpcloud", settings_encrypted=encrypt_settings({"api_key": name})
    )
    db.add(feed)
    db.commit()
    return feed


@pytest.fixture
def jc(db, monkeypatch):
    monkeypatch.setattr("app.services.sync.emit", lambda *args: None)
    routes = {SYSTEMS: page({"_id": "s1"}), USERS: page(USER)}
    calls = []

    def respond(request):
        if request.method != "GET":
            pytest.fail(f"Unexpected provider write: {request.method}")
        calls.append(request.url.path)
        body = routes.get(request.url.path, [])
        return httpx.Response(body) if isinstance(body, int) else httpx.Response(200, json=body)

    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(CONNECTORS[JumpCloudConnector.provider], "client", client)
        yield integration(db, "A"), routes, calls


@pytest.mark.parametrize("blocker", ["second_account", SYSTEMS, USERS])
def test_ambiguous_account_or_missing_total_blocks_inventory_writes(db, jc, blocker):
    feed, routes, _ = jc
    routes[USERS] = page()
    assert run_sync(db, feed).status == "success"
    original = db.scalars(select(Asset)).one()
    routes.update({SYSTEMS: page({"_id": "s2"}), USERS: page(USER)})
    if blocker == "second_account":
        feed = integration(db, "B")  # Existing rows bypass any create-time guard.
    else:
        del routes[blocker]["totalCount"]

    run = run_sync(db, feed)
    db.refresh(original)
    assert not original.custom_fields.get("missing_upstream"), run.log
    assert db.scalars(select(Asset.external_id)).all() == ["s1"]
    assert db.scalar(select(Person)) is None
    assert run.status == "error"


@pytest.mark.parametrize("status", ["lost", "in_repair"])
def test_primary_user_cannot_override_protected_status(db, jc, status):
    feed, routes, _ = jc
    assert run_sync(db, feed).status == "success"
    asset = db.scalars(select(Asset)).one()
    asset.status = status
    db.commit()
    routes[SYSTEMS] = page(BOUND)

    assert run_sync(db, feed).status == "success"
    db.refresh(asset)
    assert asset.status == status
    assert db.scalar(select(Assignment)) is None


def test_denied_insights_preserve_hardware_while_base_fields_refresh(db, jc):
    feed, routes, _ = jc
    mac = "02:00:00:00:00:01"
    insights = {
        "system_info": {"cpu_brand": "Test CPU", "physical_memory": 16 * 2**30},
        "disk_info": {"disk_size": 512 * 2**30},
        "interface_details": {"mac": mac},
    }
    for endpoint, row in insights.items():
        routes[f"/api/v2/systeminsights/{endpoint}"] = [{"system_id": "s1", **row}]
    assert run_sync(db, feed).status == "success"
    detail = db.scalars(select(Asset)).one().computer_detail
    expected = ("Test CPU", 16, 512, [mac])
    assert (detail.cpu, detail.memory_gb, detail.storage_gb, detail.mac_addresses) == expected

    for endpoint in insights:
        routes[f"/api/v2/systeminsights/{endpoint}"] = 403
    routes[SYSTEMS] = page({"_id": "s1", "hostname": "renamed"})
    assert run_sync(db, feed).status == "success"
    db.refresh(detail)
    assert detail.hostname == "renamed"
    assert (detail.cpu, detail.memory_gb, detail.storage_gb, detail.mac_addresses) == expected
    routes["/api/v2/systeminsights/system_info"] = [{"system_id": "s1", "cpu_brand": "Refreshed"}]
    assert run_sync(db, feed).status == "success"
    db.refresh(detail)
    assert detail.cpu == "Refreshed" and detail.storage_gb == 512


def test_primary_user_must_be_present_in_current_snapshot(db, jc):
    feed, routes, _ = jc
    assert run_sync(db, feed).status == "success"
    assert db.scalars(select(Person)).one().is_active
    routes[USERS] = page({**USER, "_id": "u2", "email": "two@example.com"})
    routes[SYSTEMS] = page(BOUND)

    assert run_sync(db, feed).status == "success"
    assert db.scalar(select(Assignment)) is None
    assert db.scalars(select(Asset.status)).one() == "in_stock"


def test_association_404_does_not_stop_next_lookup(db, jc):
    feed, routes, calls = jc
    routes[SYSTEMS] = page({"_id": "s1"}, {"_id": "s2"})
    first = "/api/v2/systems/s1/associations"
    second = "/api/v2/systems/s2/associations"
    routes[first] = 404
    routes[second] = [{"to": {"type": "user", "id": "u1"}}]

    assert run_sync(db, feed).status == "success"
    assert set(db.scalars(select(Asset.external_id))) == {"s1", "s2"}
    assert [path for path in calls if path.endswith("/associations")] == [first, second]
    assert db.scalar(select(Assignment)) is None  # access alone is not custody


def test_manual_return_stays_returned_until_reattached(db, jc, admin_client):
    feed, routes, _ = jc
    routes[SYSTEMS] = page(BOUND)
    assert run_sync(db, feed).status == "success"
    asset = db.scalars(select(Asset)).one()
    assert asset.status == "assigned"
    url = f"/api/v1/assets/{asset.id}"
    assert admin_client.post(url + "/return").status_code == 200
    db.expire_all()
    assert run_sync(db, feed).status == "success"
    db.refresh(asset)
    assert asset.status == "in_stock" and not asset.open_assignment
    assert admin_client.post(url + "/assignment-sync", json={"ignored": False}).status_code == 200
    db.expire_all()
    assert run_sync(db, feed).status == "success"
    db.refresh(asset)
    assert asset.status == "assigned"


def test_large_drop_blocks_even_valid_counts_but_small_drop_recovers(db, jc):
    feed, routes, _ = jc
    records = [{"_id": f"s{i}"} for i in range(4)]
    routes[SYSTEMS] = page(*records)
    assert run_sync(db, feed).status == "success"
    routes[SYSTEMS] = page(*records[:2])
    run = run_sync(db, feed)
    assert run.status == "error" and not run.updated_count
    assert not any(a.custom_fields.get("missing_upstream") for a in db.scalars(select(Asset)))
    routes[SYSTEMS] = page(*records[:3])
    assert run_sync(db, feed).status == "success"
    missing = db.scalar(select(Asset).where(Asset.external_id == "s3"))
    assert missing.custom_fields["missing_upstream"]
    routes[SYSTEMS] = page(*records)
    assert run_sync(db, feed).status == "success"
    db.refresh(missing)
    assert "missing_upstream" not in missing.custom_fields


def test_snapshot_refreshes_stale_return_before_merging_flags(db, jc, admin_client):
    feed, routes, _ = jc
    routes[SYSTEMS] = page(BOUND)
    assert run_sync(db, feed).status == "success"
    asset = db.scalars(select(Asset)).one()
    assert asset.status == "assigned"
    assert admin_client.post(f"/api/v1/assets/{asset.id}/return").status_code == 200
    # A separate request committed the return. The sync session still has the old flags.
    routes[SYSTEMS] = page({**BOUND, "os": "iOS"})
    assert run_sync(db, feed).status == "success"
    db.refresh(asset)
    assert asset.status == "in_stock" and asset.custom_fields["assignment_sync_ignored"]


def test_unknown_activity_does_not_assign_or_deactivate(db, jc):
    feed, routes, _ = jc
    assert run_sync(db, feed).status == "success"
    routes[SYSTEMS] = page(BOUND)
    routes[USERS] = page({**USER, "suspended": None})
    assert run_sync(db, feed).status == "success"
    assert db.scalars(select(Person)).one().is_active
    assert db.scalar(select(Assignment)) is None


def test_quality_counts_are_committed_and_raw_fields_are_minimized(db, jc, monkeypatch):
    feed, routes, _ = jc
    events = []
    monkeypatch.setattr("app.services.sync.emit", lambda event, data: events.append((event, data)))
    routes[SYSTEMS] = page({**BOUND, "sensitive": "private", "warrantyEndDate": "2029-01-01"})
    routes["/api/v2/systeminsights/system_info"] = [
        {"system_id": "s1", "uuid": "UUID-1", "hardware_serial": "HW-123", "hostname": "Lab"}
    ]
    run = run_sync(db, feed)
    assert run.summary["quality"] == "complete" and run.summary["assignments"] == 1
    asset = db.scalars(select(Asset)).one()
    assert asset.serial_number == "HW-123" and asset.computer_detail.hostname == "Lab"
    assert "private" not in str(asset.computer_detail.raw)
    routes[SYSTEMS] = page(BOUND)
    routes["/api/v2/systeminsights/system_info"] = 403
    again = run_sync(db, feed)
    assert again.summary["quality"] == "partial" and again.summary["assignments"] == 0
    assert again.summary["modules"]["insights"] == "partial"
    assert events[-1][1]["summary"] == again.summary
    assert "example.com" not in str(events)
    db.refresh(asset)
    assert asset.computer_detail.raw["warrantyEndDate"] == "2029-01-01"
    assert asset.computer_detail.raw["systemInsightsUUID"] == "UUID-1"
    routes[SYSTEMS] = {}
    failed = run_sync(db, feed)
    assert failed.summary["quality"] == "failed" and failed.summary["assignments"] == 0
    assert events[-1][0] == "sync.failed"


def test_conflicting_hardware_serial_prevents_adoption(db, jc):
    feed, routes, _ = jc
    asset = Asset(name="Owned", serial_number="SN-001", asset_tag="A-1",
                  category_id=db.scalar(select(Category.id)))
    db.add(asset)
    db.commit()
    routes[SYSTEMS] = page({**BOUND, "serialNumber": "SN-001"})
    routes["/api/v2/systeminsights/system_info"] = [
        {"system_id": "s1", "hardware_serial": "SN-999"}
    ]
    run = run_sync(db, feed)
    assert run.summary["quality"] == "partial"
    assert "system s1" in run.log and "A-1" in run.log
    assert "Systems and System Insights serials disagree" in run.log
    assert "SN-001" not in run.log and "SN-999" not in run.log
    db.refresh(asset)
    assert asset.source == "manual" and not asset.open_assignment
    assert db.scalars(select(Asset)).one() is asset


def test_invalid_disk_cannot_replace_complete_capacity(db, jc):
    feed, routes, _ = jc
    path = "/api/v2/systeminsights/disk_info"
    routes[path] = [{"system_id": "s1", "disk_size": 256 * 2**30, "id": i} for i in (1, 2)]
    assert run_sync(db, feed).summary["quality"] == "complete"
    routes[path][1]["disk_size"] = "invalid"
    run = run_sync(db, feed)
    assert run.summary["modules"]["insights"] == "partial"
    assert "disk_info" in run.log and "invalid disk capacity" in run.log
    assert "system s1" in run.log
    assert db.scalars(select(Asset)).one().computer_detail.storage_gb == 512


def test_conflict_warnings_identify_duplicates_without_raw_hardware_ids(db, jc):
    feed, routes, _ = jc
    routes[SYSTEMS] = page({"_id": "s1", "serialNumber": "PRIVATE-123"},
                           {"_id": "s2", "serialNumber": "private-123"},
                           {"_id": "s3"}, {"_id": "s4"})
    routes["/api/v2/systeminsights/system_info"] = [
        {"system_id": key, "uuid": "secret-uuid"} for key in ("s3", "s4")
    ]
    run = run_sync(db, feed)
    assert run.summary["warnings"] == 4 and run.skipped_count == 4
    assert run.log.count("duplicate serial in JumpCloud") == 2
    assert run.log.count("duplicate hardware UUID in JumpCloud") == 2
    assert all(f"system s{i}" in run.log for i in range(1, 5))
    assert "secret-uuid" not in run.log and "private-123" not in run.log.lower()
    assert db.scalar(select(Asset)) is None


def test_shared_device_suppresses_ambiguous_binding_and_auto_assignment(db, jc, admin_client, viewer_client):
    feed, routes, _ = jc
    routes["/api/v2/systems/s1/associations"] = [
        {"to": {"type": "user", "id": uid}} for uid in ("u1", "u2")
    ]
    first = run_sync(db, feed)
    asset = db.scalar(select(Asset))
    assert first.summary["warnings"] == 1 and asset.asset_tag in first.log
    html = admin_client.get(f"/integrations/runs/{first.id}/row").text
    assert f'href="/assets/{asset.id}"' in html and "Review asset" in html
    url = f"/api/v1/assets/{asset.id}/shared"
    assert viewer_client.post(url, json={"shared": True}).status_code == 403
    assert admin_client.post(url, json={"shared": True}).status_code == 200
    db.expire_all()
    assert run_sync(db, feed).summary["quality"] == "complete"
    routes[SYSTEMS] = page(BOUND)
    assert run_sync(db, feed).summary["assignments"] == 0
    assert db.scalar(select(Assignment)) is None
    assert "Shared device" in admin_client.get(f"/assets/{asset.id}").text
    assert admin_client.post(f"/assets/{asset.id}/shared", data={"shared": "false"}).is_success
    db.expire_all()
    assert run_sync(db, feed).summary["assignments"] == 1
    assert admin_client.post(url, json={"shared": True}).is_success
    db.refresh(asset)
    assert asset.status == "assigned" and asset.open_assignment is not None


def test_mdm_only_is_informational(db, jc):
    feed, routes, _ = jc
    routes[SYSTEMS] = page({"_id": "s1", "os": "macOS", "serialNumber": "ABC123"})
    run = run_sync(db, feed)
    assert run.summary["warnings"] == 0 and run.summary["quality"] == "complete"
    assert "info: 1 device" in run.log


def test_run_details_are_admin_only(db, jc, admin_client, viewer_client):
    feed, _, _ = jc
    run = run_sync(db, feed)
    run.log = "sensitive diagnostic"
    db.commit()
    path = f"/api/v1/integrations/{feed.id}/runs"
    assert admin_client.get(path).json()["items"][0]["log"] == run.log
    assert viewer_client.get(path).json()["items"][0]["log"] == ""
    assert run.log in admin_client.get(f"/integrations/runs/{run.id}/row").text
