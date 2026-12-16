"""Exercise the preview through the API and web routes without a live tenant."""

import httpx
import pytest
from sqlalchemy import select

from app.integrations import CONNECTORS, encrypt_settings
from app.models import Asset, Category, Integration, SourceLink, SyncRun

ORG = "single"
ROOT = "/api/v2/assets/"


def page(*items):
    return {"totalCount": len(items), "results": list(items)}


def record(key, system=None, **values):
    row = {"id": key, "fields": {k: {"editable": False, "value": v} for k, v in values.items()}}
    if system:
        row["jcSystemId"] = system
    return row


@pytest.fixture
def preview(db, monkeypatch):
    feed = Integration(name="Register", provider="jumpcloud", enabled=False,
                       settings_encrypted=encrypt_settings({"api_key": "private",
                                                            "assets_preview": True}))
    db.add(feed)
    db.add(Asset(name="Local", asset_tag="AT-001", category_id=db.scalar(select(Category.id)),
                 serial_number="SER-1", source="jumpcloud", external_id="sys1"))
    db.commit()
    fields = ["Name", "Serial Number", "Owner", "Location", "Purchase Cost", "Parent", "City",
              "Date Deployed", "Warranty Expiry Date"]
    routes = {
        "field-configurations": page(*[
            {"id": str(i), "label": label, "scope": "Common", "default": True, "mandatory": False}
            for i, label in enumerate(fields)
        ]),
        "devices": page(record("one", "sys1", Name="Laptop"), record("two", Name="=SUM(1)")),
    }
    calls = []

    def handler(request):
        assert request.method == "GET" and "x-org-id" not in request.headers
        assert request.headers["x-api-key"] == "private"
        calls.append(request.url.path)
        payload = routes[request.url.path.removeprefix(ROOT)]
        return httpx.Response(payload) if isinstance(payload, int) else httpx.Response(200, json=payload)

    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(CONNECTORS["jumpcloud"], "client", client)
        yield f"/integrations/{feed.id}/register", routes, calls


def test_preview_html_api_export_and_repeat_do_not_change_inventory(db, preview, admin_client):
    path, _, calls = preview
    for _ in range(2):
        result = admin_client.get("/api/v1" + path)
        assert result.status_code == 200, result.text
        assert result.json()["counts"] == {"linked": 1, "register_only": 1}
        assert "private" not in result.text and result.headers["cache-control"] == "no-store"
    html = admin_client.get(path)
    assert html.status_code == 200 and "AT-001" in html.text and "Register only" in html.text
    csv = admin_client.get("/api/v1" + path + "/export.csv")
    assert "'=SUM(1)" in csv.text and "AT-001" in csv.text
    assert len(calls) == 8
    db.expire_all()
    assert db.scalars(select(Asset)).one().name == "Local"
    assert db.scalar(select(SourceLink)) is None and db.scalar(select(SyncRun)) is None


def test_legacy_register_links_survive_key_rotation_without_org_header(db, preview, admin_client):
    path, routes, calls = preview
    feed = db.scalar(select(Integration))
    legacy = "0123456789abcdef01234567"
    feed.settings_encrypted = encrypt_settings({"api_key": "old", "org_id": legacy,
                                                "assets_preview": True})
    db.add(SourceLink(integration_id=feed.id, organization_id=legacy, resource_kind="device",
                      external_id="one", asset_id=db.scalar(select(Asset.id))))
    db.commit()
    routes["devices"] = page(record("one", Name="Laptop"))
    assert admin_client.post(f"/integrations/{feed.id}/edit", data={"api_key": "private"}).is_success
    report = admin_client.get("/api/v1" + path)
    assert report.json()["rows"][0]["tag"] == "AT-001"
    assert calls == [ROOT + "field-configurations", ROOT + "devices"]


def test_disabled_and_viewer_requests_never_reach_provider(db, preview, viewer_client, admin_client):
    path, _, calls = preview
    for suffix in ("", "/systems/sys1", "/devices/one/history", "/export.csv"):
        assert viewer_client.get("/api/v1" + path + suffix).status_code == 403
    feed = db.scalar(select(Integration))
    feed.settings_encrypted = encrypt_settings({"api_key": "private"})
    db.commit()
    assert admin_client.get("/api/v1" + path).status_code == 409
    assert not calls


