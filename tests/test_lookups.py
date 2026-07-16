import pytest

from tests.helpers import create_asset, create_license, create_person

RESOURCES = ("categories", "locations", "vendors", "companies")


@pytest.mark.parametrize("resource", RESOURCES)
def test_lookup_crud(admin_client, resource):
    created = admin_client.post(f"/api/v1/{resource}", json={"name": "Thing"})
    assert created.status_code == 201
    item = created.json()

    listed = admin_client.get(f"/api/v1/{resource}").json()
    assert any(row["id"] == item["id"] for row in listed)

    updated = admin_client.patch(f"/api/v1/{resource}/{item['id']}", json={"name": "Renamed"})
    assert updated.status_code == 200
    assert updated.json()["name"] == "Renamed"

    assert admin_client.delete(f"/api/v1/{resource}/{item['id']}").status_code == 204
    assert admin_client.get(f"/api/v1/{resource}/{item['id']}").status_code == 404


@pytest.mark.parametrize("resource", RESOURCES)
def test_duplicate_name_409(admin_client, resource):
    assert admin_client.post(f"/api/v1/{resource}", json={"name": "Dup"}).status_code == 201
    response = admin_client.post(f"/api/v1/{resource}", json={"name": "Dup"})
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"


def test_delete_referenced_category_409(admin_client):
    asset = create_asset(admin_client)
    response = admin_client.delete(f"/api/v1/categories/{asset['category_id']}")
    assert response.status_code == 409


def test_delete_referenced_location_409(admin_client):
    location = admin_client.post("/api/v1/locations", json={"name": "Office A"}).json()
    create_person(admin_client, location_id=location["id"])
    assert admin_client.delete(f"/api/v1/locations/{location['id']}").status_code == 409


def test_delete_referenced_vendor_409(admin_client):
    vendor = admin_client.post("/api/v1/vendors", json={"name": "Apple"}).json()
    create_asset(admin_client, vendor_id=vendor["id"])
    assert admin_client.delete(f"/api/v1/vendors/{vendor['id']}").status_code == 409


def test_delete_referenced_company_409(admin_client):
    company = admin_client.post("/api/v1/companies", json={"name": "Acme GmbH"}).json()
    create_license(admin_client, company_id=company["id"])
    assert admin_client.delete(f"/api/v1/companies/{company['id']}").status_code == 409


def test_viewer_cannot_mutate_lookups(viewer_client):
    assert viewer_client.post("/api/v1/locations", json={"name": "X"}).status_code == 403
