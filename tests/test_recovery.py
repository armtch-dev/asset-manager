from datetime import UTC, datetime

from sqlalchemy import select

from app.models import Asset, Assignment, Category, ComputerDetail, Person, User
from app.services.recovery import list_recovery
from tests.helpers import create_asset, create_person
from tests.test_perf_hardening import count_statements

API = "/api/v1/people/recovery"
WEB = "/people/recovery"
CONTACT = datetime(2025, 1, 2, 10, 30, tzinfo=UTC)


def test_recovery_access(client, viewer_client):
    assert client.get(API).status_code == 401
    assert client.get(WEB, follow_redirects=False).headers["location"] == "/login"
    assert viewer_client.get(API).status_code == 403


def test_web_viewer_cannot_see_recovery(admin_client, db):
    db.scalars(select(User)).one().role = "viewer"
    db.commit()
    assert admin_client.get(WEB).status_code == 403
    assert WEB not in admin_client.get("/people").text


def test_recovery_empty_and_validation(admin_client):
    assert WEB in admin_client.get("/people").text
    assert "No inactive people" in admin_client.get(WEB).text
    assert admin_client.get(API).json() == {"items": [], "total": 0, "page": 1, "per_page": 50}
    for path in (WEB + "?page=0", API + "?page=0", API + "?per_page=201"):
        assert admin_client.get(path).status_code == 422


def test_deactivation_surfaces_equipment_until_manual_return(admin_client):
    person = create_person(admin_client)
    asset = create_asset(admin_client)
    url = f"/api/v1/assets/{asset['id']}"
    assert admin_client.post(url + "/assign", json={"person_id": person["id"]}).is_success
    assert admin_client.get(API).json()["total"] == 0
    assert admin_client.delete(f"/api/v1/people/{person['id']}").json()["deactivated"]
    assert admin_client.get(API).json()["total"] == 1
    assert admin_client.post(url + "/return", json={}).is_success
    assert admin_client.get(API).json()["total"] == 0


def test_only_outstanding_equipment_no_custody_changes(db, admin_client):
    category = db.scalar(select(Category))
    inactive = Person(full_name="Alex", email="alex@example.com", is_active=False)
    active = Person(full_name="Sam", email="sam@example.com", source="jumpcloud")
    past = Person(full_name="Pat", email="pat@example.com", is_active=False)
    for tag, person in [("A", inactive), ("B", inactive), ("C", active), ("D", past),
                        ("E", past), ("F", inactive), ("G", inactive)]:
        asset = Asset(asset_tag=tag, name=f"Device {tag}", category=category, status="assigned")
        if tag == "A":
            asset.computer_detail = ComputerDetail(last_contact_at=CONTACT, raw={"private": 1})
        if tag in ("D", "F"):
            asset.deleted_at = CONTACT
        assignment = Assignment(person=person, asset=asset)
        if tag in ("E", "G"):
            assignment.returned_at = CONTACT
            asset.status = "in_stock"
        db.add(assignment)
    db.commit()
    custody = select(
        Assignment.id, Assignment.asset_id, Assignment.person_id, Assignment.returned_at
    ).order_by(Assignment.id)
    before = db.execute(custody).all()
    data = admin_client.get(API).json()
    assert data["total"] == 1
    holder, = data["items"]
    assert holder["person_id"] == inactive.id and holder["asset_count"] == 2
    first, second = holder["assets"]
    assert [first["asset_tag"], second["asset_tag"]] == ["A", "B"]
    assert datetime.fromisoformat(first["last_contact_at"]) == CONTACT
    assert second["last_contact_at"] is None and "raw" not in first
    html = admin_client.get(WEB).text
    assert "Equipment recovery" in html and f'href="/people/{inactive.id}"' in html
    assert f'href="/assets/{first["asset_id"]}"' in html and CONTACT.isoformat() in html
    assert "Unknown" in html and "Device C" not in html and "Device F" not in html
    assert db.execute(custody).all() == before
    assert db.scalar(select(Asset.status).where(Asset.asset_tag == "A")) == "assigned"


def test_recovery_pages_by_holder_without_per_row_queries(db, engine, admin_client):
    category = db.scalar(select(Category))
    people = [Person(full_name="Same", email=f"p{i}@example.com", is_active=False)
              for i in range(26)]
    db.add_all(people)
    for i, person in enumerate(people):
        for suffix in ("a", "b"):
            asset = Asset(asset_tag=f"{i}-{suffix}", name="Laptop", category=category,
                          status="assigned")
            db.add(Assignment(person=person, asset=asset))
    db.commit()
    with count_statements(engine) as counts:
        holders, total = list_recovery(db)
        assert total == len(holders) == 26
        assert all(holder.asset_count == 2 for holder in holders)
    assert counts["total"] == 2
    page = admin_client.get(API + "?page=2&per_page=1").json()
    assert page["total"] == 26 and page["page"] == 2 and page["per_page"] == 1
    holder, = page["items"]
    assert holder["person_id"] == holders[1].person_id and len(holder["assets"]) == 2
    first = admin_client.get(WEB).text
    assert "<html" in first and holders[0].email in first and holders[-1].email not in first
    assert 'hx-get="/people/recovery?page=2"' in first
    second = admin_client.get(WEB + "?page=2", headers={"HX-Request": "true"})
    assert second.headers["HX-Push-Url"] == WEB + "?page=2"
    assert holders[-1].email in second.text and holders[0].email not in second.text
    assert "<html" not in second.text and 'id="recovery-table"' in second.text
