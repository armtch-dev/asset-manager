"""Tests for bulk multi-select asset actions: service rules, API, and web UI."""

import pytest
from sqlalchemy import select

from app.models import Asset, AuditLog, Category, Company, Location, Person, User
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


def _make_company(db, name: str = "Acme Inc") -> Company:
    company = Company(name=name)
    db.add(company)
    db.commit()
    return company


def _assign(db, asset: Asset) -> None:
    person = db.scalar(select(Person)) or Person(full_name="Ada", email="ada@x.io")
    if person.id is None:
        db.add(person)
        db.commit()
    service.assign_asset(db, asset.id, person.id, None, ACTOR)


def _audit_action(db, asset_id: int, action: str) -> list[AuditLog]:
    return list(
        db.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "asset",
                AuditLog.entity_id == asset_id,
                AuditLog.action == action,
            )
        )
    )


def _audit_updates(db, asset_id: int) -> list[AuditLog]:
    return _audit_action(db, asset_id, "update")


def _make_person(db, name: str = "Grace Hopper", email: str = "grace@x.io",
                 is_active: bool = True) -> Person:
    person = Person(full_name=name, email=email, is_active=is_active)
    db.add(person)
    db.commit()
    return person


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


def test_bulk_update_company_only(db):
    a = _make_asset(db, "A")
    company = _make_company(db)
    result = service.bulk_update(db, [a.id], ACTOR, company_id=company.id)
    assert result == {"updated": 1, "skipped": 0}
    assert db.get(Asset, a.id).company_id == company.id


def test_bulk_update_company_is_audited(db):
    a = _make_asset(db, "A")
    company = _make_company(db)
    service.bulk_update(db, [a.id], ACTOR, company_id=company.id)
    updates = _audit_updates(db, a.id)
    assert len(updates) == 1
    assert updates[0].diff["after"]["company_id"] == company.id


def test_bulk_update_condition_only(db):
    a = _make_asset(db, "A")
    result = service.bulk_update(db, [a.id], ACTOR, condition="good")
    assert result == {"updated": 1, "skipped": 0}
    assert db.get(Asset, a.id).condition == "good"


def test_bulk_update_bad_company_404(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, company_id=999999)
    assert exc.value.status_code == 404