def test_web_opt_in_preserves_masked_key(db, preview, admin_client):
    path, _, calls = preview
    edit = path.removesuffix("register") + "edit"
    form = admin_client.get(edit)
    assert "assets_preview" in form.text and "private" not in form.text
    assert admin_client.post(edit, data={"preview_control": "1"}).status_code == 200
    assert admin_client.get("/api/v1" + path).status_code == 409
    assert admin_client.post(edit, data={"preview_control": "1", "assets_preview": "on"}).is_success
    assert admin_client.get("/api/v1" + path).status_code == 200
    assert len(calls) == 2


def test_scoped_links_exclude_foreign_legacy_ids_and_preserve_conflicts(db, preview, admin_client):
    path, routes, _ = preview
    feed_id = db.scalar(select(Integration.id))
    first = db.scalar(select(Asset))
    other = Asset(name="Other", asset_tag="B", category_id=first.category_id)
    db.add(other)
    db.flush()
    system = SourceLink(integration_id=feed_id, organization_id="f" * 24, resource_kind="system",
                        external_id="sys1", asset_id=first.id)
    db.add(system)
    db.commit()
    response = admin_client.get("/api/v1" + path)
    assert response.json()["counts"] == {"register_only": 2}
    assert "AT-001" not in response.text
    system.organization_id = ORG
    db.add(SourceLink(integration_id=feed_id, organization_id=ORG, resource_kind="device",
                      external_id="one", asset_id=other.id))
    db.commit()
    routes["locations"] = page(record("loc", Name="Office"))
    assert admin_client.get("/api/v1" + path + "?kind=locations").status_code == 200
    result = admin_client.get("/api/v1" + path).json()
    assert result["counts"] == {"review": 1, "register_only": 1, "system_only": 1}
    assert result["rows"][0]["asset_id"] is None
    assert result["rows"][-1]["tag"] == "AT-001"


def test_duplicate_labels_skip_only_ambiguous_fields(preview, admin_client):
    path, routes, _ = preview
    configs = routes["field-configurations"]
    routes["field-configurations"] = page(*configs["results"], {
        **configs["results"][0], "id": "conflict", "scope": "Device",
    })
    result = admin_client.get("/api/v1" + path)
    assert result.status_code == 200
    assert result.json()["ambiguous_fields"] == ["Name"]
    assert result.json()["rows"][0]["name"] == "one"
    assert "Serial Number" in result.json()["fields"]
    assert "Skipped ambiguous fields: Name" in admin_client.get(path).text
    routes["field-configurations"] = configs
    routes["devices"] = page()
    assert admin_client.get("/api/v1" + path).json()["counts"] == {"system_only": 1}


def test_variant_labels_use_original_projection_and_canonical_values(preview, admin_client):
    path, routes, _ = preview
    config = routes["field-configurations"]["results"][0]
    routes["field-configurations"] = page(
        {**config, "label": "device_name"},
        {**config, "id": "sn", "label": "SerialNumber"},
        {**config, "id": "price", "label": "purchase-cost"},
        {**config, "id": "other", "scope": "Location", "label": "Name"},
    )
    routes["devices"] = page(record("one", "sys1", device_name="Mac", SerialNumber="SER-1",
                                    **{"purchase-cost": {"amount": 0, "currency": "USD"}}))
    report = admin_client.get("/api/v1" + path).json()
    assert report["fields"] == ["device_name", "SerialNumber", "purchase-cost"]
    assert report["rows"][0]["name"] == "Mac" and report["rows"][0]["serial"] == "SER-1"
    assert report["rows"][0]["evidence"]["cost"] == "0"


