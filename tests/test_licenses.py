import csv
from datetime import UTC, datetime, timedelta

import pytest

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


@pytest.mark.parametrize("operand", ["seat_count", "cost_per_user"])
def test_cleared_per_user_total_is_blank_on_reload_and_export(admin_client, operand):
    license = create_license(
        admin_client, license_model="per_user", billing_cycle="monthly", cost_per_user=17.2,
        seat_count=4,
    )
    url = f"/licenses/{license['id']}"
    data = {"license_model": "per_user", "cost_per_user": "17.20", "seat_count": "4"}
    data[operand] = ""
    result = admin_client.post(url + "/edit", data=data)
    assert result.status_code == 200 and "Not calculated" in result.text
    assert "68.80" not in result.text and "/ user" not in result.text
    assert admin_client.get("/api/v1" + url).json()["total_cost"] is None
    assert "68.80 USD" not in admin_client.get("/licenses").text
    exported = admin_client.get("/api/v1/export/licenses.csv")
    row = next(csv.DictReader(exported.text.splitlines()))
    assert row[operand] == row["total_cost"] == ""

    data[operand] = "0"
    result = admin_client.post(url + "/edit", data=data)
    assert "Not calculated" not in result.text and "0.00" in result.text
    assert "0.00 USD" in admin_client.get("/licenses").text
    exported = admin_client.get("/api/v1/export/licenses.csv")
    assert next(csv.DictReader(exported.text.splitlines()))["total_cost"] == "0.00"


def test_changing_models_drops_inactive_amounts(admin_client):
    data = {"license_model": "per_user", "cost_per_user": "17.20", "seat_count": "4"}
    license = create_license(admin_client, **data)
    url = f"/licenses/{license['id']}"
    result = admin_client.post(url + "/edit", data={
        **data, "license_model": "per_license", "total_cost": "60",
    })
    assert result.status_code == 200
    current = admin_client.get("/api/v1" + url).json()
    assert current["total_cost"] == 60
    assert current["cost_per_user"] is current["seat_count"] is None
    user = admin_client.patch("/api/v1" + url, json={"license_model": "per_user"}).json()
    assert user["total_cost"] is None
    user = admin_client.patch("/api/v1" + url, json=data).json()
    assert user["total_cost"] == 68.8
    flat = admin_client.patch("/api/v1" + url, json={"license_model": "per_license"}).json()
    assert flat["cost_per_user"] is flat["seat_count"] is flat["total_cost"] is None


def test_explicit_total_survives_unrelated_form_edits(admin_client):
    data = {"license_model": "per_user", "cost_per_user": "17.20", "seat_count": "4"}
    license = create_license(admin_client, **data, total_cost=55)
    url = f"/licenses/{license['id']}"
    response = admin_client.post(url + "/edit", data={**data, "notes": "Annual discount"})
    assert "Saved total" in response.text and "55.00" in response.text
    assert "/ user" not in response.text
    assert admin_client.get("/api/v1" + url).json()["total_cost"] == 55
    updated = admin_client.patch("/api/v1" + url, json={"seat_count": None, "total_cost": 0})
    assert updated.json()["total_cost"] == 0
    updated = admin_client.patch("/api/v1" + url, json={"seat_count": 3})
    assert updated.json()["total_cost"] == 51.6


def test_license_form_errors_are_linked_to_visible_fields(admin_client):
    response = admin_client.post("/licenses/new", data={
        "license_model": "per_user", "seat_count": "-1", "cost_per_user": "-1",
    })
    assert response.status_code == 422
    for field in ("software_name", "seat_count", "cost_per_user"):
        assert f'<label for="{field}"' in response.text
        assert f'aria-invalid="true" aria-describedby="{field}-error"' in response.text
        assert f'id="{field}-error"' in response.text
    assert '<label for="calculated_total"' in response.text
    assert '<output id="calculated_total" for="cost_per_user seat_count"' in response.text


def test_web_overflow_error_points_to_seats_without_changing_price(admin_client):
    license = create_license(admin_client, license_model="per_user", cost_per_user=17, seat_count=4)
    url = f"/licenses/{license['id']}"
    response = admin_client.post(url + "/edit", data={
        "license_model": "per_user", "seat_count": "1000000000", "cost_per_user": "17",
    })
    assert response.status_code == 422
    assert 'aria-describedby="seat_count-error"' in response.text
    assert admin_client.get("/api/v1" + url).json()["total_cost"] == 68


def test_invalid_billing_cycle_422(admin_client):
    response = admin_client.post(
        "/api/v1/licenses", json={"software_name": "X", "billing_cycle": "weekly"}
    )
    assert response.status_code == 422


def test_renewal_labels_distinguish_due_dates_from_inactive_records(admin_client):
    today = datetime.now(UTC).date()
    for offset, label in [(-1, "Overdue by 1 day"), (0, "Due today"), (2, "Due in 2 days")]:
        license = create_license(admin_client, renewal_date=str(today + timedelta(days=offset)))
        assert label in admin_client.get(f"/licenses/{license['id']}").text
    create_license(admin_client, renewal_date=str(today), status="cancelled")
    assert admin_client.get("/licenses").text.count("Due today") == 1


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
