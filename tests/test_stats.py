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
    assert body["assets"]["retired"] == 0
    assert body["assets"]["expiring_within_60_days"] == 1
    assert body["license_renewals_within_60_days"] == 1
    assert body["assets_by_category"] == [{"name": "Laptop", "count": 4}]
    assert len(body["end_of_life_by_year"]) == 5
    assert [row["year"] for row in body["end_of_life_by_year"]] == list(
        range(today.year, today.year + 5)
    )
    assert body["end_of_life_overdue"] == 0
    assert len(body["recent_activity"]) <= 15
    assert body["recent_activity"][0]["action"] in {"create", "assign"}


def test_stats_requires_auth(client):
    assert client.get("/api/v1/stats").status_code == 401


def test_retired_counted_but_not_disposed(admin_client):
    create_asset(admin_client, name="Retired1", status="retired")
    create_asset(admin_client, name="Retired2", status="retired")
    create_asset(admin_client, name="Disposed1", status="disposed")
    create_asset(admin_client, name="Stocked")

    body = admin_client.get("/api/v1/stats").json()

    assert body["assets"]["retired"] == 2
    assert body["assets"]["total"] == 4


def test_end_of_life_by_year_buckets_and_overdue(admin_client):
    this_year = date.today().year
    create_asset(admin_client, name="ThisYear", end_of_life_date=str(date(this_year, 6, 15)))
    create_asset(
        admin_client, name="PlusFour", end_of_life_date=str(date(this_year + 4, 3, 1))
    )
    create_asset(
        admin_client, name="PlusFive", end_of_life_date=str(date(this_year + 5, 1, 1))
    )
    create_asset(
        admin_client, name="Overdue", end_of_life_date=str(date(this_year - 1, 12, 31))
    )
    create_asset(admin_client, name="NoEol")

    body = admin_client.get("/api/v1/stats").json()
    by_year = {row["year"]: row["count"] for row in body["end_of_life_by_year"]}

    assert list(by_year.keys()) == list(range(this_year, this_year + 5))
    assert by_year[this_year] == 1
    assert by_year[this_year + 4] == 1
    # years within the window but with no matching assets are still present, at 0
    assert by_year[this_year + 1] == 0
    assert by_year[this_year + 2] == 0
    assert by_year[this_year + 3] == 0
    # a year beyond the 5-year forecast window is excluded entirely
    assert (this_year + 5) not in by_year
    assert body["end_of_life_overdue"] == 1
