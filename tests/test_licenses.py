from datetime import UTC, datetime, timedelta

from tests.helpers import create_license


def test_license_crud(admin_client):
    license = create_license(admin_client, billing_cycle="monthly", total_cost=99.5)
    assert license["software_name"] == "Slack"
    assert license["total_cost"] == 99.5

    fetched = admin_client.get(f"/api/v1/licenses/{license['id']}").json()
    assert fetched["billing_cycle"] == "monthly"

    updated = admin_client.patch(
        f"/api/v1/licenses/{license['id']}", json={"status": "cancelled"}
    )
    assert updated.status_code == 200
    assert updated.json()["status"] == "cancelled"

    assert admin_client.delete(f"/api/v1/licenses/{license['id']}").status_code == 204
    assert admin_client.get("/api/v1/licenses").json()["total"] == 0
    deleted = admin_client.get(
        "/api/v1/licenses", params={"include_deleted": True}
    ).json()
    assert deleted["total"] == 1


def test_per_user_total_cost_computed(admin_client):
    license = create_license(
        admin_client, license_model="per_user", cost_per_user=12.5, seat_count=8
    )
    assert license["total_cost"] == 100.0


def test_explicit_total_cost_wins(admin_client):
    license = create_license(
        admin_client, license_model="per_user", cost_per_user=12.5, seat_count=8,
        total_cost=90.0,
    )
    assert license["total_cost"] == 90.0


def test_update_recomputes_per_user_total(admin_client):
    license = create_license(
        admin_client, license_model="per_user", cost_per_user=10.0, seat_count=5
    )
    assert license["total_cost"] == 50.0
    updated = admin_client.patch(
        f"/api/v1/licenses/{license['id']}", json={"seat_count": 7}
    ).json()
    assert updated["total_cost"] == 70.0


def test_invalid_billing_cycle_422(admin_client):
    response = admin_client.post(
        "/api/v1/licenses", json={"software_name": "X", "billing_cycle": "weekly"}
    )
    assert response.status_code == 422


def test_renewing_before_filter(admin_client):
    today = datetime.now(UTC).date()
    create_license(
        admin_client, software_name="Soon", renewal_date=str(today + timedelta(days=10))
    )
    create_license(
        admin_client, software_name="Later", renewal_date=str(today + timedelta(days=200))
    )
    create_license(admin_client, software_name="Never")

    cutoff = str(today + timedelta(days=30))
    listed = admin_client.get("/api/v1/licenses", params={"renewing_before": cutoff}).json()
    assert listed["total"] == 1
    assert listed["items"][0]["software_name"] == "Soon"


def test_license_search_by_provider_name(admin_client):
    vendor = admin_client.post("/api/v1/vendors", json={"name": "Atlassian"}).json()
    create_license(admin_client, software_name="Jira", provider_id=vendor["id"])
    create_license(admin_client, software_name="Slack")

    listed = admin_client.get("/api/v1/licenses", params={"q": "atlassian"}).json()
    assert listed["total"] == 1
    assert listed["items"][0]["provider_name"] == "Atlassian"


def test_viewer_cannot_mutate_licenses(admin_client, viewer_client):
    license = create_license(admin_client)
    assert viewer_client.post("/api/v1/licenses", json={"software_name": "X"}).status_code == 403
    assert viewer_client.delete(f"/api/v1/licenses/{license['id']}").status_code == 403