def test_bulk_update_bad_condition_422(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_update(db, [a.id], ACTOR, condition="pristine")
    assert exc.value.status_code == 422


def test_bulk_update_all_five_fields(db):
    a = _make_asset(db, "A")
    loc = _make_location(db)
    company = _make_company(db)
    monitor = _category_id(db, "Monitor")
    result = service.bulk_update(
        db,
        [a.id],
        ACTOR,
        status="in_repair",
        category_id=monitor,
        location_id=loc.id,
        company_id=company.id,
        condition="fair",
    )
    assert result == {"updated": 1, "skipped": 0}
    fresh = db.get(Asset, a.id)
    assert (
        fresh.status,
        fresh.category_id,
        fresh.location_id,
        fresh.company_id,
        fresh.condition,
    ) == ("in_repair", monitor, loc.id, company.id, "fair")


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


# --- Service: bulk_assign --------------------------------------------------------


def test_bulk_assign_happy(db):
    a, b = _make_asset(db, "A"), _make_asset(db, "B")
    person = _make_person(db)
    result = service.bulk_assign(db, [a.id, b.id], person.id, ACTOR)
    assert result == {"assigned": 2}
    for asset in (a, b):
        fresh = db.get(Asset, asset.id)
        assert fresh.status == "assigned"
        assert fresh.open_assignment is not None
        assert fresh.open_assignment.person_id == person.id
    # One "assign" audit entry per asset.
    assert len(_audit_action(db, a.id, "assign")) == 1
    assert len(_audit_action(db, b.id, "assign")) == 1


def test_bulk_assign_one_already_assigned_409_lists_tag_and_nothing_assigned(db):
    a, b = _make_asset(db, "A"), _make_asset(db, "B")
    _assign(db, a)  # a already has an open assignment
    person = _make_person(db)
    with pytest.raises(Exception) as exc:
        service.bulk_assign(db, [a.id, b.id], person.id, ACTOR)
    assert exc.value.status_code == 409
    assert a.asset_tag in str(exc.value.detail)
    # Atomic: the clean target b must NOT have been assigned.
    fresh_b = db.get(Asset, b.id)
    assert fresh_b.status == "in_stock"
    assert fresh_b.open_assignment is None


def test_bulk_assign_inactive_person_409(db):
    a = _make_asset(db, "A")
    person = _make_person(db, is_active=False)
    with pytest.raises(Exception) as exc:
        service.bulk_assign(db, [a.id], person.id, ACTOR)
    assert exc.value.status_code == 409


def test_bulk_assign_missing_person_404(db):
    a = _make_asset(db, "A")
    with pytest.raises(Exception) as exc:
        service.bulk_assign(db, [a.id], 999999, ACTOR)
    assert exc.value.status_code == 404


def test_bulk_assign_retired_target_409_lists_tag(db):
    a = _make_asset(db, "A", status="retired")
    person = _make_person(db)
    with pytest.raises(Exception) as exc:
        service.bulk_assign(db, [a.id], person.id, ACTOR)
    assert exc.value.status_code == 409
    assert a.asset_tag in str(exc.value.detail)


def test_bulk_assign_missing_id_404(db):
    person = _make_person(db)
    with pytest.raises(Exception) as exc:
        service.bulk_assign(db, [999999], person.id, ACTOR)
    assert exc.value.status_code == 404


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


def test_api_bulk_update_accepts_company_and_condition(admin_client):
    a = create_asset(admin_client, name="A")
    b = create_asset(admin_client, name="B")
    company = admin_client.post("/api/v1/companies", json={"name": "Globex"}).json()
    response = admin_client.post(
        "/api/v1/assets/bulk",
        json={
            "ids": [a["id"], b["id"]],
            "company_id": company["id"],
            "condition": "good",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"updated": 2, "skipped": 0}
    detail = admin_client.get(f"/api/v1/assets/{a['id']}").json()
    assert detail["company_id"] == company["id"]
    assert detail["condition"] == "good"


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


def test_api_bulk_assign_happy(admin_client):
    a = create_asset(admin_client, name="A")
    b = create_asset(admin_client, name="B")
    person = create_person(admin_client)
    response = admin_client.post(
        "/api/v1/assets/bulk-assign",
        json={"ids": [a["id"], b["id"]], "person_id": person["id"]},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"assigned": 2}
    detail = admin_client.get(f"/api/v1/assets/{a['id']}").json()
    assert detail["status"] == "assigned"
    assert detail["assigned_to"] == person["id"]


def test_api_bulk_assign_viewer_403(admin_client, viewer_client):
    a = create_asset(admin_client, name="A")
    person = create_person(admin_client)
    assert (
        viewer_client.post(
            "/api/v1/assets/bulk-assign",
            json={"ids": [a["id"]], "person_id": person["id"]},
        ).status_code
        == 403
    )


def test_api_bulk_assign_empty_ids_422(admin_client):
    person = create_person(admin_client)
    assert (
        admin_client.post(
            "/api/v1/assets/bulk-assign", json={"ids": [], "person_id": person["id"]}
        ).status_code
        == 422
    )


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


def test_web_bulk_bar_hidden_at_zero_selected(web_admin):
    create_asset(web_admin, name="Selectable")
    response = web_admin.get("/assets")
    assert response.status_code == 200
    # The bulk bar is gated on a positive selection count, so it never renders at 0.
    assert 'x-show="selected.length > 0"' in response.text
    # Fail-closed against the htmx-settle/Alpine-init race: the bar ships hidden
    # server-side so an unbound x-show after a swap can never leave it open.
    assert 'id="bulk-bar" x-show="selected.length > 0" x-cloak style="display: none"' in (
        response.text
    )


def test_web_bulk_bar_has_assign_control(web_admin):
    create_asset(web_admin, name="Selectable")
    person = create_person(web_admin)
    response = web_admin.get("/assets")
    assert response.status_code == 200
    assert 'hx-post="/assets/bulk-assign"' in response.text
    assert 'name="person_id"' in response.text
    # Active person appears as an option in the bulk assign select.
    assert person["full_name"] in response.text


def test_web_bulk_bar_has_company_and_condition_selects(web_admin):
    create_asset(web_admin, name="Selectable")
    response = web_admin.get("/assets")
    assert response.status_code == 200
    assert 'name="company_id"' in response.text
    assert 'name="condition"' in response.text
    # Condition options are humanized from ASSET_CONDITIONS.
    assert "Good" in response.text


def test_web_bulk_update_sets_company_and_condition(web_admin, db):
    a = create_asset(web_admin, name="Edited")
    company = _make_company(db)
    response = web_admin.post(
        "/assets/bulk",
        data={"ids": [a["id"]], "company_id": company.id, "condition": "poor"},
    )
    assert response.status_code == 200, response.text
    fresh = db.get(Asset, a["id"])
    assert fresh.company_id == company.id
    assert fresh.condition == "poor"


def test_web_bulk_assign_updates_rows_to_assigned_badge(web_admin):
    a = create_asset(web_admin, name="Newbie")
    person = create_person(web_admin)
    response = web_admin.post(
        "/assets/bulk-assign", data={"ids": [a["id"]], "person_id": person["id"]}
    )
    assert response.status_code == 200, response.text
    assert "Assigned" in response.text  # status badge on the re-rendered row
    assert f"assigned to {person['full_name']}" in response.text  # success banner


def test_web_bulk_assign_409_preserves_selection(web_admin):
    a = create_asset(web_admin, name="Taken")
    person = create_person(web_admin)
    # Assign once so a second bulk-assign hits the "already assigned" 409.
    web_admin.post(f"/api/v1/assets/{a['id']}/assign", json={"person_id": person["id"]})
    other = create_person(web_admin, full_name="Grace Hopper", email="grace@example.com")
    response = web_admin.post(
        "/assets/bulk-assign", data={"ids": [a["id"]], "person_id": other["id"]}
    )
    assert response.status_code == 409
    assert a["asset_tag"] in response.text
    # Retarget to the banner (no table swap) so the client selection is preserved.
    assert response.headers.get("HX-Retarget") == "#bulk-banner"


def test_web_bulk_assign_no_person_selected_errors(web_admin):
    a = create_asset(web_admin, name="Orphan")
    response = web_admin.post("/assets/bulk-assign", data={"ids": [a["id"]]})
    assert response.status_code == 400
    assert response.headers.get("HX-Retarget") == "#bulk-banner"


def test_web_row_click_navigation_affordance_not_on_checkbox(web_admin):
    a = create_asset(web_admin, name="Clickable")
    response = web_admin.get("/assets")
    assert response.status_code == 200
    # The whole row navigates to the asset detail...
    assert f"window.location='/assets/{a['id']}'" in response.text
    # ...and the name is a real link, giving the affordance the tag alone lacked.
    assert f'href="/assets/{a["id"]}"' in response.text
    # The checkbox cell only toggles selection: it stops propagation, no navigation.
    assert 'class="td w-10" @click.stop' in response.text
