"""Tests for the MCP connector the app serves at ``/mcp`` (``app/mcp_server.py``).

The endpoint is off unless ``MCP_ENABLED`` is set, so every test here builds its
own app with a patched ``Settings`` — the shared ``client`` fixture's app has no
/mcp at all, which is the first thing asserted.

The transport is streamable HTTP in stateless mode with JSON responses, so a
request is a plain ``POST /mcp`` carrying one JSON-RPC message and the answer
comes straight back as JSON: no session id, no SSE parsing, and TestClient is
enough to drive the real protocol end to end. Tools are exercised against the
real database through the real API (they self-call the app in-process), so these
assertions cover auth forwarding, role enforcement and response shaping at once.
"""

import base64
import hashlib
import json
import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main
from app.config import Settings
from app.db import get_db
from app.models import AuditLog, User
from app.schemas.assets import AssetCreate, AssetUpdate
from app.services import oauth as oauth_service
from app.services.assets import SORTABLE_COLUMNS
from app.services.auth import create_api_token
from tests.helpers import create_asset, create_person

pytest.importorskip("mcp", reason="the MCP SDK ships in requirements.txt")

MCP_URL = "/mcp"

#: Clients must accept both, per the streamable HTTP spec.
ACCEPT = "application/json, text/event-stream"

EXPECTED_TOOLS = {
    "check_connection",
    "list_categories_and_lookups",
    "search_assets",
    "get_asset",
    "create_asset",
    "update_asset",
    "assign_asset",
    "return_asset",
    "reassign_asset",
    "search_people",
    "get_person",
    "get_dashboard_stats",
    "list_stolen_reports",
    "dismiss_stolen_report",
}

WRITE_TOOLS = {
    "create_asset",
    "update_asset",
    "assign_asset",
    "return_asset",
    "reassign_asset",
    "dismiss_stolen_report",
}


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture()
def mcp_client_factory(monkeypatch, engine, db):
    """Build a TestClient for an app with /mcp enabled (and optional ALLOWED_HOSTS)."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_get_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    clients: list[TestClient] = []

    def build(**settings_kwargs) -> TestClient:
        settings = Settings(mcp_enabled=True, **settings_kwargs)
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        app = main.create_app()
        app.dependency_overrides[get_db] = override_get_db
        client = TestClient(app)
        client.__enter__()  # runs the lifespan: starts the MCP session manager
        clients.append(client)
        return client

    yield build
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture()
def mcp_client(mcp_client_factory) -> TestClient:
    return mcp_client_factory()


@pytest.fixture()
def admin_token(db) -> str:
    _, plaintext = create_api_token(db, "mcp-admin", "admin", None)
    db.commit()
    return plaintext


@pytest.fixture()
def viewer_token(db) -> str:
    _, plaintext = create_api_token(db, "mcp-viewer", "viewer", None)
    db.commit()
    return plaintext


def rpc(
    client: TestClient,
    method: str,
    params: dict | None = None,
    *,
    token: str | None = None,
    headers: dict | None = None,
):
    """Send one JSON-RPC message to /mcp and return the raw HTTP response."""
    request_headers = {"Accept": ACCEPT, "Content-Type": "application/json"}
    if token is not None:
        request_headers["Authorization"] = f"Bearer {token}"
    request_headers.update(headers or {})
    return client.post(
        MCP_URL,
        headers=request_headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def result(response) -> dict:
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    return body["result"]


def call_tool(client: TestClient, name: str, arguments: dict | None = None, *, token: str):
    """Invoke a tool and return its parsed JSON text content."""
    payload = result(
        rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, token=token)
    )
    assert payload["isError"] is False, payload
    return json.loads(payload["content"][0]["text"])


def call_tool_error(client: TestClient, name: str, arguments: dict, *, token: str) -> str:
    """Invoke a tool expected to fail and return the message the model sees."""
    response = rpc(client, "tools/call", {"name": name, "arguments": arguments}, token=token)
    assert response.status_code == 200, response.text
    body = response.json()
    if "error" in body:
        return json.dumps(body["error"])
    assert body["result"]["isError"] is True, body
    return body["result"]["content"][0]["text"]


def tools(client: TestClient, token: str) -> dict:
    return {tool["name"]: tool for tool in result(rpc(client, "tools/list", token=token))["tools"]}


# --------------------------------------------------------------------------- #
# Mounting and the env toggle
# --------------------------------------------------------------------------- #


def test_mcp_is_absent_unless_enabled(client):
    """The default app (MCP_ENABLED unset) has no /mcp route at all."""
    assert client.post(MCP_URL, json={}).status_code == 404
    assert client.get(MCP_URL).status_code == 404


def test_initialize_handshake(mcp_client, admin_token):
    payload = result(
        rpc(
            mcp_client,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
            token=admin_token,
        )
    )
    assert payload["serverInfo"]["name"] == "asset_manager_mcp"
    assert "tools" in payload["capabilities"]


def test_endpoint_answers_json_not_sse(mcp_client, admin_token):
    """Stateless + JSON mode: no session id is issued and the body is plain JSON."""
    response = rpc(mcp_client, "tools/list", token=admin_token)
    assert response.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in response.headers


@pytest.mark.parametrize("method", ["get", "delete"])
def test_non_post_methods_are_answered_not_left_hanging(mcp_client, admin_token, method):
    """No SSE stream and no session to end, so both get the spec's 405."""
    response = getattr(mcp_client, method)(
        MCP_URL, headers={"Accept": ACCEPT, "Authorization": f"Bearer {admin_token}"}
    )
    assert response.status_code == 405
    assert response.headers["Allow"] == "POST"
    assert response.headers["content-type"].startswith("application/problem+json")


