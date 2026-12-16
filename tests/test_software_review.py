"""JumpCloud software review is opt-in, read-only and independent of core sync."""

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app.integrations import CONNECTORS, decrypt_settings, encrypt_settings
from app.models import Asset, Attachment, Category, Integration, License, Person, SyncRun, utcnow
from tests.helpers import create_license

ORG = "a" * 24
SAAS = "/api/v2/saas-management/"
FLAGS = {"software_inventory": True, "software_titles": ["Sketch"],
         "saas_discovery": True, "saas_finance": True}


def page(*rows):
    return {"results": rows, "totalCount": len(rows)}


@pytest.fixture
def software(db, monkeypatch):
    feed = Integration(provider="jumpcloud", name="Office", enabled=False,
                       settings_encrypted=encrypt_settings({"org_id": ORG, "api_key": "test-only", **FLAGS}))
    db.add(feed)
    db.commit()
    routes = {f"/api/organizations/{ORG}": {"_id": ORG}}
    calls = []

    def respond(request):
        assert request.method == "GET" and request.headers["x-org-id"] == ORG
        assert request.headers["x-api-key"] == "test-only"
        assert "/accounts" not in request.url.path and "/usage" not in request.url.path
        calls.append(request.url.path)
        data = routes[request.url.path]
        return httpx.Response(data) if isinstance(data, int) else httpx.Response(200, json=data)

    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(CONNECTORS["jumpcloud"], "client", client)
        yield f"/integrations/{feed.id}/software", routes, calls, feed


def test_installed_only_counts_observed_assets_and_reports_partial_sources(db, admin_client, software):
    path, routes, _, _ = software
    db.add(Asset(name="Mac", category_id=db.scalar(select(Category.id)), asset_tag="LAP-01",
                 source="jumpcloud", external_id="sys"))
    db.commit()
    routes.update({
        "/api/v2/systeminsights/apps": [{"system_id": "sys", "name": "Sketch", "path": "private",
                                        "bundle_short_version": "10"},
                                       {"system_id": "sys", "name": "Unrelated"}],
        "/api/v2/systeminsights/programs": 403,
        "/api/v2/systeminsights/linux_packages": [],
        "/api/v2/softwareapps": [{"id": "app", "displayName": "Sketch"}],
        "/api/v2/softwareapps/app/statuses": [{"systemId": "sys2", "state": "failed"}],
    })
    response = admin_client.get("/api/v1" + path)
    assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
    data = response.json()
    assert data["partial"] and data["devices"] == 1
    assert data["rows"][0]["local"]["name"] == "LAP-01"
    assert data["rows"][1]["deployment"] == "failed" and not data["rows"][1]["platform"]
    html = admin_client.get(path).text
    assert "Partial inventory" in html and "Unrelated" not in html and "private" not in response.text
    assert db.scalar(select(SyncRun)) is None


def test_discovery_owner_and_permission_boundaries(db, software, admin_client, viewer_client):
    path, routes, calls, _ = software
    db.add(Person(full_name="Pat Jones", email="pat@example.org", source="jumpcloud", external_id="p"))
    db.commit()
    routes[SAAS + "applications"] = page({"id": "app", "catalog_app_id": "catalog", "owner_user_id": "p",
                                           "status": "UNAPPROVED", "discovery_source_types": ["SSO"]})
    routes[SAAS + "application-catalog"] = page({"id": "catalog", "name": "Sketch"})
    for suffix in ("?section=applications", "?section=contracts", "/applications/app"):
        assert viewer_client.get("/api/v1" + path + suffix).status_code == 403
    assert not calls
    assert "JumpCloud review" in admin_client.get("/licenses").text
    page_html = admin_client.get(path + "?section=applications").text
    assert "Pat Jones" in page_html and "Sketch" in page_html and "Review plans" in page_html
    assert db.scalar(select(License)) is None


def test_contract_forecast_separates_currencies_and_cost_types(software, admin_client):
    path, routes, calls, _ = software
    today = utcnow().date()
    routes[SAAS + "application-licenses"] = page(
        {"id": "a", "currency": "USD", "costs": {"contract_cost": 10.1, "estimated_cost": 50,
                                                   "saving_opportunity_cost": 5},
         "licenses": {"total": 10, "assigned": 9, "unassigned": 1}, "renewal_date": str(today)},
        {"id": "b", "currency": " usd ", "costs": {"contract_cost": 0.2},
         "licenses": {"total": 1, "assigned": 3}},
        {"id": "c", "currency": "CAD", "costs": {"contract_cost": 0},
         "renewal_date": str(today + timedelta(days=31))},
        {"id": "d", "costs": {"contract_cost": 500}, "licenses": {"total": 0, "assigned": 0}},
    )
    report = admin_client.get("/api/v1" + path + "?section=contracts").json()
    assert report["renewals"] == {"past": 0, "within_30": 1, "days_31_60": 1, "days_61_90": 0}
    assert report["totals"]["USD"]["contract_cost"] == "10.3"
    assert report["totals"]["USD"]["estimated_cost"] == "50"
    assert report["totals"]["CAD"]["contract_cost"] == "0"
    assert [r["id"] for r in report["rows"]] == ["a", "c", "b", "d"]
    assert report["rows"][0]["utilization"] == 90
    assert report["rows"][2]["seat_state"] == "conflict"
    assert report["rows"][3]["utilization"] is None
    html = admin_client.get(path + "?section=contracts").text
    assert "Due today" in html and "Due in 31 days" in html
    assert not any("application-licenses/" in call for call in calls)