def test_unknown_labels_allow_id_only_preview_without_leaking_values(preview, admin_client):
    path, routes, _ = preview
    config = routes["field-configurations"]["results"][0]
    routes["field-configurations"] = page({**config, "label": "Custom field"})
    routes.update(devices=page(record("one", "sys1", **{"Custom field": "secret-value"})),
                  locations=page(), accessories=page())
    result = admin_client.get("/api/v1" + path)
    assert result.status_code == 200 and result.json()["fields"] == []
    assert result.json()["rows"][0]["tag"] == "AT-001" and "secret-value" not in result.text
    assert "IDs only" in admin_client.get(path).text
    assert admin_client.get("/api/v1" + path + "/capabilities").json()["devices"] == "available"


def test_module_checks_are_independent(preview, admin_client):
    path, routes, _ = preview
    routes.update(devices=page(record("one")), accessories=403, locations=page())
    response = admin_client.get("/api/v1" + path + "/capabilities")
    assert response.json() == {"devices": "available", "accessories": "inaccessible",
                               "locations": "empty"}
    assert "Inaccessible" in admin_client.get(path + "/capabilities").text
    routes["devices"] = {"results": [], "totalCount": 50}
    routes["locations"] = 404
    result = admin_client.get("/api/v1" + path + "/capabilities").json()
    assert result["devices"] == "incomplete" and result["locations"] == "unsupported"


def test_conflicts_and_typed_values(preview, admin_client):
    path, routes, _ = preview
    routes["devices"] = page(record("one", "sys1", **{
        "Owner": {"id": "abc", "name": "Staff"}, "Serial Number": "SER-2",
        "Purchase Cost": {"amount": 0, "currency": "CAD"},
        "Date Deployed": "2026-03-02T23:00:00-05:00", "Warranty Expiry Date": "2027-02-28",
    }), record("two", **{"Serial Number": "SER-2"}))
    result = admin_client.get("/api/v1" + path).json()
    assert result["counts"] == {"review": 2}
    row = result["rows"][0]
    assert "Unresolved owner" in row["issues"] and "Duplicate serial" in row["issues"]
    assert row["evidence"]["cost"] == "0" and row["evidence"]["deployed_date"] == "2026-03-02"
    assert "purchase_date" not in row["evidence"]


def test_locations_and_accessories_are_not_systems(preview, admin_client):
    path, routes, _ = preview
    def parent(key):
        return {"id": key, "type": "location", "name": key}
    routes["locations"] = page(record("a", Parent=parent("b")), record("b", Parent=parent("a")))
    routes["accessories"] = page(record("dock", Name="Adapter"))
    locations = admin_client.get("/api/v1" + path + "?kind=locations").json()
    assert all("Location cycle" in row["issues"] for row in locations["rows"])
    accessories = admin_client.get("/api/v1" + path + "?kind=accessories").json()
    assert accessories["counts"] == {"register_only": 1}


@pytest.mark.parametrize("failure,status", [(403, 403), (404, 404), ({}, 502)])
def test_failed_register_is_not_an_empty_comparison(preview, admin_client, failure, status):
    path, routes, _ = preview
    routes["devices"] = failure
    response = admin_client.get("/api/v1" + path)
    assert response.status_code == status and "system_only" not in response.text


def test_history_and_targeted_preview_do_not_reconcile(db, preview, admin_client):
    path, routes, calls = preview
    routes["devices/one/history"] = page({
        "eventType": "ASSET_HISTORY_EVENT_TYPE_NOTE", "occurredAt": "2026-01-01T00:00:00Z",
        "actor": {"type": "ACTOR_TYPE_SYSTEM", "name": "private"}, "note": "private",
        "actionSource": "ACTION_SOURCE_SYSTEM",
    })
    routes["devices/jc-system/sys1"] = {"id": "one", "connectedAccessoryCount": 0,
                                         "warrantyExpiredDate": "2027-10-12"}
    for prefix in ["", "/api/v1"]:
        history = admin_client.get(prefix + path + "/devices/one/history")
        assert history.status_code == 200 and "private" not in history.text
        detail = admin_client.get(prefix + path + "/systems/sys1")
        assert detail.status_code == 200 and "2027-10-12" in detail.text
    assert ROOT + "devices" not in calls
    db.expire_all()
    asset = db.scalars(select(Asset)).one()
    assert not asset.custom_fields and asset.warranty_expires is None
