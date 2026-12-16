"""End-to-end optional device observations from mock HTTP to web/API/CSV."""

from datetime import timedelta

from sqlalchemy import select

from app.integrations import decrypt_settings, encrypt_settings
from app.models import Asset, SyncRun, utcnow
from app.services.sync import run_sync
from tests.test_jumpcloud_safety import SYSTEMS, jc, page  # noqa: F401

ROOT = "/api/v2/systeminsights/"


def configure(db, feed, **flags):
    feed.settings_encrypted = encrypt_settings({"api_key": "test", **flags})
    db.commit()


def test_fleet_is_opt_in_and_reuses_storage_pages(db, jc, admin_client):  # noqa: F811
    feed, routes, calls = jc
    routes[ROOT + "disk_info"] = [{"system_id": "s1", "id": "disk", "disk_size": 512 << 30}]
    routes[ROOT + "mounts"] = [{"system_id": "s1", "path": "/", "blocks_size": 100,
                               "blocks": 50, "blocks_available": 10}]
    routes[ROOT + "battery"] = [{"system_id": "s1", "max_capacity": 400, "designed_capacity": 500,
                                "collection_time": utcnow().isoformat(), "serial_number": "sensitive"}]
    assert run_sync(db, feed).status == "success"
    asset = db.scalar(select(Asset))
    assert ROOT + "battery" not in calls and asset.computer_detail.fleet is None
    configure(db, feed, fleet_hardware=True)
    calls.clear()
    run = run_sync(db, feed)
    assert run.status == "success", run.log
    assert run.summary["fleet"]["checked"]
    assert calls.count(ROOT + "disk_info") == calls.count(ROOT + "mounts") == 1
    assert ROOT + "disk_encryption" not in calls
    url = f"/api/v1/assets/{asset.id}/fleet"
    result = admin_client.get(url).json()
    assert result["storage"]["facts"]["physical_bytes"] == 512 << 30
    assert result["storage"]["facts"]["boot_free_bytes"] == 1000
    assert result["storage"]["facts"]["used_percent"] == 80
    assert result["battery"]["facts"]["retention_percent"] == 80
    assert "sensitive" not in str(result)
    calls.clear()
    second = run_sync(db, feed)
    assert second.status == "success" and not second.summary["fleet"]["checked"]
    assert ROOT + "battery" not in calls and second.updated_count == 0
    assert admin_client.get(url).json() == result
    run_history = admin_client.get(f"/api/v1/integrations/{feed.id}/runs").json()
    assert run_history["items"][0]["summary"]["fleet"]["checked"] is False
    assert run_history["items"][0]["summary"]["fleet"]["last_checked_at"]
    configure(db, feed)
    assert run_sync(db, feed).status == "success"
    assert admin_client.get(url).json() == {}


def test_invalid_disk_isolated_to_one_system_with_fallbacks(db, jc):  # noqa: F811
    feed, routes, _ = jc
    configure(db, feed, fleet_hardware=True)
    routes[SYSTEMS] = page({"_id": "s1", "totalStorage": 128 << 30}, {"_id": "s2"})
    path = ROOT + "disk_info"
    routes[path] = [{"system_id": key, "id": "disk0", "disk_size": 512 << 30}
                    for key in ("s1", "s2")]
    assert run_sync(db, feed).status == "success"
    previous = db.scalar(select(SyncRun))
    previous.summary = {**previous.summary, "fleet": {**previous.summary["fleet"],
                        "last_checked_at": (utcnow() - timedelta(days=2)).isoformat()}}
    db.commit()
    routes[path] = [{"system_id": "s1", "id": "disk0", "disk_size": 256 << 30},
                    {"system_id": "s1", "id": "disk1", "disk_size": None},
                    {"system_id": "s2", "id": "disk0", "disk_size": 1024 << 30}]
    routes[ROOT + "mounts"] = [{"system_id": "s1", "path": "/", "blocks_size": 1, "blocks": 32 << 30}]
    run = run_sync(db, feed)
    assert run.summary["quality"] == "partial" and run.summary["warnings"] == 1
    details = {a.external_id: a.computer_detail for a in db.scalars(select(Asset))}
    assert details["s1"].storage_gb == 512
    assert details["s1"].fleet["storage"]["state"] == "unavailable"
    assert details["s1"].fleet["storage"]["facts"]["physical_bytes"] == 512 << 30
    assert details["s2"].storage_gb == 1024
    assert details["s2"].fleet["storage"]["facts"]["physical_bytes"] == 1024 << 30