# --------------------------------------------------------------------------- #
# Authentication
# --------------------------------------------------------------------------- #


def test_missing_bearer_is_rejected(mcp_client):
    response = rpc(mcp_client, "tools/list")
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/problem+json")
    # The challenge points at the RFC 9728 document, which is how claude.ai and
    # Claude Desktop discover the OAuth flow (see tests/test_oauth.py).
    from app.web.oauth import resource_metadata_url

    assert response.headers["WWW-Authenticate"] == (
        f'Bearer resource_metadata="{resource_metadata_url()}"'
    )
    assert "Admin -> API tokens" in response.json()["detail"]


@pytest.mark.parametrize("header", ["Bearer ", "Basic abc", "nonsense"])
def test_malformed_authorization_is_rejected(mcp_client, header):
    response = rpc(mcp_client, "tools/list", headers={"Authorization": header})
    assert response.status_code == 401


def test_invalid_token_is_rejected(mcp_client):
    response = rpc(mcp_client, "tools/list", token="not-a-real-token")
    assert response.status_code == 401
    assert "Invalid or expired API token." in response.json()["detail"]


def test_session_cookie_cannot_reach_mcp(mcp_client, db):
    """A logged-in browser session is not a substitute for an API token."""
    from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD

    login = mcp_client.post(
        "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    assert login.status_code == 200, login.text
    assert rpc(mcp_client, "tools/list").status_code == 401


# --------------------------------------------------------------------------- #
# Tool surface
# --------------------------------------------------------------------------- #


def test_tools_list_exposes_the_expected_tools(mcp_client, admin_token):
    assert set(tools(mcp_client, admin_token)) == EXPECTED_TOOLS


def test_every_tool_is_documented_and_annotated(mcp_client, admin_token):
    for name, tool in tools(mcp_client, admin_token).items():
        assert len(tool["description"]) > 120, f"{name}'s description is too thin to be useful"
        annotations = tool["annotations"]
        assert annotations["title"], f"{name} has no human-readable title"
        # Read-only vs. write is the distinction clients surface to users.
        assert annotations["readOnlyHint"] is (name not in WRITE_TOOLS), name
        # update_asset replaces the whole custom_fields object, so it can erase keys.
        assert annotations["destructiveHint"] is (name == "update_asset"), name


def test_tool_schemas_hide_the_injected_context(mcp_client, admin_token):
    """The per-request caller reaches tools out of band, never as an argument."""
    for name, tool in tools(mcp_client, admin_token).items():
        assert "ctx" not in tool["inputSchema"].get("properties", {}), name


def test_search_assets_schema_declares_documented_filters(mcp_client, admin_token):
    schema = tools(mcp_client, admin_token)["search_assets"]["inputSchema"]
    properties = schema["properties"]
    assert {
        "q",
        "status",
        "category_id",
        "assigned_to",
        "company_id",
        "location_id",
        "vendor_id",
        "condition",
        "source",
        "brand",
        "include_deleted",
        "sort",
        "page",
        "per_page",
    } <= set(properties)
    # No required arguments: browsing with no filters is valid.
    assert not schema.get("required")
    assert all(properties[key].get("description") for key in properties), properties
    # Enums come from app/constants.py, not from free text.
    assert properties["status"]["anyOf"][0]["enum"] == [
        "in_stock",
        "assigned",
        "in_repair",
        "retired",
        "disposed",
        "lost",
    ]
    assert properties["per_page"]["maximum"] == 200


def test_write_tools_require_their_key_arguments(mcp_client, admin_token):
    listed = tools(mcp_client, admin_token)
    required = {name: set(listed[name]["inputSchema"].get("required", [])) for name in WRITE_TOOLS}
    assert required["create_asset"] == {"name", "category_id"}
    assert required["assign_asset"] == {"asset_id", "person_id"}
    assert required["reassign_asset"] == {"asset_id", "person_id"}
    assert required["return_asset"] == {"asset_id"}
    assert required["update_asset"] == {"asset_id"}
    assert required["dismiss_stolen_report"] == {"asset_id"}


def test_update_asset_documents_custom_fields_replacement(mcp_client, admin_token):
    schema = tools(mcp_client, admin_token)["update_asset"]["inputSchema"]
    description = schema["properties"]["custom_fields"]["description"]
    assert "REPLACES" in description and "not merged" in description


# --------------------------------------------------------------------------- #
# Tools against the real app
# --------------------------------------------------------------------------- #


def test_check_connection_reports_the_calling_token(mcp_client, admin_token, viewer_token):
    admin = call_tool(mcp_client, "check_connection", token=admin_token)
    assert admin == {"kind": "token", "id": admin["id"], "label": "mcp-admin",
                     "role": "admin", "can_write": True}
    viewer = call_tool(mcp_client, "check_connection", token=viewer_token)
    assert viewer["role"] == "viewer" and viewer["can_write"] is False
    # The token itself never travels back out.
    assert admin_token not in json.dumps(admin)


def test_search_assets_returns_real_seeded_assets(mcp_client, admin_token):
    """End to end: MCP -> in-process API self-call -> database, as the caller's token."""
    mcp_client.headers.update({"Authorization": f"Bearer {admin_token}"})
    created = create_asset(mcp_client, name="MacBook Pro 14", serial_number="C02XK1", brand="Apple")
    create_asset(mcp_client, name="Dell Monitor U2723", brand="Dell")
    mcp_client.headers.pop("Authorization")

    payload = call_tool(mcp_client, "search_assets", {"q": "macbook"}, token=admin_token)
    assert payload["total"] == 1
    assert payload["count"] == 1
    assert payload["has_more"] is False
    assert "next_page" not in payload  # nulls are stripped from every response
    asset = payload["assets"][0]
    assert asset["id"] == created["id"]
    assert asset["asset_tag"] == created["asset_tag"]
    assert asset["serial_number"] == "C02XK1"
    # List results are trimmed to the summary columns and nulls are dropped.
    assert "cost" not in asset and "notes" not in asset

    both = call_tool(mcp_client, "search_assets", {}, token=admin_token)
    assert both["total"] == 2


def test_lookups_resolve_ids_for_the_other_tools(mcp_client, admin_token):
    payload = call_tool(mcp_client, "list_categories_and_lookups", token=admin_token)
    laptop = next(c for c in payload["categories"] if c["name"] == "Laptop")
    assert laptop["is_computer"] is True
    assert "created_at" not in laptop  # timestamps are dropped as noise
    assert {"locations", "vendors", "companies"} <= set(payload)


def test_assign_and_get_asset_with_history(mcp_client, admin_token):
    mcp_client.headers.update({"Authorization": f"Bearer {admin_token}"})
    asset = create_asset(mcp_client)
    person = create_person(mcp_client, full_name="Dana Ruiz", email="dana@example.com")
    mcp_client.headers.pop("Authorization")

    assigned = call_tool(
        mcp_client,
        "assign_asset",
        {"asset_id": asset["id"], "person_id": person["id"], "note": "onboarding"},
        token=admin_token,
    )
    assert assigned["status"] == "assigned"
    assert assigned["assignee_name"] == "Dana Ruiz"

    detail = call_tool(
        mcp_client,
        "get_asset",
        {"asset_id": asset["id"], "include_history": True},
        token=admin_token,
    )
    assert detail["assignments"][0]["person_name"] == "Dana Ruiz"
    assert "returned_at" not in detail["assignments"][0]
    # The audit trail attributes the change to the caller's own token.
    assert any(entry["actor"] == "token:mcp-admin" for entry in detail["audit"]), detail["audit"]

    returned = call_tool(mcp_client, "return_asset", {"asset_id": asset["id"]}, token=admin_token)
    assert returned["status"] == "in_stock"
    assert "assigned_to" not in returned


def test_create_and_update_asset_round_trip(mcp_client, admin_token):
    categories = call_tool(mcp_client, "list_categories_and_lookups", token=admin_token)
    laptop = next(c for c in categories["categories"] if c["name"] == "Laptop")

    created = call_tool(
        mcp_client,
        "create_asset",
        {"name": "ThinkPad X1", "category_id": laptop["id"], "brand": "Lenovo"},
        token=admin_token,
    )
    assert created["asset_tag"].startswith("AT-")
    assert created["status"] == "in_stock"

    updated = call_tool(
        mcp_client,
        "update_asset",
        {"asset_id": created["id"], "status": "in_repair"},
        token=admin_token,
    )
    assert updated["status"] == "in_repair"
    assert updated["name"] == "ThinkPad X1"  # untouched by the partial update


def test_dashboard_stats_come_from_the_app(mcp_client, admin_token):
    mcp_client.headers.update({"Authorization": f"Bearer {admin_token}"})
    create_asset(mcp_client)
    mcp_client.headers.pop("Authorization")
    payload = call_tool(mcp_client, "get_dashboard_stats", token=admin_token)
    assert payload["assets"]["total"] == 1
    assert payload["assets"]["in_stock"] == 1


def test_people_search_resolves_names_to_ids(mcp_client, admin_token):
    mcp_client.headers.update({"Authorization": f"Bearer {admin_token}"})
    person = create_person(mcp_client, full_name="Dana Ruiz", email="dana@example.com")
    mcp_client.headers.pop("Authorization")

    found = call_tool(mcp_client, "search_people", {"q": "dana"}, token=admin_token)
    assert found["total"] == 1
    assert found["people"][0]["id"] == person["id"]
    assert found["people"][0]["full_name"] == "Dana Ruiz"

    detail = call_tool(mcp_client, "get_person", {"person_id": person["id"]}, token=admin_token)
    assert detail["email"] == "dana@example.com"


def test_stolen_reports_are_listed_and_dismissed(mcp_client, admin_token):
    mcp_client.headers.update({"Authorization": f"Bearer {admin_token}"})
    asset = create_asset(mcp_client)
    mcp_client.headers.pop("Authorization")
    # Filed the way real reports are: anonymously, off the asset's public QR label.
    reported = mcp_client.post(
        f"/t/{asset['asset_tag']}/report", data={"reporter_name": "Finder"}
    )
    assert reported.status_code == 200, reported.text

    listed = call_tool(mcp_client, "list_stolen_reports", token=admin_token)
    assert listed["total"] == 1
    assert listed["reports"][0]["status"] == "open"

    assert call_tool(
        mcp_client, "dismiss_stolen_report", {"asset_id": asset["id"]}, token=admin_token
    ) == {"dismissed": True, "asset_id": asset["id"]}
    after = call_tool(mcp_client, "list_stolen_reports", token=admin_token)
    assert after["reports"][0]["status"] == "dismissed"


# --------------------------------------------------------------------------- #
# Role enforcement and error mapping
# --------------------------------------------------------------------------- #


def test_viewer_token_gets_a_read_only_connector(mcp_client, admin_token, viewer_token):
    mcp_client.headers.update({"Authorization": f"Bearer {admin_token}"})
    create_asset(mcp_client, name="MacBook Pro 14")
    mcp_client.headers.pop("Authorization")

    # Reads work...
    assert call_tool(mcp_client, "search_assets", token=viewer_token)["total"] == 1

    # ...writes come back as an actionable permission error, not a crash.
    message = call_tool_error(
        mcp_client, "create_asset", {"name": "X", "category_id": 1}, token=viewer_token
    )
    assert "Admin role required for this operation." in message
    assert "admin-role API token" in message
    assert "viewer-role" in message
    assert viewer_token not in message


def test_unknown_id_tells_the_model_how_to_re_resolve_it(mcp_client, admin_token):
    message = call_tool_error(mcp_client, "get_asset", {"asset_id": 999}, token=admin_token)
    assert "Asset 999 not found." in message
    assert "search_assets" in message


def test_assigning_a_held_asset_suggests_reassign(mcp_client, admin_token):
    mcp_client.headers.update({"Authorization": f"Bearer {admin_token}"})
    asset = create_asset(mcp_client)
    first = create_person(mcp_client, full_name="Dana Ruiz", email="dana@example.com")
    second = create_person(mcp_client, full_name="Sam Ito", email="sam@example.com")
    mcp_client.headers.pop("Authorization")

    call_tool(
        mcp_client,
        "assign_asset",
        {"asset_id": asset["id"], "person_id": first["id"]},
        token=admin_token,
    )
    message = call_tool_error(
        mcp_client,
        "assign_asset",
        {"asset_id": asset["id"], "person_id": second["id"]},
        token=admin_token,
    )
    assert "already has an open assignment" in message
    assert "reassign" in message


def test_invalid_payload_surfaces_the_api_validation_message(mcp_client, admin_token):
    message = call_tool_error(
        mcp_client, "create_asset", {"name": "X", "category_id": 9999}, token=admin_token
    )
    assert "rejected the request as invalid" in message
    assert "category_id: Category 9999 not found." in message


def test_update_without_any_field_is_rejected_before_the_api(mcp_client, admin_token):
    message = call_tool_error(mcp_client, "update_asset", {"asset_id": 1}, token=admin_token)
    assert "Nothing to update" in message


# --------------------------------------------------------------------------- #
# ALLOWED_HOSTS
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("allowed_hosts", "host"),
    [
        ("assets.example.com", "assets.example.com"),
        ("assets.example.com, other.example.com", "assets.example.com:8443"),
        ("*.example.com", "mcp.example.com"),
    ],
)
def test_works_with_allowed_hosts_configured(mcp_client_factory, admin_token, allowed_hosts, host):
    """The in-process self-calls re-enter through TrustedHostMiddleware, so the
    Host they use has to be one the operator allowed."""
    client = mcp_client_factory(allowed_hosts=allowed_hosts)
    response = rpc(
        client,
        "tools/call",
        {"name": "search_assets", "arguments": {}},
        token=admin_token,
        headers={"Host": host},
    )
    payload = result(response)
    assert payload["isError"] is False, payload
    assert json.loads(payload["content"][0]["text"])["total"] == 0


