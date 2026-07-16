import pytest
from sqlalchemy.orm import sessionmaker

from app.api import integrations as integrations_api
from app.integrations import CONNECTORS
from app.integrations.base import ExternalDevice, ExternalUser
from app.main import app
from app.services import sync as sync_service

# The integrations router is wired into the app by the orchestrator in a later
# phase; mount it here so the API is exercisable in tests.
if not any(getattr(route, "path", "").startswith("/api/v1/integrations") for route in app.routes):
    app.include_router(
        integrations_api.router, prefix="/api/v1/integrations", tags=["integrations"]
    )

API_KEY = "supersecretapikey123"


class StubConnector:
    provider = "jumpcloud"

    def __init__(self):
        self.devices: list[ExternalDevice] = []
        self.users: list[ExternalUser] = []
        self.connection_result: tuple[bool, str] = (True, "ok")

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        return self.connection_result

    def fetch_devices(self, settings: dict):
        yield from self.devices

    def fetch_users(self, settings: dict):
        yield from self.users


@pytest.fixture()
def stub_jumpcloud(monkeypatch):
    connector = StubConnector()
    monkeypatch.setitem(CONNECTORS, "jumpcloud", connector)
    return connector


def create_integration(admin_client, **overrides) -> dict:
    payload = {
        "provider": "jumpcloud",
        "name": "JumpCloud Prod",
        "settings": {"api_key": API_KEY},
    }
    payload.update(overrides)
    response = admin_client.post("/api/v1/integrations", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def test_settings_are_masked_everywhere(admin_client):
    created = create_integration(admin_client)
    assert created["settings"] == {"api_key": "•••y123"}
    assert created["provider"] == "jumpcloud"
    assert created["last_sync_at"] is None

    detail = admin_client.get(f"/api/v1/integrations/{created['id']}")
    assert detail.status_code == 200
    assert detail.json()["settings"] == {"api_key": "•••y123"}
    assert API_KEY not in detail.text

    listing = admin_client.get("/api/v1/integrations")
    assert listing.status_code == 200
    assert API_KEY not in listing.text

    # Short values are fully masked (no suffix leak).
    updated = admin_client.patch(
        f"/api/v1/integrations/{created['id']}", json={"settings": {"api_key": "tiny"}}
    )
    assert updated.status_code == 200
    assert updated.json()["settings"] == {"api_key": "•••"}


def test_integration_crud(admin_client):
    created = create_integration(admin_client, sync_interval_minutes=60)
    assert created["sync_interval_minutes"] == 60

    duplicate = admin_client.post(
        "/api/v1/integrations",
        json={"provider": "jumpcloud", "name": "JumpCloud Prod", "settings": {}},
    )
    assert duplicate.status_code == 409

    unsupported = admin_client.post(
        "/api/v1/integrations", json={"provider": "kandji", "name": "Kandji", "settings": {}}
    )
    assert unsupported.status_code == 422

    patched = admin_client.patch(
        f"/api/v1/integrations/{created['id']}", json={"enabled": False, "name": "JC"}
    )
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False
    assert patched.json()["name"] == "JC"

    deleted = admin_client.delete(f"/api/v1/integrations/{created['id']}")
    assert deleted.status_code == 204
    assert admin_client.get(f"/api/v1/integrations/{created['id']}").status_code == 404


def test_viewer_readonly(admin_client, viewer_client):
    created = create_integration(admin_client)
    url = f"/api/v1/integrations/{created['id']}"

    assert viewer_client.get("/api/v1/integrations").status_code == 200
    assert viewer_client.get(url).status_code == 200
    assert viewer_client.get(f"{url}/runs").status_code == 200

    payload = {"provider": "intune", "name": "Viewer Intune", "settings": {}}
    assert viewer_client.post("/api/v1/integrations", json=payload).status_code == 403
    assert viewer_client.patch(url, json={"enabled": False}).status_code == 403
    assert viewer_client.delete(url).status_code == 403
    assert viewer_client.post(f"{url}/sync").status_code == 403


def test_create_with_verify_flag(admin_client, stub_jumpcloud):
    stub_jumpcloud.connection_result = (False, "invalid api key")
    payload = {"provider": "jumpcloud", "name": "JC Bad", "settings": {"api_key": "nope"}}
    response = admin_client.post("/api/v1/integrations?verify=true", json=payload)
    assert response.status_code == 400
    assert "invalid api key" in response.json()["detail"]
    assert admin_client.get("/api/v1/integrations").json() == []  # nothing saved

    stub_jumpcloud.connection_result = (True, "ok")
    response = admin_client.post("/api/v1/integrations?verify=true", json=payload)
    assert response.status_code == 201


def test_sync_trigger_returns_202_and_run_completes(
    admin_client, engine, monkeypatch, stub_jumpcloud
):
    # execute_run opens its own session; point it at the test engine.
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(sync_service, "get_session_factory", lambda: factory)
    stub_jumpcloud.users = [
        ExternalUser(external_id="u-1", full_name="Grace Hopper", email="grace@example.com")
    ]
    stub_jumpcloud.devices = [
        ExternalDevice(external_id="d-1", serial_number="SN-42", name="grace-laptop")
    ]
    integration = create_integration(admin_client)

    response = admin_client.post(f"/api/v1/integrations/{integration['id']}/sync")
    assert response.status_code == 202
    run_id = response.json()["sync_run_id"]
    assert isinstance(run_id, int)

    # TestClient executes BackgroundTasks before returning, so the run is done.
    runs = admin_client.get(f"/api/v1/integrations/{integration['id']}/runs")
    assert runs.status_code == 200
    data = runs.json()
    assert data["total"] == 1
    run = data["items"][0]
    assert run["id"] == run_id
    assert run["status"] == "success"
    assert run["created_count"] == 2
    assert run["finished_at"] is not None

    refreshed = admin_client.get(f"/api/v1/integrations/{integration['id']}").json()
    assert refreshed["last_sync_status"] == "success"
    assert refreshed["last_sync_at"] is not None

    # The synced asset is visible through the assets API.
    assets = admin_client.get("/api/v1/assets", params={"q": "SN-42"}).json()
    assert assets["total"] == 1
    assert assets["items"][0]["source"] == "jumpcloud"


def test_runs_listing_pagination_and_unknown_integration(
    admin_client, engine, monkeypatch, stub_jumpcloud
):
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(sync_service, "get_session_factory", lambda: factory)
    integration = create_integration(admin_client)

    for _ in range(3):
        assert (
            admin_client.post(f"/api/v1/integrations/{integration['id']}/sync").status_code == 202
        )

    page = admin_client.get(
        f"/api/v1/integrations/{integration['id']}/runs", params={"page": 1, "per_page": 2}
    ).json()
    assert page["total"] == 3
    assert len(page["items"]) == 2
    assert page["items"][0]["id"] > page["items"][1]["id"]  # newest first

    assert admin_client.get("/api/v1/integrations/9999/runs").status_code == 404
