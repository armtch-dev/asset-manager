from tests.helpers import create_asset, create_person


def test_person_crud(admin_client):
    person = create_person(admin_client, department="Engineering", title="Engineer")
    assert person["contract_type"] == "full_time"

    fetched = admin_client.get(f"/api/v1/people/{person['id']}").json()
    assert fetched["email"] == "ada@example.com"

    updated = admin_client.patch(
        f"/api/v1/people/{person['id']}", json={"contract_type": "contractor"}
    )
    assert updated.status_code == 200
    assert updated.json()["contract_type"] == "contractor"

    deleted = admin_client.delete(f"/api/v1/people/{person['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "deactivated": False}
    assert admin_client.get(f"/api/v1/people/{person['id']}").status_code == 404


def test_invalid_contract_type_422(admin_client):
    response = admin_client.post(
        "/api/v1/people",
        json={"full_name": "Bad", "email": "bad@example.com", "contract_type": "intern"},
    )
    assert response.status_code == 422
    assert isinstance(response.json()["errors"], list)


def test_duplicate_email_409(admin_client):
    create_person(admin_client)
    response = admin_client.post(
        "/api/v1/people", json={"full_name": "Copy", "email": "ada@example.com"}
    )
    assert response.status_code == 409


def test_list_people_filters(admin_client):
    create_person(admin_client, full_name="Grace Hopper", email="grace@example.com",
                  department="Engineering")
    create_person(admin_client, full_name="Jean Bartik", email="jean@example.com",
                  contract_type="contractor", department="IT")

    everyone = admin_client.get("/api/v1/people").json()
    assert everyone["total"] == 2

    searched = admin_client.get("/api/v1/people", params={"q": "grace"}).json()
    assert searched["total"] == 1
    assert searched["items"][0]["full_name"] == "Grace Hopper"

    contractors = admin_client.get(
        "/api/v1/people", params={"contract_type": "contractor"}
    ).json()
    assert contractors["total"] == 1

    department = admin_client.get("/api/v1/people", params={"department": "IT"}).json()
    assert department["total"] == 1


def test_delete_person_with_history_deactivates(admin_client):
    asset = create_asset(admin_client)
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})

    deleted = admin_client.delete(f"/api/v1/people/{person['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": False, "deactivated": True}

    still_there = admin_client.get(f"/api/v1/people/{person['id']}").json()
    assert still_there["is_active"] is False