def test_disallowed_host_is_still_rejected(mcp_client_factory, admin_token):
    client = mcp_client_factory(allowed_hosts="assets.example.com")
    response = rpc(client, "tools/list", token=admin_token, headers={"Host": "evil.example.net"})
    assert response.status_code == 400

# --------------------------------------------------------------------------- #
# OAuth audience: accepted on /mcp's in-process calls only
# --------------------------------------------------------------------------- #

OAUTH_REDIRECT = "https://claude.example/callback"


def oauth_access_token(db, scope: str, user_role: str = "admin") -> str:
    """Mint a real OAuth access token through the service layer (synthetic user)."""
    from sqlalchemy import select

    user = db.scalar(select(User).where(User.role == user_role))
    if user is None:
        user = User(email=f"{user_role}@oauth.test", password_hash="x", role=user_role)
        db.add(user)
        db.commit()
    client = oauth_service.register_client(db, "Synthetic connector", [OAUTH_REDIRECT])
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    code = oauth_service.create_authorization_code(
        db, client, user, scope=scope, code_challenge=challenge, redirect_uri=OAUTH_REDIRECT
    )
    pair = oauth_service.exchange_code(
        db,
        code=code,
        client_id=client.client_id,
        redirect_uri=OAUTH_REDIRECT,
        code_verifier=verifier,
    )
    return pair.access_token


