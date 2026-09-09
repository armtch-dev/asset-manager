import pytest
from sqlalchemy.exc import IntegrityError

from app.models import Assignment
from tests.helpers import create_asset, create_person


def test_assignment_database_constraint_and_reassignment(admin_client, db):
    asset = create_asset(admin_client)
    first = create_person(admin_client)
    second = create_person(admin_client, email="second@example.com")
    url = f"/api/v1/assets/{asset['id']}"
    assert admin_client.post(url + "/assign", json={"person_id": first["id"]}).status_code == 200
    db.add(Assignment(asset_id=asset["id"], person_id=second["id"]))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()
    response = admin_client.post(url + "/reassign", json={"person_id": second["id"]})
    assert response.status_code == 200, response.text
    assert response.json()["assigned_to"] == second["id"]


def test_lifecycle_changes_require_return_and_active_records(admin_client):
    person = create_person(admin_client)
    asset = create_asset(admin_client)
    url = f"/api/v1/assets/{asset['id']}"
    assert admin_client.patch(url, json={"status": "assigned"}).status_code == 409
    assert admin_client.post(url + "/assign", json={"person_id": person["id"]}).status_code == 200
    for status in ("in_stock", "retired", "disposed", "lost"):
        assert admin_client.patch(url, json={"status": status}).status_code == 409
    assert admin_client.patch(url, json={"status": "in_repair"}).status_code == 200
    assert admin_client.delete(url).status_code == 409
    assert admin_client.post("/api/v1/assets/bulk-delete", json={"ids": [asset["id"]]}).status_code == 409
    assert admin_client.post(url + "/return").status_code == 200
    assert admin_client.delete(url).status_code == 204
    assert admin_client.post(url + "/assign", json={"person_id": person["id"]}).status_code == 404
    assert admin_client.patch(url, json={"status": "in_stock"}).status_code == 404
    other = create_asset(admin_client)
    admin_client.patch(f"/api/v1/people/{person['id']}", json={"is_active": False})
    assert admin_client.post(f"/api/v1/assets/{other['id']}/assign", json={"person_id": person["id"]}).status_code == 409


@pytest.mark.parametrize("mutation", ["deleted", "retired", "inactive"])
def test_assignment_rechecks_stale_lifecycle_state(admin_client, db, mutation):
    from fastapi import HTTPException
    from sqlalchemy.orm import Session

    from app.models import Asset, Person, utcnow
    from app.services.assets import apply_assignment
    from app.services.auth import Actor

    asset = create_asset(admin_client)
    person = create_person(admin_client)
    with Session(db.get_bind()) as stale:
        target = stale.get(Asset, asset["id"])
        recipient = stale.get(Person, person["id"])
        fresh = db.get(Asset, asset["id"])
        if mutation == "deleted":
            fresh.deleted_at = utcnow()
        elif mutation == "retired":
            fresh.status = "retired"
        else:
            db.get(Person, person["id"]).is_active = False
        db.commit()
        with pytest.raises(HTTPException) as error:
            apply_assignment(stale, target, recipient, None, Actor("user", 1, "test", "admin"))
        assert error.value.status_code == (404 if mutation == "deleted" else 409)


def test_concurrent_assignments_leave_one_holder(admin_client, db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import HTTPException
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from app.models import Asset, Person
    from app.services.assets import apply_assignment
    from app.services.auth import Actor

    asset = create_asset(admin_client)
    person = create_person(admin_client)
    barrier = Barrier(2)

    def assign():
        with Session(db.get_bind()) as session:
            target = session.get(Asset, asset["id"])
            recipient = session.get(Person, person["id"])
            barrier.wait(timeout=5)
            try:
                apply_assignment(session, target, recipient, None,
                                 Actor("user", 1, "test", "admin"))
                session.commit()
                return 200
            except HTTPException as error:
                session.rollback()
                return error.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: assign(), range(2))) == [200, 409]
    assert db.scalar(select(func.count()).select_from(Assignment).where(
        Assignment.asset_id == asset["id"], Assignment.returned_at.is_(None)
    )) == 1


def test_delete_and_assign_serialize_lifecycle_checks(admin_client, db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import HTTPException
    from sqlalchemy.orm import Session

    from app.models import Asset, Person
    from app.services import assets
    from app.services.auth import Actor

    asset = create_asset(admin_client)
    person = create_person(admin_client)
    barrier = Barrier(2)
    actor = Actor("user", 1, "test", "admin")
    monkeypatch.setattr(assets, "emit", lambda *_: None)

    def mutate(action):
        with Session(db.get_bind()) as session:
            target = session.get(Asset, asset["id"])
            recipient = session.get(Person, person["id"])
            barrier.wait(timeout=5)
            try:
                if action == "assign":
                    assets.apply_assignment(session, target, recipient, None, actor)
                    session.commit()
                else:
                    assets.soft_delete_asset(session, asset["id"], actor)
                return 200
            except HTTPException as error:
                session.rollback()
                return error.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(mutate, ["assign", "delete"]))
    assert result in ([200, 409], [404, 200])
    db.expire_all()
    target = db.get(Asset, asset["id"])
    assert not (target.deleted_at and target.open_assignment)
