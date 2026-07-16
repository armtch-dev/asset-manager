"""Tests for bulk multi-select asset actions: service rules, API, and web UI."""

import pytest
from sqlalchemy import select

from app.models import Asset, AuditLog, Category, Location, Person, User
from app.schemas.assets import AssetCreate
from app.services import assets as service
from app.services import sync
from app.services.assets import SYNCED_CATEGORY_HINT
from app.services.auth import Actor, hash_password
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD
from tests.helpers import create_asset, create_person

ACTOR = Actor(kind="user", id=1, label="admin", role="admin")


# --- Service-level fixtures/helpers ----------------------------------------------


def _category_id(db, name: str = "Laptop") -> int:
    return db.scalar(select(Category.id).where(Category.name == name))


def _make_asset(db, name: str = "Thing", **kwargs) -> Asset:
    payload = AssetCreate(name=name, category_id=_category_id(db), **kwargs)
    return service.create_asset(db, payload, ACTOR)


def _make_location(db, name: str = "HQ") -> Location:
    loc = Location(name=name)
    db.add(loc)
    db.commit()
    return loc


def _assign(db, asset: Asset) -> None:
    person = db.scalar(select(Person)) or Person(full_name="Ada", email="ada@x.io")
    if person.id is None:
        db.add(person)
        db.commit()
    service.assign_asset(db, asset.id, person.id, None, ACTOR)


def _audit_updates(db, asset_id: int) -> list[AuditLog]:
    return list(
        db.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "asset",
                AuditLog.entity_id == asset_id,
                AuditLog.action == "update",
            )
        )
    )


# --- Service: bulk_update --------------------------------------------------------


def test_bulk_update_status_only(db):
    a, b = _make_asset(db, "A"), _make_asset(db, "B")
    result = service.bulk_update(db, [a.id, b.id], ACTOR, status="in_repair")
    assert result == {"updated": 2, "skipped": 0}
    assert db.get(Asset, a.id).status == "in_repair"
    assert db.get(Asset, b.id).status == "in_repair"


def test_bulk_update_category_only(db):
    a = _make_asset(db, "A")
    target = _category_id(db, "Monitor")
    result = service.bulk_update(db, [a.id], ACTOR, category_id=target)
    assert result == {"updated": 1, "skipped": 0}
    assert db.get(Asset, a.id).category_id == target


def test_bulk_update_location_only(db):
    a = _make_asset(db, "A")
    loc = _make_location(db)
    result = service.bulk_update(db, [a.id], ACTOR, location_id=loc.id)
    assert result == {"updated": 1, "skipped": 0}
    assert db.get(Asset, a.id).location_id == loc.id


def test_bulk_update_combined(db):
    a = _make_asset(db, "A")
    loc = _make_location(db)
    monitor = _category_id(db, "Monitor")
    result = service.bulk_update(
        db, [a.id], ACTOR, status="in_repair", category_id=monitor, location_id=loc.id
    )
    assert result == {"updated": 1, "skipped": 0}
    fresh = db.get(Asset, a.id)
    assert (fresh.status, fresh.category_id, fresh.location_id) == ("in_repair", monitor, loc.id)


def test_bulk_update_no_field_400(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR)
    assert exc.value.status_code == 400


def test_bulk_update_missing_id_404(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id, 999999], ACTOR, status="in_repair")
    assert exc.value.status_code == 404
    assert "999999" in str(exc.value.detail)


def test_bulk_update_soft_deleted_id_404(db):
    a = _make_asset(db, "A")
    service.soft_delete_asset(db, a.id, ACTOR)
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, status="in_repair")
    assert exc.value.status_code == 404


def test_bulk_update_invalid_status_422(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, status="bogus")
    assert exc.value.status_code == 422


def test_bulk_update_bad_category_404(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, category_id=999999)
    assert exc.value.status_code == 404


def test_bulk_update_bad_location_404(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, location_id=999999)
    assert exc.value.status_code == 404


def test_bulk_update_to_assigned_409(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, status="assigned")
    assert exc.value.status_code == 409


def test_bulk_update_retire_with_open_assignment_409_lists_tags(db):
    a = _make_asset(db, "A")
    _assign(db, a)
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, status="retired")
    assert exc.value.status_code == 409
    assert a.asset_tag in str(exc.value.detail)


@pytest.mark.parametrize("status", ["in_stock", "disposed", "lost"])
def test_bulk_update_other_blocking_statuses_on_assigned_409(db, status):
    a = _make_asset(db, "A")
    _assign(db, a)
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, status=status)
    assert exc.value.status_code == 409