def bearer(token: str, **extra: str) -> dict:
    return {"Authorization": f"Bearer {token}", **extra}


def test_oauth_token_works_through_mcp_with_the_approvers_identity(mcp_client, db):
    token = oauth_access_token(db, "write")
    me = call_tool(mcp_client, "check_connection", token=token)
    assert me["kind"] == "user" and me["role"] == "admin" and me["can_write"] is True
    assert set(tools(mcp_client, token)) == EXPECTED_TOOLS


def test_oauth_write_is_attributed_to_the_user_in_the_audit_log(mcp_client, db):
    token = oauth_access_token(db, "write")
    category = call_tool(mcp_client, "list_categories_and_lookups", token=token)["categories"][0]
    created = call_tool(
        mcp_client, "create_asset", {"name": "Audited", "category_id": category["id"]}, token=token
    )
    entry = db.query(AuditLog).filter_by(entity_type="asset", entity_id=created["id"]).one()
    assert entry.actor == "user:admin@test.local"


def test_read_scoped_oauth_connector_cannot_write_or_read_reports(mcp_client, db):
    token = oauth_access_token(db, "read")
    assert call_tool(mcp_client, "check_connection", token=token)["role"] == "viewer"
    assert call_tool(mcp_client, "search_assets", token=token)["total"] == 0
    for name, arguments in (
        ("create_asset", {"name": "X", "category_id": 1}),
        ("list_stolen_reports", {}),
    ):
        assert "Admin role required" in call_tool_error(mcp_client, name, arguments, token=token)


