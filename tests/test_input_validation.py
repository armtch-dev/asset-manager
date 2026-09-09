import pytest
from pydantic import ValidationError

from app.schemas.assets import AssetCreate, AssetUpdate
from app.schemas.licenses import LicenseCreate, LicenseUpdate
from app.schemas.people import PersonCreate, PersonUpdate
from tests.helpers import create_asset, create_license, create_person


@pytest.mark.parametrize("schema,base,field,value", [
    (AssetCreate, {"name": "Laptop", "category_id": 1}, "name", "  "),
    (AssetCreate, {"name": "Laptop", "category_id": 1}, "asset_tag", "x" * 51),
    (AssetCreate, {"name": "Laptop", "category_id": 1}, "cost", -1),
    (AssetCreate, {"name": "Laptop", "category_id": 1}, "cost", float("nan")),
    (AssetCreate, {"name": "Laptop", "category_id": 1}, "cost", float("inf")),
    (AssetCreate, {"name": "Laptop", "category_id": 1}, "currency", "USDD"),
    (AssetCreate, {"name": "Laptop", "category_id": 1}, "status", "assigned"),
    (PersonCreate, {"full_name": "A", "email": "a@example.test"}, "email", "no-address"),
    (PersonCreate, {"full_name": "A", "email": "a@example.test"}, "full_name", "x" * 201),
    (LicenseCreate, {"software_name": "Tool"}, "seat_count", -1),
    (LicenseCreate, {"software_name": "Tool"}, "seat_count", 2**31),
    (LicenseCreate, {"software_name": "Tool"}, "total_cost", 10**10),
    (LicenseCreate, {"software_name": "Tool"}, "cost_per_user", -1),
])
def test_invalid_input_rejected(schema, base, field, value):
    with pytest.raises(ValidationError):
        schema(**(base | {field: value}))


@pytest.mark.parametrize("schema,fields", [
    (AssetUpdate, ("name", "asset_tag", "category_id", "status", "currency", "custom_fields")),
    (PersonUpdate, ("full_name", "email", "contract_type", "is_active")),
    (LicenseUpdate, ("software_name", "billing_cycle", "license_model", "currency", "status")),
])
def test_patch_nonnullable_fields_cannot_be_cleared(schema, fields):
    assert schema().model_dump(exclude_unset=True) == {}
    for field in fields:
        with pytest.raises(ValidationError):
            schema(**{field: None})
    assert schema(notes=None).model_dump(exclude_unset=True) == {"notes": None}


@pytest.mark.parametrize("endpoint,create,fields", [
    ("assets", create_asset, ("vendor_id", "location_id", "company_id")),
    ("people", create_person, ("location_id",)),
    ("licenses", create_license, ("provider_id", "company_id")),
])
def test_invalid_reference_returns_validation_error(admin_client, endpoint, create, fields):
    record = create(admin_client)
    for field in fields:
        response = admin_client.patch(f"/api/v1/{endpoint}/{record['id']}", json={field: 999999})
        assert response.status_code == 422, response.text
        assert field in response.json()["detail"]
    assert admin_client.get(f"/api/v1/{endpoint}/{record['id']}").status_code == 200


def test_license_computed_total_cannot_overflow_database(admin_client):
    response = admin_client.post("/api/v1/licenses", json={
        "software_name": "Tool", "license_model": "per_user",
        "cost_per_user": 9999999999, "seat_count": 2,
    })
    assert response.status_code == 422, response.text


def test_web_edit_rejects_blank_required_field(admin_client):
    person = create_person(admin_client)
    response = admin_client.post(f"/people/{person['id']}/edit", data={
        "full_name": person["full_name"], "email": "", "is_active": "on",
    })
    assert response.status_code == 422
    assert "cannot be null" in response.text


def test_nonfinite_json_cost_returns_validation_error(admin_client):
    response = admin_client.post("/api/v1/licenses", content='{"software_name":"Tool","total_cost":1e999}',
                                 headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text
    assert response.json()["errors"][0]["loc"] == ["body", "total_cost"]


def test_license_overflow_update_leaves_previous_total(admin_client):
    license = create_license(admin_client, license_model="per_user", cost_per_user=9999999999,
                             seat_count=1)
    response = admin_client.patch(f"/api/v1/licenses/{license['id']}", json={"seat_count": 2})
    assert response.status_code == 422
    current = admin_client.get(f"/api/v1/licenses/{license['id']}").json()
    assert current["seat_count"] == 1
    assert current["total_cost"] == 9999999999


def test_input_normalization_keeps_optional_clear_and_zero_valid(admin_client):
    person = create_person(admin_client, full_name="  Ada  ", email="  ADA@EXAMPLE.TEST  ")
    assert (person["full_name"], person["email"]) == ("Ada", "ada@example.test")
    software = create_license(admin_client, seat_count=0, total_cost=0)
    assert software["seat_count"] == software["total_cost"] == 0
    cleared = admin_client.patch(f"/api/v1/people/{person['id']}", json={"notes": None})
    assert cleared.status_code == 200
    assert cleared.json()["notes"] is None
