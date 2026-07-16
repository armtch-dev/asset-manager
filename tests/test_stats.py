from datetime import date, timedelta

from tests.helpers import create_asset, create_license, create_person


def test_stats_shape_and_counts(admin_client):
    today = date.today()
    create_asset(admin_client, name="Stocked")
    create_asset(admin_client, name="Broken", status="in_repair")
    create_asset(admin_client, name="Aging", warranty_expires=str(today + timedelta(days=30)))
    assigned = create_asset(admin_client, name="Assigned")
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{assigned['id']}/assign", json={"person_id": person["id"]})
    create_license(admin_client, renewal_date=str(today + timedelta(days=15)))

    response = admin_client.get("/api/v1/stats")
    assert response.status_code == 200
    body = response.json()

    assert body["assets"]["total"] == 4
    assert body["assets"]["assigned"] == 1
    assert body["assets"]["in_stock"] == 2
    assert body["assets"]["in_repair"] == 1
    assert body["assets"]["expiring_within_60_days"] == 1
    assert body["license_renewals_within_60_days"] == 1
    assert body["assets_by_category"] == [{"name": "Laptop", "count": 4}]
    assert len(body["recent_activity"]) <= 15
    assert body["recent_activity"][0]["action"] in {"create", "assign"}


def test_stats_requires_auth(client):
    assert client.get("/api/v1/stats").status_code == 401