def test_bulk_update_in_repair_on_assigned_ok_keeps_assignment(db):
    a = _make_asset(db, "A")
    _assign(db, a)
    result = service.bulk_update(db, [a.id], ACTOR, status="in_repair")
    assert result == {"updated": 1, "skipped": 0}
    fresh = db.get(Asset, a.id)
    assert fresh.status == "in_repair"
    assert fresh.open_assignment is not None  # assignment preserved


def test_bulk_update_noop_skip_counts(db):
    a = _make_asset(db, "A", status="in_repair")
    b = _make_asset(db, "B")  # in_stock
    result = service.bulk_update(db, [a.id, b.id], ACTOR, status="in_repair")
    # a already in_repair -> skipped; b changes -> updated
    assert result == {"updated": 1, "skipped": 1}


def test_bulk_update_audit_row_per_changed_asset(db):
    a, b = _make_asset(db, "A"), _make_asset(db, "B")
    service.bulk_update(db, [a.id, b.id], ACTOR, status="in_repair")
    assert len(_audit_updates(db, a.id)) == 1
    assert len(_audit_updates(db, b.id)) == 1
    diff = _audit_updates(db, a.id)[0].diff
    assert diff["before"]["status"] == "in_stock"
    assert diff["after"]["status"] == "in_repair"


def test_bulk_update_noop_writes_no_audit(db):
    a = _make_asset(db, "A", status="in_repair")
    service.bulk_update(db, [a.id], ACTOR, status="in_repair")
    assert _audit_updates(db, a.id) == []


def test_bulk_update_dedupes_repeated_ids(db):
    a = _make_asset(db, "A")
    result = service.bulk_update(db, [a.id, a.id], ACTOR, status="in_repair")
    assert result == {"updated": 1, "skipped": 0}


# --- Service: bulk_soft_delete ---------------------------------------------------


def test_bulk_soft_delete(db):
    a, b = _make_asset(db, "A"), _make_asset(db, "B")
    result = service.bulk_soft_delete(db, [a.id, b.id], ACTOR)
    assert result == {"deleted": 2}
    assert db.get(Asset, a.id).deleted_at is not None
    assert db.get(Asset, b.id).deleted_at is not None
    audit = db.scalars(
        select(AuditLog).where(AuditLog.action == "delete", AuditLog.entity_id == a.id)
    ).all()
    assert len(audit) == 1