def test_multi_plan_comparison_does_not_write_local_license(db, admin_client, software):
    path, routes, _, _ = software
    local = create_license(admin_client, software_name="Sketch", billing_cycle="monthly",
                           total_cost=12, currency="USD")
    create_license(admin_client, software_name="Sketch", billing_cycle="one_time", total_cost=50)
    create_license(admin_client, software_name="Sketch", currency="CAD", total_cost=200)
    db.add(Attachment(entity_type="license", entity_id=local["id"], filename="private.pdf",
                      stored_path="private", content_type="application/pdf", size_bytes=1,
                      sha256="a" * 64, kind="pdf", doc_type="invoice", uploaded_by="sender"))
    db.commit()
    routes[SAAS + "applications/app"] = {"id": "app", "catalog_app_id": "sketch-id"}
    routes[SAAS + "application-catalog"] = page({"id": "sketch-id", "name": "Sketch"})
    routes[SAAS + "application-licenses/app"] = {
        **page({"id": "one", "name": "Basic", "count": 10, "assigned": 6, "unassigned": 4,
                "cost_per_license": 2.5, "is_unlimited": False},
               {"id": "two", "name": "Unlimited", "is_unlimited": True, "unassigned": 5}),
        "contract": {"cost": 150, "currency": "USD", "term": "YEARLY_TERM", "notes": "private"},
    }
    url = path + "/applications/app"
    result = admin_client.get("/api/v1" + url)
    assert "private" not in result.text
    data = result.json()
    assert data["plans"][0]["annual_unused_estimate"] == "120.0"
    assert data["plans"][1]["annual_unused_estimate"] is None
    assert data["candidates"][0]["difference"] == "6.00"
    assert data["candidates"][0]["invoices"] == 1
    assert all(c["difference"] is None for c in data["candidates"][1:])
    html = admin_client.get(url).text
    assert "Annual cost: 150.00 USD" in html and "Basic" in html and "private" not in html
    assert db.get(License, local["id"]).total_cost == 12


def test_settings_and_disabled_access(software, admin_client, db):
    path, _, calls, feed = software
    edit = f"/integrations/{feed.id}/edit"
    assert "Sketch" in admin_client.get(edit).text
    assert admin_client.post(edit, data={"software_control": "1", "saas_discovery": "on"}).is_success
    db.refresh(feed)
    assert decrypt_settings(feed.settings_encrypted)["api_key"] == "test-only"
    for suffix in ("?section=contracts", "?section=installed", "/applications/app"):
        assert admin_client.get("/api/v1" + path + suffix).status_code == 409
    for data in ({"software_inventory": True}, {"saas_finance": True}, {"software_titles": "all"},
                 {"software_titles": [" "]}, {"saas_discovery": "false"}):
        assert admin_client.patch(f"/api/v1/integrations/{feed.id}", json={"settings": data}).status_code == 422
    assert not calls


def test_budget_and_organization_checks_are_fail_closed(db, admin_client, software):
    path, routes, calls, feed = software
    feed.settings_encrypted = encrypt_settings({"org_id": ORG, "api_key": "test-only", **FLAGS,
                                                "fleet_request_limit": 1})
    db.commit()
    routes[SAAS + "applications"] = page({"id": "app", "catalog_app_id": "catalog"})
    url = "/api/v1" + path + "?section=applications"
    assert admin_client.get(url).status_code == 503
    assert calls == [f"/api/organizations/{ORG}", SAAS + "applications"]
    calls.clear()
    routes[f"/api/organizations/{ORG}"] = {"_id": "b" * 24}
    assert admin_client.get(url).status_code == 409
    assert calls == [f"/api/organizations/{ORG}"]


def test_denial_and_truncated_contract_data_are_not_empty_reports(admin_client, software):
    path, routes, _, _ = software
    for reply, code in [(403, 403), ({"results": [], "totalCount": 7}, 502)]:
        routes[SAAS + "application-licenses"] = reply
        result = admin_client.get("/api/v1" + path + "?section=contracts")
        assert result.status_code == code and "totals" not in result.json()
