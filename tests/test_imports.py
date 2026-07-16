import csv
import io
import re

from sqlalchemy import select

from app.models import AuditLog
from tests.helpers import create_person


def _csv_bytes(header: tuple, rows: list[tuple]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode()


def _upload(client, entity: str, content: bytes):
    return client.post(
        f"/api/v1/import/{entity}",
        files={"file": ("import.csv", io.BytesIO(content), "text/csv")},
    )


def _make_lookups(admin_client) -> None:
    for path, name in (
        ("locations", "Berlin"),
        ("vendors", "Slack Inc"),
        ("companies", "Acme"),
    ):
        response = admin_client.post(f"/api/v1/{path}", json={"name": name})
        assert response.status_code == 201, response.text


# --- Templates ---------------------------------------------------------------------


def test_template_download(admin_client):
    response = admin_client.get("/api/v1/import/assets/template.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "assets_template.csv" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    assert len(rows) == 2  # header + one example row
    assert rows[0][:3] == ["asset_tag", "name", "category"]

    people = list(csv.reader(io.StringIO(
        admin_client.get("/api/v1/import/people/template.csv").text
    )))
    assert people[0][:2] == ["full_name", "email"]
    licenses = list(csv.reader(io.StringIO(
        admin_client.get("/api/v1/import/licenses/template.csv").text
    )))
    assert licenses[0][0] == "software_name"


def test_template_requires_auth(client):
    assert client.get("/api/v1/import/assets/template.csv").status_code == 401


def test_template_unknown_entity(admin_client):
    assert admin_client.get("/api/v1/import/widgets/template.csv").status_code == 404


# --- Happy paths -------------------------------------------------------------------


def test_import_assets_happy_path(admin_client, db):
    _make_lookups(admin_client)
    content = _csv_bytes(
        ("asset_tag", "name", "category", "serial_number", "vendor", "location",
         "company", "condition", "purchase_date", "cost"),
        [
            ("IT-9001", "MacBook Pro 14", "laptop", "SN-100", "Slack Inc", "berlin",
             "ACME", "good", "2026-01-15", "1999.50"),
            ("", "Dell Monitor", "Monitor", "SN-200", "", "", "", "", "", ""),
        ],
    )
    response = _upload(admin_client, "assets", content)
    assert response.status_code == 200, response.text
    assert response.json() == {"created": 2}

    listing = admin_client.get("/api/v1/assets").json()
    assert listing["total"] == 2
    by_serial = {item["serial_number"]: item for item in listing["items"]}
    first = by_serial["SN-100"]
    assert first["asset_tag"] == "IT-9001"
    assert first["category_name"] == "Laptop"  # resolved case-insensitively by name
    assert first["vendor_name"] == "Slack Inc"
    assert first["location_name"] == "Berlin"
    assert first["company_name"] == "Acme"
    assert first["purchase_date"] == "2026-01-15"
    assert first["cost"] == 1999.50
    second = by_serial["SN-200"]
    # auto-generated when the cell is empty (random hex tag, not the legacy IT-####)
    assert re.match(r"^AT-[0-9A-F]{8}$", second["asset_tag"])
    assert second["asset_tag"] != "IT-9001"

    entry = db.scalars(select(AuditLog).where(AuditLog.action == "import")).one()
    assert entry.entity_type == "asset"
    assert entry.diff == {"created": 2}


def test_import_people_happy_path(admin_client):
    _make_lookups(admin_client)
    content = _csv_bytes(
        ("full_name", "email", "contract_type", "department", "title", "location"),
        [
            ("Ada Lovelace", "ada@example.com", "Full Time", "Engineering", "Engineer", "Berlin"),
            ("Grace Hopper", "grace@example.com", "contractor", "", "", ""),
        ],
    )
    response = _upload(admin_client, "people", content)
    assert response.status_code == 200, response.text
    assert response.json() == {"created": 2}

    listing = admin_client.get("/api/v1/people").json()
    assert listing["total"] == 2
    by_email = {item["email"]: item for item in listing["items"]}
    ada = by_email["ada@example.com"]
    assert ada["contract_type"] == "full_time"  # UI label mapped to the enum value
    assert ada["location_name"] == "Berlin"
    assert by_email["grace@example.com"]["contract_type"] == "contractor"


def test_import_licenses_happy_path(admin_client):
    _make_lookups(admin_client)
    content = _csv_bytes(
        ("software_name", "company", "provider", "billing_cycle", "license_model",
         "seat_count", "cost_per_user", "renewal_date", "status"),
        [
            ("Slack", "Acme", "slack inc", "monthly", "per_user", "10", "8.00",
             "2027-01-01", "active"),
            ("Notion", "", "", "yearly", "per_license", "", "", "", ""),
        ],
    )
    response = _upload(admin_client, "licenses", content)
    assert response.status_code == 200, response.text
    assert response.json() == {"created": 2}

    listing = admin_client.get("/api/v1/licenses").json()
    assert listing["total"] == 2
    by_name = {item["software_name"]: item for item in listing["items"]}
    slack = by_name["Slack"]
    assert slack["company_name"] == "Acme"
    assert slack["provider_name"] == "Slack Inc"
    assert slack["total_cost"] == 80.0  # computed per_user total
    assert slack["renewal_date"] == "2027-01-01"
    assert by_name["Notion"]["billing_cycle"] == "yearly"


# --- Validation failures (nothing written) -----------------------------------------


def test_import_mixed_validity_writes_nothing(admin_client):
    content = _csv_bytes(
        ("asset_tag", "name", "category", "purchase_date"),
        [
            ("", "Good row", "Laptop", "2026-01-01"),
            ("", "Bad category", "Spaceship", ""),
            ("", "", "Laptop", "not-a-date"),
        ],
    )
    response = _upload(admin_client, "assets", content)
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["detail"].startswith("CSV validation failed")
    rows_with_errors = {err["row"] for err in body["errors"]}
    assert rows_with_errors == {2, 3}  # 1-based data rows; the valid row 1 is clean
    fields = {(err["row"], err["field"]) for err in body["errors"]}
    assert (2, "category") in fields
    assert (3, "name") in fields
    assert (3, "purchase_date") in fields
    assert admin_client.get("/api/v1/assets").json()["total"] == 0


def test_import_unknown_category_row_error(admin_client):
    content = _csv_bytes(("name", "category"), [("Thing", "Does Not Exist")])
    response = _upload(admin_client, "assets", content)
    assert response.status_code == 422
    errors = response.json()["errors"]
    assert errors == [
        {"row": 1, "field": "category", "message": "Unknown category 'Does Not Exist'."}
    ]


def test_import_duplicate_serial_within_file(admin_client):
    content = _csv_bytes(
        ("name", "category", "serial_number"),
        [("One", "Laptop", "SN-DUP"), ("Two", "Laptop", "SN-DUP")],
    )
    response = _upload(admin_client, "assets", content)
    assert response.status_code == 422
    errors = response.json()["errors"]
    assert len(errors) == 1
    assert errors[0]["row"] == 2
    assert errors[0]["field"] == "serial_number"
    assert "more than once" in errors[0]["message"]
    assert admin_client.get("/api/v1/assets").json()["total"] == 0


def test_import_duplicate_email_against_db(admin_client):
    create_person(admin_client, email="ada@example.com")
    content = _csv_bytes(
        ("full_name", "email"),
        [("Ada Again", "ada@example.com"), ("Grace Hopper", "grace@example.com")],
    )
    response = _upload(admin_client, "people", content)
    assert response.status_code == 422
    errors = response.json()["errors"]
    assert errors == [
        {"row": 1, "field": "email", "message": "A person with email 'ada@example.com' already exists."}
    ]
    assert admin_client.get("/api/v1/people").json()["total"] == 1  # only the pre-existing one


def test_import_row_cap(admin_client):
    rows = [(f"Person {n}", f"user{n}@example.com") for n in range(5001)]
    response = _upload(admin_client, "people", _csv_bytes(("full_name", "email"), rows))
    assert response.status_code == 422
    assert "5000" in response.json()["detail"]
    assert admin_client.get("/api/v1/people").json()["total"] == 0


# --- Authorization -----------------------------------------------------------------


def test_import_requires_admin(viewer_client):
    content = _csv_bytes(("full_name", "email"), [("Ada", "ada@example.com")])
    response = _upload(viewer_client, "people", content)
    assert response.status_code == 403


def test_import_unknown_entity(admin_client):
    response = _upload(admin_client, "widgets", _csv_bytes(("a",), [("b",)]))
    assert response.status_code == 404


# --- Web UI ------------------------------------------------------------------------


def _web_admin(client):
    from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD

    response = client.post(
        "/login", data={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return client


def test_web_import_modal_and_submit(client):
    web = _web_admin(client)
    response = web.get("/import/assets")
    assert response.status_code == 200
    assert "Import assets from CSV" in response.text
    assert "/api/v1/import/assets/template.csv" in response.text

    content = _csv_bytes(("name", "category"), [("Web asset", "Laptop")])
    response = web.post(
        "/import/assets", files={"file": ("import.csv", io.BytesIO(content), "text/csv")}
    )
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == "/assets"
    assert web.get("/api/v1/assets").json()["total"] == 1


def test_web_import_rerenders_modal_with_errors(client):
    web = _web_admin(client)
    content = _csv_bytes(("name", "category"), [("Bad", "Nope")])
    response = web.post(
        "/import/assets", files={"file": ("import.csv", io.BytesIO(content), "text/csv")}
    )
    assert response.status_code == 422
    assert "Unknown category" in response.text
    assert "nothing was imported" in response.text
