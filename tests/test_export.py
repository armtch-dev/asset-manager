import csv
import io

from tests.helpers import create_asset, create_license, create_person


def test_assets_csv(admin_client):
    asset = create_asset(admin_client, serial_number="SN-42", brand="Apple")
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})

    response = admin_client.get("/api/v1/export/assets.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "assets.csv" in response.headers["content-disposition"]

    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0][:4] == ["asset_tag", "name", "category", "status"]
    assert len(rows) == 2
    record = dict(zip(rows[0], rows[1]))
    assert record["asset_tag"] == asset["asset_tag"]
    assert record["category"] == "Laptop"
    assert record["assignee"] == person["full_name"]
    assert record["serial_number"] == "SN-42"


def test_assets_csv_filtered_returns_only_matching_rows(admin_client):
    location_id = admin_client.post("/api/v1/locations", json={"name": "HQ"}).json()["id"]
    other_location_id = admin_client.post("/api/v1/locations", json={"name": "Remote"}).json()["id"]
    create_asset(admin_client, name="Match Me", serial_number="SN-100", location_id=location_id)
    create_asset(admin_client, name="Other Match", serial_number="SN-200", location_id=location_id)
    create_asset(admin_client, name="Wrong location", serial_number="SN-300",
                 location_id=other_location_id)

    response = admin_client.get(
        "/api/v1/export/assets.csv", params={"q": "SN-100", "location_id": location_id}
    )
    assert response.status_code == 200
    rows = list(csv.reader(io.StringIO(response.text)))
    assert len(rows) == 2
    record = dict(zip(rows[0], rows[1]))
    assert record["name"] == "Match Me"


def test_licenses_csv(admin_client):
    vendor = admin_client.post("/api/v1/vendors", json={"name": "Slack Inc"}).json()
    create_license(admin_client, provider_id=vendor["id"], total_cost=120.0)

    response = admin_client.get("/api/v1/export/licenses.csv")
    assert response.status_code == 200
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0][:3] == ["software_name", "company", "provider"]
    assert len(rows) == 2
    record = dict(zip(rows[0], rows[1]))
    assert record["software_name"] == "Slack"
    assert record["provider"] == "Slack Inc"


def test_export_requires_auth(client):
    assert client.get("/api/v1/export/assets.csv").status_code == 401
