"""Deployment and connector wire contracts, entirely in-process."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import main
from app.config import Settings
from app.models import User
from app.services import auth, oauth
from app.services.auth import create_api_token
from app.version import app_version
from app.web import oauth as oauth_web
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD
from tests.test_mcp_server import (
    ACCEPT,
    EXPECTED_TOOLS,
    call_tool,
    mcp_client_factory,  # noqa: F401 - registered here as a pytest fixture
    result,
    rpc,
)
from tests.test_oauth import authorize_params, pkce, query_of

PUBLIC_ORIGIN = "https://assets.example.com"
RESOURCE_URL = f"{PUBLIC_ORIGIN}/mcp"
RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"
AUTH_SERVER_PATH = "/.well-known/oauth-authorization-server"
CALLBACK = "https://connector.example/oauth/callback"
PROTOCOL_VERSION = "2025-06-18"
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "synthetic-connector", "version": "1.0"},
    },
}


@pytest.fixture()
def public_mcp_client(monkeypatch, mcp_client_factory):  # noqa: F811
    # The factory sets main.get_settings, but these modules import it directly.
    monkeypatch.setattr(auth, "get_settings", lambda: main.get_settings())
    monkeypatch.setattr(oauth_web, "get_settings", lambda: main.get_settings())
    monkeypatch.setattr(oauth, "get_settings", lambda: main.get_settings(), raising=False)
    client = mcp_client_factory(
        _env_file=None,
        environment="test",
        base_url=PUBLIC_ORIGIN,
        allowed_hosts="assets.example.com",
    )
    client.base_url = PUBLIC_ORIGIN
    client.follow_redirects = False
    return client


def test_default_deployment_keeps_mcp_and_discovery_off(monkeypatch):
    for key in ("MCP_ENABLED", "BASE_URL", "ALLOWED_HOSTS"):
        monkeypatch.delenv(key, raising=False)
    settings = Settings(_env_file=None, environment="test")
    monkeypatch.setattr(main, "get_settings", lambda: settings)

    with TestClient(main.create_app(), base_url=PUBLIC_ORIGIN, follow_redirects=False) as client:
        for path in ("/mcp", "/mcp/"):
            response = client.post(path, json=INITIALIZE, headers={"Accept": ACCEPT})
            assert response.status_code == 404, path
            assert response.headers["content-type"].startswith("text/html"), path
        for path in (
            "/mcp",
            RESOURCE_METADATA_PATH + "/mcp",
            RESOURCE_METADATA_PATH,
            AUTH_SERVER_PATH,
        ):
            response = client.get(path, headers={"Accept": ACCEPT})
            assert response.status_code == 404, path
            assert response.headers["content-type"].startswith("text/html"), path


def _resource_metadata_url(client):
    response = client.post("/mcp", json=INITIALIZE, headers={"Accept": ACCEPT})
    assert response.status_code == 401, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    challenge = response.headers["www-authenticate"]
    assert challenge == f'Bearer resource_metadata="{PUBLIC_ORIGIN}{RESOURCE_METADATA_PATH}"'
    return challenge.split('"')[1]


def _metadata(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    return response.json()


def test_public_deployment_mcp_contract(public_mcp_client):
    client = public_mcp_client
    advertised = _resource_metadata_url(client)

    get = client.get("/mcp", headers={"Accept": ACCEPT})
    assert get.status_code == 405, get.text
    assert get.headers["allow"] == "POST"
    assert get.headers["content-type"].startswith("application/problem+json")

    slash = client.post("/mcp/", json=INITIALIZE, headers={"Accept": ACCEPT})
    assert slash.status_code == 307, slash.text
    assert slash.headers["location"] == RESOURCE_URL

    resource = _metadata(client, advertised)
    assert resource["resource"] == RESOURCE_URL
    assert resource["authorization_servers"] == [PUBLIC_ORIGIN]
    assert _metadata(client, RESOURCE_METADATA_PATH + "/mcp") == resource

    server = _metadata(client, AUTH_SERVER_PATH)
    assert server["issuer"] == PUBLIC_ORIGIN
    assert server["authorization_endpoint"] == f"{PUBLIC_ORIGIN}/oauth/authorize"
    assert server["token_endpoint"] == f"{PUBLIC_ORIGIN}/oauth/token"
    assert server["registration_endpoint"] == f"{PUBLIC_ORIGIN}/oauth/register"
    assert server["revocation_endpoint"] == f"{PUBLIC_ORIGIN}/oauth/revoke"


def _run_mcp_lifecycle(client, token):
    response = client.post(
        "/mcp", json=INITIALIZE, headers={"Accept": ACCEPT, "Authorization": f"Bearer {token}"}
    )
    initialized = result(response)
    assert response.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in response.headers
    assert initialized["protocolVersion"] == PROTOCOL_VERSION
    assert initialized["serverInfo"]["name"] == "asset_manager_mcp"
    assert initialized["serverInfo"]["version"] == app_version()
    assert "tools" in initialized["capabilities"]

    client.headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
    notified = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Accept": ACCEPT, "Authorization": f"Bearer {token}"},
    )
    assert notified.request.headers["mcp-protocol-version"] == PROTOCOL_VERSION
    assert notified.status_code == 202, notified.text
    assert notified.content == b""
    assert "mcp-session-id" not in notified.headers

    response = rpc(client, "tools/list", token=token)
    assert response.request.headers["mcp-protocol-version"] == PROTOCOL_VERSION
    tools = result(response)["tools"]
    assert response.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in response.headers
    assert len(tools) == 14
    assert {tool["name"] for tool in tools} == EXPECTED_TOOLS
    return call_tool(client, "check_connection", token=token)


def test_oauth_connector_completes_authenticated_mcp_lifecycle(public_mcp_client, db):
    client = public_mcp_client
    resource = _metadata(client, _resource_metadata_url(client))
    (issuer,) = resource["authorization_servers"]
    assert issuer == PUBLIC_ORIGIN
    server = _metadata(client, issuer + AUTH_SERVER_PATH)
    assert "S256" in server["code_challenge_methods_supported"]

    registration = client.post(
        server["registration_endpoint"],
        json={"client_name": "Synthetic Connector", "redirect_uris": [CALLBACK]},
    )
    assert registration.status_code == 201, registration.text
    registered = registration.json()
    assert registered["redirect_uris"] == [CALLBACK]
    assert registered["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in registered

    verifier, challenge = pkce()
    params = authorize_params(
        registered["client_id"],
        challenge,
        redirect_uri=CALLBACK,
        scope="write",
        resource=resource["resource"],
    )
    anonymous = client.get(server["authorization_endpoint"], params=params)
    assert anonymous.status_code == 303, anonymous.text
    login_url = anonymous.headers["location"]
    assert urlsplit(login_url).path == "/login"
    (resume,) = query_of(login_url)["next"]
    assert resume == anonymous.request.url.raw_path.decode()
    assert client.get(login_url).status_code == 200

    signed_in = client.post(
        "/login", data={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "next": resume}
    )
    assert signed_in.status_code == 303, signed_in.text
    assert signed_in.headers["location"] == resume
    consent = client.get(resume)
    assert consent.status_code == 200, consent.text
    assert "Synthetic Connector wants access to Asset Manager" in consent.text
    assert ADMIN_EMAIL in consent.text

    # Explicitly choose write; a write request does not imply write consent.
    form = {**params, "scope": "write", "decision": "approve"}
    del form["response_type"]
    approved = client.post(server["authorization_endpoint"], data=form)
    assert approved.status_code == 302, approved.text
    redirect = approved.headers["location"]
    assert urlsplit(redirect)._replace(query="").geturl() == CALLBACK
    returned = query_of(redirect)
    assert returned["state"] == [params["state"]]
    (code,) = returned["code"]

    # The back-channel client does not share the browser's login session.
    client.cookies.clear()
    exchange = client.post(
        server["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "client_id": registered["client_id"],
            "redirect_uri": CALLBACK,
            "code": code,
            "code_verifier": verifier,
            "resource": resource["resource"],
        },
    )
    assert exchange.status_code == 200, exchange.text
    tokens = exchange.json()
    assert tokens["token_type"] == "Bearer"
    assert tokens["scope"] == "write"
    assert tokens["access_token"] and tokens["refresh_token"]
    assert _run_mcp_lifecycle(client, tokens["access_token"]) == {
        "kind": "user",
        "id": db.scalar(select(User.id).where(User.email == ADMIN_EMAIL)),
        "label": ADMIN_EMAIL,
        "role": "admin",
        "can_write": True,
    }


def test_static_api_token_completes_mcp_lifecycle(public_mcp_client, db):
    token, plaintext = create_api_token(db, "synthetic-viewer", "viewer", None)
    db.commit()
    assert _run_mcp_lifecycle(public_mcp_client, plaintext) == {
        "kind": "token",
        "id": token.id,
        "label": "synthetic-viewer",
        "role": "viewer",
        "can_write": False,
    }