def test_oauth_token_is_rejected_by_the_rest_api_directly(mcp_client, db):
    """The same token that drives /mcp must not open /api/v1 on its own."""
    token = oauth_access_token(db, "write")
    for path in ("/api/v1/auth/me", "/api/v1/assets", "/api/v1/people", "/api/v1/stats"):
        response = mcp_client.get(path, headers=bearer(token))
        assert response.status_code == 401, path
        assert response.headers["WWW-Authenticate"] == "Bearer"
    assert mcp_client.post(
        "/api/v1/assets", headers=bearer(token), json={"name": "X", "category_id": 1}
    ).status_code == 401


def test_no_client_supplied_header_can_unlock_oauth_on_rest(mcp_client, db):
    token = oauth_access_token(db, "write")
    spoofed = bearer(
        token,
        **{
            "X-Asset-Manager-Trusted": "1",
            "X-MCP-Internal": "true",
            "X-Forwarded-For": "127.0.0.1",
            "X-Forwarded-Host": "mcp.local",
            "Origin": "http://testserver",
            "Host": "mcp.local",
        },
    )
    assert mcp_client.get("/api/v1/auth/me", headers=spoofed).status_code == 401
    # Sent to /mcp, the header is ignored too: that path stays the only way in.
    assert call_tool(mcp_client, "check_connection", token=token)["kind"] == "user"


