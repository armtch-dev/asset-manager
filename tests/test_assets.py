import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import Asset, AuditLog, Category, Person, User
from app.schemas.assets import AssetCreate
from app.services import assets as service
from app.services.auth import Actor, hash_password
from tests.helpers import create_asset, create_person

ACTOR = Actor(kind="user", id=1, label="admin", role="admin")

TAG_RE = re.compile(r"^AT-[0-9A-F]{8}$")


def _web_viewer_client(db) -> TestClient:
    """Session-cookie client for a viewer, for server-rendered page assertions."""
    db.add(
        User(
            email="assets-viewer@test.local",
            password_hash=hash_password("viewer-pw"),
            role="viewer",
        )
    )
    db.commit()
    viewer = TestClient(app)
    response = viewer.post(
        "/login",
        data={"email": "assets-viewer@test.local", "password": "viewer-pw"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return viewer


def _lookup_id(admin_client, prefix: str, name: str) -> int:
    response = admin_client.post(f"/api/v1/{prefix}", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_create_asset_with_auto_tag(admin_client):
    asset = create_asset(admin_client)
    assert TAG_RE.match(asset["asset_tag"])
    assert asset["status"] == "in_stock"
    assert asset["category_name"] == "Laptop"

    second = create_asset(admin_client, name="Dell XPS")
    assert TAG_RE.match(second["asset_tag"])
    assert second["asset_tag"] != asset["asset_tag"]  # unique per asset


def test_create_asset_with_explicit_tag(admin_client):
    asset = create_asset(admin_client, asset_tag="LAPTOP-9")
    assert asset["asset_tag"] == "LAPTOP-9"


def test_duplicate_tag_409(admin_client):
    first = create_asset(admin_client, asset_tag="X-1")
    response = admin_client.post(
        "/api/v1/assets",
        json={"name": "Another", "category_id": first["category_id"], "asset_tag": "X-1"},
    )
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"


def test_duplicate_serial_409(admin_client):
    first = create_asset(admin_client, serial_number="SN-123")
    response = admin_client.post(
        "/api/v1/assets",
        json={"name": "Clone", "category_id": first["category_id"], "serial_number": "SN-123"},
    )
    assert response.status_code == 409


def test_unknown_category_422(admin_client):
    response = admin_client.post("/api/v1/assets", json={"name": "X", "category_id": 9999})
    assert response.status_code == 422


def test_invalid_status_422_with_errors_list(admin_client):
    response = admin_client.post(
        "/api/v1/assets", json={"name": "X", "category_id": 1, "status": "bogus"}
    )
    assert response.status_code == 422
    body = response.json()
    assert body["type"] == "about:blank"
    assert isinstance(body["errors"], list)


def test_get_update_and_soft_delete(admin_client):
    asset = create_asset(admin_client, cost=1999.99)
    asset_id = asset["id"]

    fetched = admin_client.get(f"/api/v1/assets/{asset_id}").json()
    assert fetched["cost"] == 1999.99

    updated = admin_client.patch(
        f"/api/v1/assets/{asset_id}", json={"name": "Renamed", "condition": "good"}
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "Renamed"

    assert admin_client.delete(f"/api/v1/assets/{asset_id}").status_code == 204
    listed = admin_client.get("/api/v1/assets").json()
    assert listed["total"] == 0
    with_deleted = admin_client.get("/api/v1/assets", params={"include_deleted": True}).json()
    assert with_deleted["total"] == 1


def test_missing_asset_404(admin_client):
    assert admin_client.get("/api/v1/assets/424242").status_code == 404


def test_list_pagination_and_filters(admin_client):
    for i in range(3):
        create_asset(admin_client, name=f"Laptop {i}", serial_number=f"SER-{i}")
    create_asset(admin_client, name="Broken", status="in_repair")

    listed = admin_client.get("/api/v1/assets", params={"page": 1, "per_page": 2}).json()
    assert set(listed) == {"items", "page", "per_page", "total"}
    assert listed["total"] == 4
    assert len(listed["items"]) == 2

    repairs = admin_client.get("/api/v1/assets", params={"status": "in_repair"}).json()
    assert repairs["total"] == 1
    assert repairs["items"][0]["name"] == "Broken"

    search = admin_client.get("/api/v1/assets", params={"q": "SER-1"}).json()
    assert search["total"] == 1


def test_assign_and_return_flow(admin_client):
    asset = create_asset(admin_client)
    person = create_person(admin_client)

    assigned = admin_client.post(
        f"/api/v1/assets/{asset['id']}/assign",
        json={"person_id": person["id"], "note": "onboarding"},
    )
    assert assigned.status_code == 200
    body = assigned.json()
    assert body["status"] == "assigned"
    assert body["assigned_to"] == person["id"]
    assert body["assignee_name"] == person["full_name"]

    double = admin_client.post(
        f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]}
    )
    assert double.status_code == 409

    filtered = admin_client.get("/api/v1/assets", params={"assigned_to": person["id"]}).json()
    assert filtered["total"] == 1

    returned = admin_client.post(f"/api/v1/assets/{asset['id']}/return")
    assert returned.status_code == 200
    assert returned.json()["status"] == "in_stock"

    again = admin_client.post(f"/api/v1/assets/{asset['id']}/return")
    assert again.status_code == 409


def test_assign_retired_asset_409(admin_client):
    asset = create_asset(admin_client, status="retired")
    person = create_person(admin_client)
    response = admin_client.post(
        f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]}
    )
    assert response.status_code == 409