def test_bulk_soft_delete_missing_id_404(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_soft_delete(db, [a.id, 999999], ACTOR)
    assert exc.value.status_code == 404


def test_bulk_soft_delete_already_deleted_skipped(db):
    a = _make_asset(db, "A")
    service.soft_delete_asset(db, a.id, ACTOR)
    # Mirrors single soft_delete: re-deleting is an idempotent no-op, not an error.
    result = service.bulk_soft_delete(db, [a.id], ACTOR)
    assert result == {"deleted": 0}


def test_bulk_soft_delete_mirrors_single_allows_assigned(db):
    # Single soft_delete neither blocks nor auto-returns open assignments; bulk matches.
    a = _make_asset(db, "A")
    _assign(db, a)
    result = service.bulk_soft_delete(db, [a.id], ACTOR)
    assert result == {"deleted": 1}
    assert db.get(Asset, a.id).deleted_at is not None


# --- Service: bulk category clears sync hint & sync stops reverting ---------------


def _synced_asset(db, name: str, hint: str = "Laptop") -> Asset:
    asset = _make_asset(db, name)
    asset.source = "jumpcloud"
    asset.external_id = f"ext-{name}"
    asset.custom_fields = {SYNCED_CATEGORY_HINT: hint}
    db.commit()
    return asset


def test_sync_still_corrects_untouched_synced_asset(db):
    # Baseline: an asset the user never touched is still auto-corrected by the sync.
    asset = _synced_asset(db, "Kept", hint="Laptop")
    changed = sync._maybe_correct_category(db, asset, "Desktop", [])
    assert changed is True
    assert db.get(Category, asset.category_id).name == "Desktop"


def test_bulk_category_clears_hint_and_sync_no_longer_reverts(db):
    asset = _synced_asset(db, "Override", hint="Laptop")
    monitor = _category_id(db, "Monitor")

    service.bulk_update(db, [asset.id], ACTOR, category_id=monitor)

    fresh = db.get(Asset, asset.id)
    assert fresh.category_id == monitor
    assert SYNCED_CATEGORY_HINT not in (fresh.custom_fields or {})

    # The sync engine now sees a user override and must not revert the category.
    changed = sync._maybe_correct_category(db, fresh, "Laptop", [])
    assert changed is False
    assert db.get(Category, fresh.category_id).name == "Monitor"


# --- API -------------------------------------------------------------------------


def test_api_bulk_update_happy(admin_client):
    a = create_asset(admin_client, name="A")
    b = create_asset(admin_client, name="B")
    response = admin_client.post(
        "/api/v1/assets/bulk", json={"ids": [a["id"], b["id"]], "status": "in_repair"}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"updated": 2, "skipped": 0}
    assert admin_client.get(f"/api/v1/assets/{a['id']}").json()["status"] == "in_repair"


def test_api_bulk_delete_happy(admin_client):
    a = create_asset(admin_client, name="A")
    b = create_asset(admin_client, name="B")
    response = admin_client.post(
        "/api/v1/assets/bulk-delete", json={"ids": [a["id"], b["id"]]}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"deleted": 2}
    assert admin_client.get("/api/v1/assets").json()["total"] == 0


def test_api_bulk_to_assigned_409(admin_client):
    a = create_asset(admin_client, name="A")
    response = admin_client.post(
        "/api/v1/assets/bulk", json={"ids": [a["id"]], "status": "assigned"}
    )
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"


def test_api_bulk_retire_assigned_409_lists_tag(admin_client):
    a = create_asset(admin_client, name="A")
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{a['id']}/assign", json={"person_id": person["id"]})
    response = admin_client.post(
        "/api/v1/assets/bulk", json={"ids": [a["id"]], "status": "retired"}
    )
    assert response.status_code == 409
    assert a["asset_tag"] in response.json()["detail"]


def test_api_bulk_viewer_403(admin_client, viewer_client):
    a = create_asset(admin_client, name="A")
    assert (
        viewer_client.post(
            "/api/v1/assets/bulk", json={"ids": [a["id"]], "status": "in_repair"}
        ).status_code
        == 403
    )
    assert (
        viewer_client.post("/api/v1/assets/bulk-delete", json={"ids": [a["id"]]}).status_code
        == 403
    )


def test_api_bulk_empty_ids_422(admin_client):
    assert (
        admin_client.post(
            "/api/v1/assets/bulk", json={"ids": [], "status": "in_repair"}
        ).status_code
        == 422
    )
    assert admin_client.post("/api/v1/assets/bulk-delete", json={"ids": []}).status_code == 422


# --- Web -------------------------------------------------------------------------


def _web_login(client, email, password):
    return client.post(
        "/login", data={"email": email, "password": password}, follow_redirects=False
    )


@pytest.fixture()
def web_admin(client):
    response = _web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert response.status_code == 303, response.text
    return client


@pytest.fixture()
def web_viewer(client, db):
    db.add(
        User(
            email="viewer@test.local",
            password_hash=hash_password("viewer-pw"),
            role="viewer",
        )
    )
    db.commit()
    response = _web_login(client, "viewer@test.local", "viewer-pw")
    assert response.status_code == 303, response.text
    return client


def test_web_admin_sees_checkboxes_and_action_bar(web_admin):
    create_asset(web_admin, name="Selectable")
    response = web_admin.get("/assets")
    assert response.status_code == 200
    assert 'name="ids"' in response.text
    assert 'id="bulk-bar"' in response.text
    assert "Select all" in response.text


def test_web_viewer_has_no_checkboxes_or_bar(web_viewer):
    response = web_viewer.get("/assets")
    assert response.status_code == 200
    assert 'name="ids"' not in response.text
    assert 'id="bulk-bar"' not in response.text


def test_web_bulk_update_rerenders_rows_with_new_badge(web_admin):
    a = create_asset(web_admin, name="ToRepair")
    response = web_admin.post(
        "/assets/bulk", data={"ids": [a["id"]], "status": "in_repair"}
    )
    assert response.status_code == 200, response.text
    assert "In Repair" in response.text
    assert "ToRepair" in response.text


def test_web_bulk_delete_removes_rows(web_admin):
    a = create_asset(web_admin, name="Doomed")
    response = web_admin.post("/assets/bulk-delete", data={"ids": [a["id"]]})
    assert response.status_code == 200, response.text
    assert "Doomed" not in response.text


def test_web_bulk_409_shows_banner_with_tag(web_admin):
    a = create_asset(web_admin, name="Assigned")
    person = create_person(web_admin)
    web_admin.post(f"/api/v1/assets/{a['id']}/assign", json={"person_id": person["id"]})
    response = web_admin.post(
        "/assets/bulk", data={"ids": [a["id"]], "status": "retired"}
    )
    assert response.status_code == 409
    assert a["asset_tag"] in response.text
    assert response.headers.get("HX-Retarget") == "#bulk-banner"
