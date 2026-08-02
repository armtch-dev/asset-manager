from sqlalchemy import event, select

from app.models import Asset, AuditLog, Integration, Person, User, Webhook
from app.services.audit import entity_labels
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


# --- entity_labels (audit/activity display names) ----------------------------------


def _entry(entity_type: str, entity_id: int | None, action: str = "update") -> AuditLog:
    return AuditLog(
        actor="user:admin@test.local", action=action, entity_type=entity_type,
        entity_id=entity_id, diff={},
    )


def test_entity_labels_resolve_names_and_urls(admin_client, db):
    asset = create_asset(admin_client)
    person = create_person(admin_client)
    license = create_license(admin_client)
    integration = Integration(provider="jumpcloud", name="JumpCloud prod")
    webhook = Webhook(name="Ops hook", url="https://example.test/hook", events=[])
    db.add_all([integration, webhook])
    db.commit()
    user = db.scalars(select(User)).one()

    labels = entity_labels(db, [
        _entry("asset", asset["id"]),
        _entry("person", person["id"]),
        _entry("license", license["id"]),
        _entry("integration", integration.id, action="sync"),
        _entry("webhook", webhook.id),
        _entry("user", user.id),
    ])

    assert labels[("asset", asset["id"])] == {
        "label": f"{asset['asset_tag']} · {asset['name']}", "url": f"/assets/{asset['id']}",
    }
    assert labels[("person", person["id"])] == {
        "label": "Ada Lovelace", "url": f"/people/{person['id']}",
    }
    assert labels[("license", license["id"])] == {
        "label": "Slack", "url": f"/licenses/{license['id']}",
    }
    assert labels[("integration", integration.id)] == {
        "label": "JumpCloud prod", "url": "/integrations",
    }
    assert labels[("webhook", webhook.id)] == {
        "label": "Ops hook", "url": "/admin?tab=webhooks",
    }
    assert labels[("user", user.id)] == {
        "label": user.email, "url": "/admin?tab=users",
    }


def test_entity_labels_prefers_user_full_name(db):
    user = db.scalars(select(User)).one()
    user.full_name = "Alex Morgan"
    db.commit()
    labels = entity_labels(db, [_entry("user", user.id)])
    assert labels[("user", user.id)]["label"] == "Alex Morgan"


def test_entity_labels_resolve_soft_deleted_rows(admin_client, db):
    """A soft-deleted asset keeps its name; a hard-deleted person falls back."""
    asset = create_asset(admin_client)
    person = create_person(admin_client)
    admin_client.delete(f"/api/v1/assets/{asset['id']}")
    admin_client.delete(f"/api/v1/people/{person['id']}")
    db.expire_all()
    assert db.get(Asset, asset["id"]).deleted_at is not None  # soft delete
    assert db.get(Person, person["id"]) is None  # no assignments -> row removed

    labels = entity_labels(db, [
        _entry("asset", asset["id"], action="delete"),
        _entry("person", person["id"], action="delete"),
    ])
    assert labels[("asset", asset["id"])] == {
        "label": f"{asset['asset_tag']} · {asset['name']}", "url": f"/assets/{asset['id']}",
    }
    assert labels[("person", person["id"])] == {
        "label": f"Person #{person['id']}", "url": None,
    }


def test_entity_labels_fall_back_for_missing_and_unknown(db):
    labels = entity_labels(db, [
        _entry("asset", 4242, action="delete"),
        _entry("category", 7),
        _entry("api_token", 3, action="delete"),
    ])
    assert labels[("asset", 4242)] == {"label": "Asset #4242", "url": None}
    assert labels[("category", 7)] == {"label": "Category #7", "url": None}
    assert labels[("api_token", 3)] == {"label": "Api Token #3", "url": None}


def test_entity_labels_skip_entries_without_entity_id(db):
    assert entity_labels(db, [_entry("asset", None, action="login")]) == {}
    assert entity_labels(db, []) == {}


def test_entity_labels_batches_one_query_per_entity_type(admin_client, db):
    assets = [create_asset(admin_client, name=f"Batch {n}") for n in range(3)]
    person = create_person(admin_client)
    db.expire_all()
    entries = [_entry("asset", a["id"]) for a in assets] + [_entry("person", person["id"])]

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = db.get_bind()
    event.listen(engine, "after_cursor_execute", record)
    try:
        labels = entity_labels(db, entries)
    finally:
        event.remove(engine, "after_cursor_execute", record)

    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 2, selects  # one IN query for assets, one for people
    assert len(labels) == 4


def test_entity_labels_resolve_persisted_audit_entries(admin_client, db):
    """The real feed path: rows straight out of audit_log, mixed resolvable/not."""
    asset = create_asset(admin_client, name="Linkable")
    db.add(_entry("integration", 999, action="sync"))
    db.commit()
    labels = entity_labels(db, list(db.scalars(select(AuditLog)).all()))
    assert labels[("asset", asset["id"])]["url"] == f"/assets/{asset['id']}"
    assert labels[("integration", 999)] == {"label": "Integration #999", "url": None}