def test_history_contains_assignments_and_audit(admin_client):
    asset = create_asset(admin_client)
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})
    admin_client.post(f"/api/v1/assets/{asset['id']}/return")

    history = admin_client.get(f"/api/v1/assets/{asset['id']}/history").json()
    assert len(history["assignments"]) == 1
    assert history["assignments"][0]["person_name"] == person["full_name"]
    assert history["assignments"][0]["returned_at"] is not None
    actions = [entry["action"] for entry in history["audit"]]
    assert actions == ["return", "assign", "create"]


@pytest.mark.parametrize(
    "prefix, field",
    [("locations", "location_id"), ("companies", "company_id"), ("vendors", "vendor_id")],
)
def test_list_filters_by_lookup_field(admin_client, prefix, field):
    match_id = _lookup_id(admin_client, prefix, "Match")
    other_id = _lookup_id(admin_client, prefix, "Other")
    create_asset(admin_client, name="Matching asset", **{field: match_id})
    create_asset(admin_client, name="Other asset", **{field: other_id})

    result = admin_client.get("/api/v1/assets", params={field: match_id}).json()
    assert result["total"] == 1
    assert result["items"][0]["name"] == "Matching asset"


@pytest.mark.parametrize("condition", ["new", "good", "fair", "poor"])
def test_list_filters_by_condition(admin_client, condition):
    other = "poor" if condition != "poor" else "new"
    create_asset(admin_client, name="Conditioned", condition=condition)
    create_asset(admin_client, name="Different", condition=other)

    result = admin_client.get("/api/v1/assets", params={"condition": condition}).json()
    assert result["total"] == 1
    assert result["items"][0]["name"] == "Conditioned"


def test_list_filters_by_source(admin_client, db):
    matching = create_asset(admin_client, name="Synced asset")
    create_asset(admin_client, name="Manual asset")

    asset = db.get(Asset, matching["id"])
    asset.source = "jumpcloud"
    db.commit()

    result = admin_client.get("/api/v1/assets", params={"source": "jumpcloud"}).json()
    assert result["total"] == 1
    assert result["items"][0]["name"] == "Synced asset"


def test_list_filters_by_brand_case_insensitive_substring(admin_client):
    create_asset(admin_client, name="Apple laptop", brand="Apple")
    create_asset(admin_client, name="Dell laptop", brand="Dell")

    result = admin_client.get("/api/v1/assets", params={"brand": "app"}).json()
    assert result["total"] == 1
    assert result["items"][0]["name"] == "Apple laptop"


def test_list_filters_combine_with_and(admin_client):
    location_id = _lookup_id(admin_client, "locations", "HQ")
    other_location_id = _lookup_id(admin_client, "locations", "Remote")
    create_asset(
        admin_client, name="Target", brand="Apple", location_id=location_id, condition="good"
    )
    create_asset(
        admin_client, name="Wrong brand", brand="Dell", location_id=location_id, condition="good"
    )
    create_asset(
        admin_client, name="Wrong location", brand="Apple", location_id=other_location_id,
        condition="good",
    )
    create_asset(
        admin_client, name="Wrong condition", brand="Apple", location_id=location_id,
        condition="poor",
    )

    result = admin_client.get(
        "/api/v1/assets",
        params={"brand": "apple", "location_id": location_id, "condition": "good"},
    ).json()
    assert result["total"] == 1
    assert result["items"][0]["name"] == "Target"


