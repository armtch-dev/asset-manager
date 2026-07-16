def category_id(client, name: str = "Laptop") -> int:
    categories = client.get("/api/v1/categories").json()
    return next(c["id"] for c in categories if c["name"] == name)


def create_person(admin_client, **overrides) -> dict:
    payload = {"full_name": "Ada Lovelace", "email": "ada@example.com"}
    payload.update(overrides)
    response = admin_client.post("/api/v1/people", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def create_asset(admin_client, **overrides) -> dict:
    payload = {"name": "MacBook Pro 14", "category_id": category_id(admin_client)}
    payload.update(overrides)
    response = admin_client.post("/api/v1/assets", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def create_license(admin_client, **overrides) -> dict:
    payload = {"software_name": "Slack"}
    payload.update(overrides)
    response = admin_client.post("/api/v1/licenses", json=payload)
    assert response.status_code == 201, response.text
    return response.json()
