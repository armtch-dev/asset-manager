from sqlalchemy import select

from app.models import AuditLog
from tests.helpers import create_asset, create_license, create_person


def _entries(db, entity_type: str) -> list[AuditLog]:
    db.expire_all()
    return list(
        db.scalars(
            select(AuditLog).where(AuditLog.entity_type == entity_type).order_by(AuditLog.id)
        ).all()
    )


def test_asset_mutations_write_audit(admin_client, db):
    asset = create_asset(admin_client)
    admin_client.patch(f"/api/v1/assets/{asset['id']}", json={"name": "Renamed"})
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})
    admin_client.post(f"/api/v1/assets/{asset['id']}/return")
    admin_client.delete(f"/api/v1/assets/{asset['id']}")

    entries = _entries(db, "asset")
    assert [e.action for e in entries] == ["create", "update", "assign", "return", "delete"]
    assert all(e.actor == "user:admin@test.local" for e in entries)
    assert all(e.entity_id == asset["id"] for e in entries)

    update = entries[1]
    assert update.diff["before"] == {"name": "MacBook Pro 14"}
    assert update.diff["after"] == {"name": "Renamed"}

    assign = entries[2]
    assert assign.diff["after"]["status"] == "assigned"
    assert assign.diff["after"]["assigned_to"] == person["id"]


def test_person_and_license_mutations_write_audit(admin_client, db):
    person = create_person(admin_client)
    admin_client.patch(f"/api/v1/people/{person['id']}", json={"department": "IT"})
    admin_client.delete(f"/api/v1/people/{person['id']}")

    license = create_license(admin_client)
    admin_client.delete(f"/api/v1/licenses/{license['id']}")

    assert [e.action for e in _entries(db, "person")] == ["create", "update", "delete"]
    assert [e.action for e in _entries(db, "license")] == ["create", "delete"]


def test_lookup_and_token_mutations_write_audit(admin_client, db):
    location = admin_client.post("/api/v1/locations", json={"name": "Office"}).json()
    admin_client.patch(f"/api/v1/locations/{location['id']}", json={"name": "Office B"})
    admin_client.delete(f"/api/v1/locations/{location['id']}")

    token = admin_client.post("/api/v1/tokens", json={"name": "audit-me"}).json()
    admin_client.delete(f"/api/v1/tokens/{token['id']}")

    assert [e.action for e in _entries(db, "location")] == ["create", "update", "delete"]
    token_entries = _entries(db, "api_token")
    assert [e.action for e in token_entries] == ["create", "delete"]
    assert set(token_entries[0].diff["after"]) <= {"name", "role", "expires_at"}


def test_no_audit_row_for_noop_update(admin_client, db):
    asset = create_asset(admin_client)
    admin_client.patch(f"/api/v1/assets/{asset['id']}", json={"name": asset["name"]})
    entries = _entries(db, "asset")
    assert [e.action for e in entries] == ["create"]