def test_viewer_can_read_but_not_mutate(admin_client, viewer_client):
    asset = create_asset(admin_client)

    assert viewer_client.get("/api/v1/assets").status_code == 200
    assert viewer_client.get(f"/api/v1/assets/{asset['id']}").status_code == 200

    forbidden = viewer_client.post(
        "/api/v1/assets", json={"name": "Nope", "category_id": asset["category_id"]}
    )
    assert forbidden.status_code == 403
    assert forbidden.headers["content-type"] == "application/problem+json"
    assert viewer_client.patch(f"/api/v1/assets/{asset['id']}", json={"name": "N"}).status_code == 403
    assert viewer_client.delete(f"/api/v1/assets/{asset['id']}").status_code == 403


# --- Assignment sync opt-out (API + detail page control) ---------------------------
#
# Synced assets follow the connector's device->user binding; detaching one hands
# its assignment to humans for good (see app.services.sync._sync_assignment).


def _synced_asset(admin_client, db, source: str = "jumpcloud") -> dict:
    """An asset that looks like a connector created it."""
    created = create_asset(admin_client)
    row = db.get(Asset, created["id"])
    row.source = source
    row.external_id = "dev-1"
    db.commit()
    return created


def test_assignment_sync_endpoint_sets_and_clears_flag(admin_client, db):
    asset = _synced_asset(admin_client, db)

    response = admin_client.post(
        f"/api/v1/assets/{asset['id']}/assignment-sync", json={"ignored": True}
    )
    assert response.status_code == 200, response.text
    assert response.json()["custom_fields"]["assignment_sync_ignored"] is True

    cleared = admin_client.post(
        f"/api/v1/assets/{asset['id']}/assignment-sync", json={"ignored": False}
    )
    assert cleared.status_code == 200
    assert "assignment_sync_ignored" not in cleared.json()["custom_fields"]


def test_assignment_sync_endpoint_404s_for_unknown_asset(admin_client):
    response = admin_client.post("/api/v1/assets/9999/assignment-sync", json={"ignored": True})
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"


def test_assignment_sync_endpoint_forbidden_for_viewer(admin_client, viewer_client, db):
    asset = _synced_asset(admin_client, db)
    response = viewer_client.post(
        f"/api/v1/assets/{asset['id']}/assignment-sync", json={"ignored": True}
    )
    assert response.status_code == 403
    assert response.headers["content-type"] == "application/problem+json"


def test_patch_custom_fields_can_clobber_the_flag(admin_client, db):
    """Documented interaction: PATCH replaces custom_fields wholesale (last write
    wins), so it can both set and drop the engine-owned key."""
    asset = _synced_asset(admin_client, db)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assignment-sync", json={"ignored": True})

    patched = admin_client.patch(
        f"/api/v1/assets/{asset['id']}", json={"custom_fields": {"rack": "B2"}}
    )
    assert patched.status_code == 200
    assert "assignment_sync_ignored" not in patched.json()["custom_fields"]


def test_detail_page_shows_assignment_sync_control_for_synced_asset(admin_client, db):
    asset = _synced_asset(admin_client, db)

    detail = admin_client.get(f"/assets/{asset['id']}")
    assert detail.status_code == 200
    assert "Assignment follows JumpCloud" in detail.text
    assert "Detach" in detail.text
    assert f"/assets/{asset['id']}/assignment-sync" in detail.text

    admin_client.post(f"/api/v1/assets/{asset['id']}/assignment-sync", json={"ignored": True})
    detached = admin_client.get(f"/assets/{asset['id']}")
    assert "Assignment sync off — managed manually here" in detached.text
    assert "Re-attach" in detached.text


def test_detail_page_hides_assignment_sync_control_for_manual_asset(admin_client):
    asset = create_asset(admin_client)

    detail = admin_client.get(f"/assets/{asset['id']}")
    assert detail.status_code == 200
    assert "Assignment sync" not in detail.text
    assert "assignment-sync" not in detail.text


def test_web_detach_action_redirects_and_persists(admin_client, db):
    asset = _synced_asset(admin_client, db, source="intune")

    response = admin_client.post(
        f"/assets/{asset['id']}/assignment-sync", data={"ignored": "true"}
    )
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/assets/{asset['id']}"

    row = db.get(Asset, asset["id"])
    db.refresh(row)
    assert row.custom_fields["assignment_sync_ignored"] is True
    assert "Assignment follows Intune" not in admin_client.get(f"/assets/{asset['id']}").text