def test_api_token_and_session_access_to_rest_is_unchanged(mcp_client, admin_token, viewer_token):
    from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD

    admin = mcp_client.get("/api/v1/auth/me", headers=bearer(admin_token)).json()
    viewer = mcp_client.get("/api/v1/auth/me", headers=bearer(viewer_token)).json()
    assert (admin["kind"], admin["role"]) == ("token", "admin")
    assert (viewer["kind"], viewer["role"]) == ("token", "viewer")
    login = mcp_client.post(
        "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    assert login.status_code == 200, login.text
    assert mcp_client.get("/api/v1/auth/me").json()["role"] == "admin"


def test_revoked_oauth_token_stops_working_on_mcp(mcp_client, db):
    token = oauth_access_token(db, "write")
    assert rpc(mcp_client, "tools/list", token=token).status_code == 200
    assert oauth_service.revoke_token(db, token) is True
    assert rpc(mcp_client, "tools/list", token=token).status_code == 401


# --------------------------------------------------------------------------- #
# Origin validation
# --------------------------------------------------------------------------- #

PUBLIC_ORIGIN = "https://assets.example.com"


@pytest.fixture()
def public_client(mcp_client_factory) -> TestClient:
    return mcp_client_factory(base_url=PUBLIC_ORIGIN)


def test_absent_origin_is_accepted(public_client, admin_token):
    assert rpc(public_client, "tools/list", token=admin_token).status_code == 200


def test_trusted_origin_is_accepted(public_client, admin_token):
    response = rpc(public_client, "tools/list", token=admin_token, headers={"Origin": PUBLIC_ORIGIN})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example.net",
        "null",
        "",
        "http://assets.example.com",
        "https://assets.example.com:8443",
        "https://assets.example.com.evil.net",
        PUBLIC_ORIGIN + "/",
    ],
)
def test_untrusted_origin_is_refused_before_authentication(public_client, admin_token, origin):
    for token in (admin_token, None):  # a valid token must not outrank the Origin check
        response = rpc(public_client, "tools/list", token=token, headers={"Origin": origin})
        assert response.status_code == 403, (origin, response.text)
        assert response.headers["content-type"].startswith("application/problem+json")
        assert "WWW-Authenticate" not in response.headers