def test_denied_refresh_keeps_stale_evidence(db, jc, admin_client):  # noqa: F811
    feed, routes, _ = jc
    configure(db, feed, fleet_hardware=True)
    routes[ROOT + "battery"] = [{"system_id": "s1", "cycle_count": 123,
                                "collection_time": (utcnow() - timedelta(days=10)).isoformat()}]
    run = run_sync(db, feed)
    assert run.status == "success", run.log
    asset = db.scalar(select(Asset))
    url = f"/api/v1/assets/{asset.id}/fleet"
    assert admin_client.get(url).json()["battery"]["state"] == "stale"
    run.summary = {**run.summary, "fleet": {**run.summary["fleet"],
                   "last_checked_at": (utcnow() - timedelta(days=2)).isoformat()}}
    db.commit()
    routes[ROOT + "battery"] = 403
    second = run_sync(db, feed)
    assert second.summary["quality"] == "partial"
    battery = admin_client.get(url).json()["battery"]
    assert battery["state"] == "unavailable" and battery["facts"]["cycle_count"] == 123


def test_budget_includes_retries_and_does_not_block_core(db, jc, monkeypatch):  # noqa: F811
    feed, routes, calls = jc
    configure(db, feed, fleet_request_limit=2, fleet_hardware=True)
    monkeypatch.setattr("app.integrations.base.time.sleep", lambda _: None)
    routes[ROOT + "azure_instance_metadata"] = 503
    run = run_sync(db, feed)
    assert run.status == "success" and run.summary["quality"] == "partial"
    assert run.summary["fleet"]["requests"] == 2
    assert calls.count(ROOT + "azure_instance_metadata") == 2
    assert ROOT + "battery" not in calls and db.scalar(select(Asset))
    assert "request limit" in run.log
    calls.clear()
    second = run_sync(db, feed)
    assert second.summary["fleet"]["checked"] and ROOT + "battery" in calls
    assert ROOT + "azure_instance_metadata" not in calls


def test_mobile_details_and_security_redaction(db, jc, admin_client, viewer_client):  # noqa: F811
    feed, routes, _ = jc
    configure(db, feed, fleet_security=True, fleet_apple=True)
    routes[SYSTEMS] = page({"_id": "s1", "os": "iOS", "serialNumber": "ABC-123"})
    routes["/api/v2/applemdms"] = [{"id": "mdm", "apnsCertExpiry": "2028-01-02T00:00:00Z"}]
    routes["/api/v2/applemdms/mdm/devices"] = [{
        "serialNumber": "ABC-123", "enrolled": True,
        "securityInfo": {"passcodeCompliant": False, "filevaultEnabled": False},
        "deviceInformation": {"isSupervised": True, "imei": "sensitive"},
    }]
    routes[ROOT + "disk_encryption"] = [{"system_id": "s1", "encrypted": 1}]
    run = run_sync(db, feed)
    assert run.status == "success", run.log
    assert run.summary["fleet"]["apple_expiry"]["apns_cert_expiry"].startswith("2028-01-02")
    asset = db.scalar(select(Asset))
    assert not asset.category.is_computer
    path = f"/assets/{asset.id}"
    assert "System info" in admin_client.get(path).text
    tab = admin_client.get(path + "/tabs/system").text
    assert "Device health" in tab and "warranty-panel" not in tab
    for suffix in ("/fleet", "/fleet.csv"):
        url = "/api/v1" + path + suffix
        full = admin_client.get(url)
        assert full.status_code == 200 and "passcode_compliant" in full.text
        limited = viewer_client.get(url)
        assert limited.status_code == 200 and "supervised" in limited.text
        assert all(key not in limited.text for key in ("passcode", "encryption", "filevault", "sensitive"))
    assert "sensitive" not in str(asset.computer_detail.fleet)
    assert db.scalars(select(SyncRun)).one().summary["fleet"]["checked"]
    asset.custom_fields = {"missing_upstream": True}
    db.commit()
    resp = admin_client.patch(f"/api/v1/integrations/{feed.id}", json={
        "settings": {"api_key": "test", "fleet_apple": True},
    })
    assert resp.status_code == 200
    redacted = admin_client.get("/api/v1" + path + "/fleet").text
    assert "supervised" in redacted and "filevault" not in redacted and "encryption" not in redacted


def test_settings_roundtrip_and_bounds(db, jc, admin_client):  # noqa: F811
    feed, _, _ = jc
    edit = f"/integrations/{feed.id}/edit"
    assert "fleet_hardware" in admin_client.get(edit).text
    result = admin_client.post(edit, data={"fleet_control": "1", "fleet_hardware": "on",
                                          "fleet_interval_hours": "12", "fleet_request_limit": "20"})
    assert result.status_code == 200
    db.refresh(feed)
    assert decrypt_settings(feed.settings_encrypted)["api_key"] == "A"
    url = f"/api/v1/integrations/{feed.id}"
    settings = admin_client.get(url).json()["settings"]
    assert settings["fleet_hardware"] is True and settings["fleet_interval_hours"] == 12
    for key, value in [("fleet_hardware", "false"), ("fleet_request_limit", 0),
                       ("fleet_interval_hours", 169), ("fleet_security", 1)]:
        assert admin_client.patch(url, json={"settings": {key: value}}).status_code == 422
    assert admin_client.post(edit, data={"fleet_control": "1"}).status_code == 200
    assert not admin_client.get(url).json()["settings"]["fleet_hardware"]