def test_viewer_sees_assignment_sync_state_without_action(admin_client, db):
    asset = _synced_asset(admin_client, db)
    viewer = _web_viewer_client(db)

    detail = viewer.get(f"/assets/{asset['id']}")
    assert detail.status_code == 200
    assert "Assignment follows JumpCloud" in detail.text
    assert "assignment-sync" not in detail.text  # no admin control


# --- Direct reassignment (assigned -> different person, one step) -------------------
#
# Return-then-Assign in a single transaction: the asset is never briefly free, the
# audit trail still shows the "return" + "assign" pair, and both webhooks fire.


def _service_asset(db, name: str = "Loaner", **kwargs) -> Asset:
    category_id = db.scalar(select(Category.id).where(Category.name == "Laptop"))
    return service.create_asset(db, AssetCreate(name=name, category_id=category_id, **kwargs),
                                ACTOR)


def _service_person(db, full_name: str, email: str, *, is_active: bool = True) -> Person:
    person = Person(full_name=full_name, email=email, is_active=is_active)
    db.add(person)
    db.commit()
    return person


def _asset_audit_actions(db, asset_id: int) -> list[str]:
    return list(
        db.scalars(
            select(AuditLog.action)
            .where(AuditLog.entity_type == "asset", AuditLog.entity_id == asset_id)
            .order_by(AuditLog.id.desc())
        )
    )


def test_reassign_closes_old_assignment_and_opens_new(db):
    asset = _service_asset(db)
    ada = _service_person(db, "Ada Lovelace", "ada@example.com")
    grace = _service_person(db, "Grace Hopper", "grace@example.com")
    service.assign_asset(db, asset.id, ada.id, "onboarding", ACTOR)

    reassigned = service.reassign_asset(db, asset.id, grace.id, "team swap", ACTOR)

    assert reassigned.status == "assigned"
    open_assignment = reassigned.open_assignment
    assert open_assignment.person_id == grace.id
    assert open_assignment.note == "team swap"
    closed = [a for a in reassigned.assignments if a.returned_at is not None]
    assert len(closed) == 1
    assert closed[0].person_id == ada.id
    # Two entries, in the order the two-step flow would have produced them.
    assert _asset_audit_actions(db, asset.id) == ["assign", "return", "assign", "create"]


def test_reassign_without_open_assignment_409(db):
    asset = _service_asset(db)
    ada = _service_person(db, "Ada Lovelace", "ada@example.com")

    with pytest.raises(Exception) as exc_info:
        service.reassign_asset(db, asset.id, ada.id, None, ACTOR)
    assert exc_info.value.status_code == 409
    assert "assign it instead" in str(exc_info.value.detail)


def test_reassign_to_current_holder_409(db):
    asset = _service_asset(db)
    ada = _service_person(db, "Ada Lovelace", "ada@example.com")
    service.assign_asset(db, asset.id, ada.id, None, ACTOR)

    with pytest.raises(Exception) as exc_info:
        service.reassign_asset(db, asset.id, ada.id, None, ACTOR)
    assert exc_info.value.status_code == 409
    assert "already assigned to Ada Lovelace" in str(exc_info.value.detail)
    # Nothing changed: still one open assignment, no extra audit entries.
    assert service.get_asset(db, asset.id).open_assignment.person_id == ada.id
    assert _asset_audit_actions(db, asset.id) == ["assign", "create"]


def test_reassign_to_inactive_person_409(db):
    asset = _service_asset(db)
    ada = _service_person(db, "Ada Lovelace", "ada@example.com")
    retired = _service_person(db, "Alan Turing", "alan@example.com", is_active=False)
    service.assign_asset(db, asset.id, ada.id, None, ACTOR)

    with pytest.raises(Exception) as exc_info:
        service.reassign_asset(db, asset.id, retired.id, None, ACTOR)
    assert exc_info.value.status_code == 409
    assert "inactive" in str(exc_info.value.detail)


def test_reassign_unknown_person_404(db):
    asset = _service_asset(db)
    ada = _service_person(db, "Ada Lovelace", "ada@example.com")
    service.assign_asset(db, asset.id, ada.id, None, ACTOR)

    with pytest.raises(Exception) as exc_info:
        service.reassign_asset(db, asset.id, 9999, None, ACTOR)
    assert exc_info.value.status_code == 404


