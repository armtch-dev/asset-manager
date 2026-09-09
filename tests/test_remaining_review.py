from sqlalchemy import inspect

from app.models import Assignment, Person, utcnow
from app.services import assets
from tests.helpers import create_asset, create_person


def test_asset_list_loads_current_assignment_without_history(admin_client, db):
    asset = create_asset(admin_client)
    person = create_person(admin_client)
    db.add_all([Assignment(asset_id=asset["id"], person_id=person["id"], returned_at=utcnow())
                for _ in range(30)])
    db.add(Assignment(asset_id=asset["id"], person_id=person["id"]))
    db.commit()
    db.expunge_all()
    rows, _ = assets.list_assets(db)
    assert rows[0].open_assignment.person.full_name == person["full_name"]
    assert "assignments" in inspect(rows[0]).unloaded
    detail = assets.get_asset(db, asset["id"])
    assert len(detail.assignments) == 31


def test_assignment_choices_do_not_silently_hide_people(admin_client, db):
    asset = create_asset(admin_client)
    db.add_all([Person(full_name=f"Person {i:04}", email=f"person{i}@example.test")
                for i in range(1001)])
    db.commit()
    response = admin_client.get(f"/assets/{asset['id']}/assign")
    assert "Person 1000" in response.text


def test_expired_htmx_session_redirects_whole_page(client):
    response = client.get("/assets", headers={"HX-Request": "true"}, follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == "/login"
    assert response.text == ""
