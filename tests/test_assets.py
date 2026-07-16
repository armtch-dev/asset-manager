from tests.helpers import create_asset, create_person


def test_create_asset_with_auto_tag(admin_client):
    asset = create_asset(admin_client)
    assert asset["asset_tag"] == "IT-0001"
    assert asset["status"] == "in_stock"
    assert asset["category_name"] == "Laptop"

    second = create_asset(admin_client, name="Dell XPS")
    assert second["asset_tag"] == "IT-0002"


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