def test_reassign_emits_returned_and_assigned(db, monkeypatch):
    """Both halves of the transition reach subscribers; end-to-end delivery of
    these events is covered in tests/test_webhooks.py."""
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(service, "emit", lambda event, data: events.append((event, data)))

    asset = _service_asset(db)
    ada = _service_person(db, "Ada Lovelace", "ada@example.com")
    grace = _service_person(db, "Grace Hopper", "grace@example.com")
    service.assign_asset(db, asset.id, ada.id, None, ACTOR)
    events.clear()

    service.reassign_asset(db, asset.id, grace.id, None, ACTOR)

    assert [event for event, _ in events] == ["asset.returned", "asset.assigned"]
    assert all(payload["assigned_to"] == grace.id for _, payload in events)


def test_reassign_api_endpoint(admin_client):
    asset = create_asset(admin_client)
    ada = create_person(admin_client)
    grace = create_person(admin_client, full_name="Grace Hopper", email="grace@example.com")
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": ada["id"]})

    response = admin_client.post(
        f"/api/v1/assets/{asset['id']}/reassign",
        json={"person_id": grace["id"], "note": "team swap"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "assigned"
    assert body["assigned_to"] == grace["id"]
    assert body["assignee_name"] == "Grace Hopper"

    history = admin_client.get(f"/api/v1/assets/{asset['id']}/history").json()
    assert len(history["assignments"]) == 2
    closed = [a for a in history["assignments"] if a["returned_at"] is not None]
    assert [a["person_name"] for a in closed] == ["Ada Lovelace"]


def test_reassign_api_rejects_unassigned_asset(admin_client):
    asset = create_asset(admin_client)
    person = create_person(admin_client)

    response = admin_client.post(
        f"/api/v1/assets/{asset['id']}/reassign", json={"person_id": person["id"]}
    )
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"


def test_reassign_api_forbidden_for_viewer(admin_client, viewer_client):
    asset = create_asset(admin_client)
    ada = create_person(admin_client)
    grace = create_person(admin_client, full_name="Grace Hopper", email="grace@example.com")
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": ada["id"]})

    response = viewer_client.post(
        f"/api/v1/assets/{asset['id']}/reassign", json={"person_id": grace["id"]}
    )
    assert response.status_code == 403
    assert response.headers["content-type"] == "application/problem+json"


def test_detail_page_shows_reassign_only_when_assigned(admin_client):
    asset = create_asset(admin_client)
    person = create_person(admin_client)

    unassigned = admin_client.get(f"/assets/{asset['id']}")
    assert "Reassign" not in unassigned.text

    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})
    assigned = admin_client.get(f"/assets/{asset['id']}")
    assert "Reassign" in assigned.text
    assert f"/assets/{asset['id']}/assign?reassign=1" in assigned.text


def test_assign_modal_renders_in_reassign_mode(admin_client):
    asset = create_asset(admin_client)
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})

    modal = admin_client.get(f"/assets/{asset['id']}/assign?reassign=1")
    assert modal.status_code == 200
    assert f"Reassign {asset['asset_tag']}" in modal.text
    assert "Currently with Ada Lovelace" in modal.text
    assert f'hx-post="/assets/{asset["id"]}/reassign"' in modal.text

    plain = admin_client.get(f"/assets/{asset['id']}/assign")
    assert f"Assign {asset['asset_tag']}" in plain.text
    assert "reassign" not in plain.text


def test_web_reassign_submit_redirects_and_persists(admin_client, db):
    asset = create_asset(admin_client)
    ada = create_person(admin_client)
    grace = create_person(admin_client, full_name="Grace Hopper", email="grace@example.com")
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": ada["id"]})

    response = admin_client.post(
        f"/assets/{asset['id']}/reassign", data={"person_id": grace["id"], "note": "swap"}
    )
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/assets/{asset['id']}"

    current = admin_client.get(f"/api/v1/assets/{asset['id']}").json()
    assert current["assigned_to"] == grace["id"]


def test_web_reassign_error_rerenders_modal_in_reassign_mode(admin_client):
    asset = create_asset(admin_client)
    ada = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": ada["id"]})

    response = admin_client.post(
        f"/assets/{asset['id']}/reassign", data={"person_id": ada["id"]}
    )
    assert response.status_code == 409
    assert "already assigned to Ada Lovelace" in response.text
    assert f'hx-post="/assets/{asset["id"]}/reassign"' in response.text
