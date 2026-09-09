"""Asset detail keeps operational controls alongside the grouped property layout."""

from sqlalchemy import select

from app.models import Category


def test_detail_preserves_actions_holder_and_record_tabs(admin_client, db):
    category_id = db.scalar(select(Category.id).where(Category.name == "Laptop"))
    created = admin_client.post("/api/v1/assets", json={
        "name": "Design check laptop", "category_id": category_id,
        "serial_number": "DETAIL-123", "notes": "Keep the charger with this device.",
    })
    assert created.status_code == 201, created.text
    asset_id = created.json()["id"]
    body = admin_client.get(f"/assets/{asset_id}").text
    for label in ("Identification", "Ownership", "Purchase &amp; lifecycle",
                  "Current holder", "Not currently assigned.", "Lifecycle history",
                  "DETAIL-123"):
        assert label in body
    for action in ("assign", "retire", "edit", "label"):
        assert f'/assets/{asset_id}/{action}"' in body
    for tab in ("history", "attachments", "system", "notes"):
        assert f'hx-get="/assets/{asset_id}/tabs/{tab}"' in body
        response = admin_client.get(f"/assets/{asset_id}/tabs/{tab}")
        assert response.status_code == 200, response.text
    assert "Keep the charger" in response.text

    person = admin_client.post("/api/v1/people", json={
        "full_name": "Jordan Holder", "email": "jordan@example.com",
        "department": "Operations",
    })
    assert person.status_code == 201, person.text
    assigned = admin_client.post(f"/api/v1/assets/{asset_id}/assign", json={
        "person_id": person.json()["id"], "note": "Charger included",
    })
    assert assigned.status_code == 200, assigned.text
    body = admin_client.get(f"/assets/{asset_id}").text
    assert "Jordan Holder" in body and "Operations" in body
    assert "Charger included" in body
    assert "Not currently assigned." not in body
    assert f'hx-post="/assets/{asset_id}/return"' in body
    assert f'hx-get="/assets/{asset_id}/assign?reassign=1"' in body
