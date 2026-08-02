import csv
import io

from tests.helpers import create_asset, create_license, create_person

#: The plain (no ?columns=) exports are a stable contract: adding a column to a
#: list table must never change what `/export/*.csv` emits, so both header rows
#: are pinned here literally.
FULL_ASSET_HEADER = [
    "asset_tag", "name", "category", "status", "condition", "brand", "model",
    "serial_number", "assignee", "company", "location", "vendor", "purchase_date",
    "cost", "currency", "warranty_expires", "end_of_life_date", "notes",
]
FULL_PERSON_HEADER = [
    "full_name", "email", "contract_type", "department", "title", "location",
    "assets_assigned", "status", "source", "notes", "created_at",
]


def rows_of(response) -> list[list[str]]:
    return list(csv.reader(io.StringIO(response.text)))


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


def test_assets_csv_without_columns_keeps_the_full_header(admin_client):
    create_asset(admin_client)
    response = admin_client.get("/api/v1/export/assets.csv")
    assert rows_of(response)[0] == FULL_ASSET_HEADER


def test_assets_csv_columns_subset_follows_catalog_order(admin_client):
    location_id = admin_client.post("/api/v1/locations", json={"name": "HQ"}).json()["id"]
    asset = create_asset(
        admin_client, serial_number="SN-7", brand="Apple", cost=1250.5, currency="EUR",
        location_id=location_id,
    )
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})

    # Requested out of catalog order and with a duplicate: the export normalises
    # to catalog order, and `cost` carries its currency along.
    response = admin_client.get(
        "/api/v1/export/assets.csv", params={"columns": "serial,cost,tag,assignee,tag"}
    )
    assert response.status_code == 200
    rows = rows_of(response)
    assert rows[0] == ["asset_tag", "assignee", "serial_number", "cost", "currency"]
    assert rows[1] == [asset["asset_tag"], person["full_name"], "SN-7", "1250.50", "EUR"]


def test_assets_csv_columns_can_pick_hidden_by_default_columns(admin_client):
    create_asset(admin_client, name="Blade", brand="Dell", source="manual")
    response = admin_client.get(
        "/api/v1/export/assets.csv", params={"columns": "name,brand,source"}
    )
    rows = rows_of(response)
    assert rows[0] == ["name", "brand", "source"]
    assert rows[1] == ["Blade", "Dell", "manual"]


def test_assets_csv_columns_compose_with_filters(admin_client):
    create_asset(admin_client, name="Match Me", serial_number="SN-100", brand="Apple")
    create_asset(admin_client, name="Skip Me", serial_number="SN-200", brand="Dell")

    response = admin_client.get(
        "/api/v1/export/assets.csv", params={"brand": "Apple", "columns": "name,brand"}
    )
    rows = rows_of(response)
    assert rows == [["name", "brand"], ["Match Me", "Apple"]]


def test_assets_csv_rejects_unknown_column(admin_client):
    response = admin_client.get("/api/v1/export/assets.csv", params={"columns": "tag,nope"})
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    assert "nope" in response.json()["detail"]


def test_assets_csv_blank_columns_falls_back_to_full_export(admin_client):
    create_asset(admin_client)
    response = admin_client.get("/api/v1/export/assets.csv", params={"columns": ""})
    assert response.status_code == 200
    assert rows_of(response)[0] == FULL_ASSET_HEADER


def test_people_csv(admin_client):
    location_id = admin_client.post("/api/v1/locations", json={"name": "HQ"}).json()["id"]
    person = create_person(
        admin_client, department="Research", title="Analyst", location_id=location_id
    )
    asset = create_asset(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})

    response = admin_client.get("/api/v1/export/people.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "people.csv" in response.headers["content-disposition"]

    rows = rows_of(response)
    assert rows[0] == FULL_PERSON_HEADER
    assert len(rows) == 2
    record = dict(zip(rows[0], rows[1]))
    assert record["full_name"] == person["full_name"]
    assert record["email"] == person["email"]
    assert record["department"] == "Research"
    assert record["title"] == "Analyst"
    assert record["location"] == "HQ"
    assert record["assets_assigned"] == "1"
    assert record["status"] == "active"


def test_people_csv_columns_subset_follows_catalog_order(admin_client):
    person = create_person(admin_client, department="Research", title="Analyst")

    response = admin_client.get(
        "/api/v1/export/people.csv", params={"columns": "title,assets,name"}
    )
    rows = rows_of(response)
    # The Name cell shows the email under the full name, so exporting it yields both.
    assert rows[0] == ["full_name", "email", "assets_assigned", "title"]
    assert rows[1] == [person["full_name"], person["email"], "0", "Analyst"]


def test_people_csv_filtered_returns_only_matching_rows(admin_client):
    create_person(admin_client, full_name="Ada Lovelace", email="ada@example.com")
    create_person(admin_client, full_name="Grace Hopper", email="grace@example.com",
                  contract_type="contractor")

    response = admin_client.get(
        "/api/v1/export/people.csv", params={"contract_type": "contractor", "columns": "name"}
    )
    rows = rows_of(response)
    assert rows == [["full_name", "email"], ["Grace Hopper", "grace@example.com"]]


def test_people_csv_rejects_unknown_column(admin_client):
    response = admin_client.get("/api/v1/export/people.csv", params={"columns": "name,salary"})
    assert response.status_code == 422
    assert "salary" in response.json()["detail"]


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
    assert client.get("/api/v1/export/people.csv").status_code == 401