def test_untrusted_origin_is_refused_on_get_too(public_client):
    response = public_client.get(MCP_URL, headers={"Origin": "https://evil.example.net"})
    assert response.status_code == 403


def test_duplicate_origin_headers_are_refused(public_client, admin_token):
    response = public_client.post(
        MCP_URL,
        headers=[
            ("Authorization", f"Bearer {admin_token}"),
            ("Accept", ACCEPT),
            ("Origin", PUBLIC_ORIGIN),
            ("Origin", PUBLIC_ORIGIN),
        ],
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert response.status_code == 403


# --------------------------------------------------------------------------- #
# Tool contract vs. REST
# --------------------------------------------------------------------------- #


def string_branch(prop: dict) -> dict:
    """The string variant of a (possibly nullable) JSON-schema property."""
    for branch in prop.get("anyOf", [prop]):
        if branch.get("type") == "string":
            return branch
    raise AssertionError(prop)


@pytest.mark.parametrize(
    ("tool", "model"), [("create_asset", AssetCreate), ("update_asset", AssetUpdate)]
)
def test_write_tool_limits_match_the_rest_schemas(mcp_client, admin_token, tool, model):
    tool_props = tools(mcp_client, admin_token)[tool]["inputSchema"]["properties"]
    rest_props = model.model_json_schema()["properties"]
    for field in ("asset_tag", "serial_number", "brand", "model", "currency"):
        ours, theirs = string_branch(tool_props[field]), string_branch(rest_props[field])
        for keyword in ("minLength", "maxLength", "pattern"):
            if keyword == "minLength" and field == "currency":
                continue  # the pattern already pins three characters
            assert ours.get(keyword) == theirs.get(keyword), (tool, field, keyword)
    assert tool_props["cost"]["anyOf"][0]["maximum"] == rest_props["cost"]["anyOf"][0]["maximum"]


def test_create_asset_refuses_assigned_status_like_the_rest_api(mcp_client, admin_token):
    prop = tools(mcp_client, admin_token)["create_asset"]["inputSchema"]["properties"]["status"]
    assert "assigned" not in prop["enum"]
    rest = mcp_client.post(
        "/api/v1/assets",
        headers=bearer(admin_token),
        json={"name": "X", "category_id": 1, "status": "assigned"},
    )
    assert rest.status_code == 422


def test_search_description_matches_what_q_really_searches(mcp_client, admin_token):
    description = tools(mcp_client, admin_token)["search_assets"]["inputSchema"]["properties"]["q"][
        "description"
    ]
    for searched in ("asset tag", "name", "serial", "model", "hostname"):
        assert searched in description
    assert "does not search brand" in description
    # ...and REST agrees: q ignores brand, the brand filter finds it.
    mcp_client.headers.update(bearer(admin_token))
    create_asset(mcp_client, name="Thing", brand="Zebra")
    mcp_client.headers.pop("Authorization")
    assert call_tool(mcp_client, "search_assets", {"q": "Zebra"}, token=admin_token)["total"] == 0
    assert call_tool(mcp_client, "search_assets", {"brand": "zebr"}, token=admin_token)["total"] == 1


def test_documented_sort_values_are_exactly_the_supported_ones(mcp_client, admin_token):
    properties = tools(mcp_client, admin_token)["search_assets"]["inputSchema"]["properties"]
    description = properties["sort"]["description"]
    for field in SORTABLE_COLUMNS:
        assert f"'{field}'" in description
        for sort in (field, f"-{field}"):
            assert call_tool(mcp_client, "search_assets", {"sort": sort}, token=admin_token)
    for unsupported in ("end_of_life_date", "cost"):
        assert unsupported not in description
        message = call_tool_error(
            mcp_client, "search_assets", {"sort": f"-{unsupported}"}, token=admin_token
        )
        assert "Unsupported sort field" in message


def test_stolen_report_tools_document_and_enforce_admin_only(mcp_client, admin_token, viewer_token):
    listed = tools(mcp_client, admin_token)
    assert "admin" in listed["list_stolen_reports"]["description"].lower()
    assert "admin" in listed["dismiss_stolen_report"]["description"].lower()
    assert call_tool(mcp_client, "list_stolen_reports", token=admin_token)["total"] == 0
    assert "Admin role required" in call_tool_error(
        mcp_client, "list_stolen_reports", {}, token=viewer_token
    )
    assert mcp_client.get("/api/v1/reports", headers=bearer(viewer_token)).status_code == 403


def test_custom_fields_replacement_is_flagged_destructive(mcp_client, admin_token):
    update = tools(mcp_client, admin_token)["update_asset"]
    assert update["annotations"]["destructiveHint"] is True
    assert "DESTRUCTIVE" in update["inputSchema"]["properties"]["custom_fields"]["description"]
    mcp_client.headers.update(bearer(admin_token))
    asset = create_asset(mcp_client, custom_fields={"keep": 1, "drop": 2})
    mcp_client.headers.pop("Authorization")
    updated = call_tool(
        mcp_client,
        "update_asset",
        {"asset_id": asset["id"], "custom_fields": {"keep": 1}},
        token=admin_token,
    )
    assert updated["custom_fields"] == {"keep": 1}
