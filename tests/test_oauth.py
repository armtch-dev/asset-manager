"""Tests for the OAuth 2.1 authorization server behind the /mcp connector.

The whole feature is gated on ``MCP_ENABLED``, so these tests build their own app
exactly like ``tests/test_mcp_server.py`` does — the shared ``client`` fixture's
app has neither /mcp nor /oauth.

The centrepiece is ``test_full_authorization_code_flow``, which scripts the
sequence a real claude.ai custom connector walks: 401 -> discovery -> dynamic
registration -> browser authorization (via the app's own login) -> consent ->
code -> PKCE token exchange -> an authenticated ``tools/list`` on /mcp. The rest
of the file picks at the edges that flow does not exercise: PKCE mismatch, code
replay and expiry, refresh rotation and reuse detection, revocation, scope
narrowing, and the admin screen that revokes a grant.
"""

import base64
import hashlib
import json
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import main
from app.config import Settings
from app.db import get_db
from app.models import OAuthCode, OAuthToken, utcnow
from app.services import oauth as oauth_service
from app.services.auth import create_api_token
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD

pytest.importorskip("mcp", reason="the MCP SDK ships in requirements.txt")

#: Every absolute URL the authorization server publishes is built from BASE_URL,
#: so read it from the settings the app itself will use rather than hardcoding it.
BASE_URL = Settings().base_url.rstrip("/")
REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"
MCP_ACCEPT = "application/json, text/event-stream"


# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #


@pytest.fixture()
def oauth_client(monkeypatch, engine, db) -> TestClient:
    """A TestClient for an app with MCP (and therefore OAuth) enabled."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_get_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    settings = Settings(mcp_enabled=True)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()
    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client


def pkce() -> tuple[str, str]:
    """(verifier, S256 challenge) exactly as a client would compute them."""
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def register(client: TestClient, name: str = "Claude", uris: list[str] | None = None) -> dict:
    response = client.post(
        "/oauth/register",
        json={"client_name": name, "redirect_uris": uris or [REDIRECT_URI]},
    )
    assert response.status_code == 201, response.text
    return response.json()


def login(client: TestClient) -> None:
    response = client.post(
        "/login", data={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, follow_redirects=False
    )
    assert response.status_code == 303, response.text


def authorize_params(client_id: str, challenge: str, **overrides) -> dict:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": "write",
        "state": "opaque-state-123",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    params.update(overrides)
    return params


def approve(client: TestClient, params: dict) -> str:
    """Post the consent form and return the ``code`` from the redirect."""
    response = client.post(
        "/oauth/authorize",
        data={**{k: v for k, v in params.items() if k != "response_type"}, "decision": "approve"},
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    return query_of(response.headers["location"])["code"][0]


def query_of(location: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(location).query)


def exchange(client: TestClient, code: str, verifier: str, client_id: str, **overrides):
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    body.update(overrides)
    return client.post("/oauth/token", data=body)


def grant_tokens(client: TestClient, scope: str = "write") -> dict:
    """Run the whole flow start to finish and return the token response body."""
    registration = register(client)
    verifier, challenge = pkce()
    login(client)
    params = authorize_params(registration["client_id"], challenge, scope=scope)
    assert client.get("/oauth/authorize", params=params).status_code == 200
    code = approve(client, params)
    response = exchange(client, code, verifier, registration["client_id"])
    assert response.status_code == 200, response.text
    return response.json()


def mcp_rpc(client: TestClient, method: str, token: str | None = None, params: dict | None = None):
    headers = {"Accept": MCP_ACCEPT, "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


# --------------------------------------------------------------------------- #
# Discovery documents
# --------------------------------------------------------------------------- #


def test_oauth_is_absent_unless_mcp_is_enabled(client):
    """OAuth exists only to authorize /mcp, so it lives and dies with it."""
    assert client.get("/.well-known/oauth-protected-resource").status_code == 404
    assert client.get("/.well-known/oauth-authorization-server").status_code == 404
    assert client.post("/oauth/register", json={}).status_code == 404


def test_protected_resource_metadata(oauth_client):
    response = oauth_client.get("/.well-known/oauth-protected-resource")
    assert response.status_code == 200
    body = response.json()
    assert body["resource"] == f"{BASE_URL}/mcp"
    assert body["authorization_servers"] == [BASE_URL]
    assert body["scopes_supported"] == ["read", "write"]
    assert body["bearer_methods_supported"] == ["header"]
    assert response.headers["cache-control"] == "no-store"


def test_protected_resource_metadata_is_also_served_at_the_path_inserted_url(oauth_client):
    """RFC 9728 §3.1: resource https://host/mcp -> /.well-known/...-resource/mcp."""
    plain = oauth_client.get("/.well-known/oauth-protected-resource").json()
    suffixed = oauth_client.get("/.well-known/oauth-protected-resource/mcp")
    assert suffixed.status_code == 200
    assert suffixed.json() == plain


def test_authorization_server_metadata(oauth_client):
    body = oauth_client.get("/.well-known/oauth-authorization-server").json()
    assert body == {
        "issuer": BASE_URL,
        "authorization_endpoint": f"{BASE_URL}/oauth/authorize",
        "token_endpoint": f"{BASE_URL}/oauth/token",
        "registration_endpoint": f"{BASE_URL}/oauth/register",
        "revocation_endpoint": f"{BASE_URL}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["read", "write"],
    }


def test_unauthenticated_mcp_points_at_the_metadata_document(oauth_client):
    """The 401 header is the only breadcrumb a client gets; it must resolve."""
    response = mcp_rpc(oauth_client, "tools/list")
    assert response.status_code == 401
    challenge = response.headers["WWW-Authenticate"]
    assert challenge.startswith("Bearer resource_metadata=")
    url = challenge.split('"')[1]
    assert url == f"{BASE_URL}/.well-known/oauth-protected-resource"
    assert oauth_client.get(urlsplit(url).path).status_code == 200


# --------------------------------------------------------------------------- #
# Dynamic client registration
# --------------------------------------------------------------------------- #


def test_registration_returns_a_public_client(oauth_client):
    body = register(oauth_client)
    assert body["client_id"]
    assert "client_secret" not in body  # public client: PKCE stands in for a secret
    assert body["client_name"] == "Claude"
    assert body["redirect_uris"] == [REDIRECT_URI]
    assert body["token_endpoint_auth_method"] == "none"
    assert body["grant_types"] == ["authorization_code", "refresh_token"]


def test_registration_dedupes_identical_clients(oauth_client):
    """Claude re-registers on every reconnect; that must not grow a row each time."""
    first = register(oauth_client)
    again = register(oauth_client)
    assert again["client_id"] == first["client_id"]

    different = register(oauth_client, uris=["https://claude.ai/other"])
    assert different["client_id"] != first["client_id"]


@pytest.mark.parametrize(
    "uri",
    [
        "http://evil.example.com/cb",  # plaintext off-loopback
        "ftp://example.com/cb",
        "not-a-uri",
        "https://",  # no host
        "https://app.example:bad/callback",
        "https://[invalid/callback",
        "https://name@app.example/callback",
        "https://app.example/callback#fragment",
    ],
)
def test_registration_rejects_unsafe_redirect_uris(oauth_client, uri):
    response = oauth_client.post(
        "/oauth/register", json={"client_name": "Sketchy", "redirect_uris": [uri]}
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(
    "uri",
    ["http://localhost:5173/callback", "http://127.0.0.1:1410/oauth/callback",
     "https://claude.ai/api/mcp/auth_callback"],
)
def test_registration_accepts_https_and_loopback(oauth_client, uri):
    assert register(oauth_client, name=f"c-{uri}", uris=[uri])["redirect_uris"] == [uri]


def test_registration_requires_redirect_uris(oauth_client):
    response = oauth_client.post("/oauth/register", json={"client_name": "Nope"})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


# --------------------------------------------------------------------------- #
# The full flow, as a Claude connector performs it
# --------------------------------------------------------------------------- #


def test_full_authorization_code_flow(oauth_client, db):
    # 1. No credentials -> the 401 that starts discovery.
    assert mcp_rpc(oauth_client, "tools/list").status_code == 401

    # 2-3. Discovery.
    resource = oauth_client.get("/.well-known/oauth-protected-resource").json()
    metadata = oauth_client.get("/.well-known/oauth-authorization-server").json()
    assert resource["authorization_servers"] == [metadata["issuer"]]

    # 4. Dynamic registration.
    registration = register(oauth_client)
    client_id = registration["client_id"]
    verifier, challenge = pkce()
    params = authorize_params(client_id, challenge)

    # 5a. Anonymous browser hits /oauth/authorize -> bounced to the app's login,
    #     carrying the authorization request as ?next=.
    anonymous = oauth_client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert anonymous.status_code == 303
    location = anonymous.headers["location"]
    assert location.startswith("/login?next=")
    resume = query_of(location)["next"][0]
    assert resume.startswith("/oauth/authorize?")

    # 5b. Signing in with ?next= lands back on the authorization request.
    form = oauth_client.get(f"/login?next={resume}")
    assert form.status_code == 200
    assert 'name="next"' in form.text

    signed_in = oauth_client.post(
        "/login",
        data={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "next": resume},
        follow_redirects=False,
    )
    assert signed_in.status_code == 303
    assert signed_in.headers["location"] == resume

    # 5c. The consent page names the app, the access it wants and who is signed in.
    consent = oauth_client.get(resume)
    assert consent.status_code == 200
    assert "Claude wants access to Asset Manager" in consent.text
    assert "Read and write access" in consent.text
    assert ADMIN_EMAIL in consent.text
    assert 'dir="ltr">claude.ai</strong>' in consent.text
    assert 'value="read"' in consent.text and ' checked' in consent.text
    assert 'value="approve"' in consent.text and 'value="deny"' in consent.text

    # 5d. Approving redirects back to the client with code + the verbatim state.
    approved = oauth_client.post(
        "/oauth/authorize",
        data={
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "scope": "write",
            "state": "opaque-state-123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert approved.status_code == 302
    redirect = approved.headers["location"]
    assert redirect.startswith(REDIRECT_URI)
    returned = query_of(redirect)
    assert returned["state"] == ["opaque-state-123"]
    code = returned["code"][0]

    # 6. Token exchange with the PKCE verifier.
    token_response = exchange(oauth_client, code, verifier, client_id)
    assert token_response.status_code == 200, token_response.text
    assert token_response.headers["cache-control"] == "no-store"
    tokens = token_response.json()
    assert tokens["token_type"] == "Bearer"
    assert tokens["expires_in"] == 3600
    assert tokens["scope"] == "write"
    assert tokens["access_token"] and tokens["refresh_token"]

    # Nothing is stored in the clear.
    assert db.scalar(
        select(OAuthToken).where(OAuthToken.access_token_hash == tokens["access_token"])
    ) is None

    # 7. The access token authenticates /mcp like an API token does.
    listed = mcp_rpc(oauth_client, "tools/list", token=tokens["access_token"])
    assert listed.status_code == 200, listed.text
    assert "search_assets" in {tool["name"] for tool in listed.json()["result"]["tools"]}

    # ...and the connector reports the human who approved it, with their role.
    result = mcp_rpc(oauth_client, "tools/call", tokens["access_token"],
                     {"name": "check_connection", "arguments": {}}).json()["result"]
    me = json.loads(result["content"][0]["text"])
    assert me["label"] == ADMIN_EMAIL and me["role"] == "admin" and me["can_write"]
    for path in ("/api/v1/auth/me", "/api/v1/tokens"):
        response = oauth_client.get(path, headers={"Authorization": f"Bearer {tokens['access_token']}"})
        assert response.status_code == 401


def test_authorization_grant_is_audited(oauth_client, db):
    grant_tokens(oauth_client)
    entries = oauth_client.get("/api/v1/auth/me")  # keep the session alive for the admin page
    assert entries.status_code == 200
    page = oauth_client.get("/admin?tab=audit&entity_type=oauth_grant")
    assert page.status_code == 200
    assert "Claude" in page.text


# --------------------------------------------------------------------------- #
# Authorization-endpoint validation
# --------------------------------------------------------------------------- #


def test_unknown_client_is_not_redirected_anywhere(oauth_client):
    """An open redirector is exactly what an unvalidated client_id would create."""
    login(oauth_client)
    _, challenge = pkce()
    response = oauth_client.get(
        "/oauth/authorize",
        params=authorize_params("does-not-exist", challenge),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "location" not in response.headers


def test_mismatched_redirect_uri_is_not_redirected_anywhere(oauth_client):
    registration = register(oauth_client)
    login(oauth_client)
    _, challenge = pkce()
    response = oauth_client.get(
        "/oauth/authorize",
        params=authorize_params(
            registration["client_id"], challenge, redirect_uri="https://evil.example/cb"
        ),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "location" not in response.headers


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"code_challenge": ""}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
    ],
)
def test_bad_authorization_params_redirect_with_an_error(oauth_client, overrides, error):
    registration = register(oauth_client)
    login(oauth_client)
    _, challenge = pkce()
    response = oauth_client.get(
        "/oauth/authorize",
        params=authorize_params(registration["client_id"], challenge, **overrides),
        follow_redirects=False,
    )
    assert response.status_code == 302
    returned = query_of(response.headers["location"])
    assert returned["error"] == [error]
    assert returned["state"] == ["opaque-state-123"]  # state rides along even on errors


def test_denying_consent_reports_access_denied(oauth_client):
    registration = register(oauth_client)
    login(oauth_client)
    _, challenge = pkce()
    params = authorize_params(registration["client_id"], challenge)
    response = oauth_client.post(
        "/oauth/authorize",
        data={**{k: v for k, v in params.items() if k != "response_type"}, "decision": "deny"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    returned = query_of(response.headers["location"])
    assert returned["error"] == ["access_denied"]
    assert returned["state"] == ["opaque-state-123"]
    assert "code" not in returned


# --------------------------------------------------------------------------- #
# Token endpoint: PKCE, single use, expiry
# --------------------------------------------------------------------------- #


def test_wrong_pkce_verifier_is_rejected(oauth_client):
    registration = register(oauth_client)
    _, challenge = pkce()
    login(oauth_client)
    code = approve(oauth_client, authorize_params(registration["client_id"], challenge))

    response = exchange(oauth_client, code, "a-different-verifier", registration["client_id"])
    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "invalid_grant"
    assert "PKCE" in body["error_description"]
    # The OAuth error shape, not the app's problem+json.
    assert response.headers["content-type"].startswith("application/json")


def test_authorization_code_is_single_use(oauth_client):
    registration = register(oauth_client)
    verifier, challenge = pkce()
    login(oauth_client)
    code = approve(oauth_client, authorize_params(registration["client_id"], challenge))

    assert exchange(oauth_client, code, verifier, registration["client_id"]).status_code == 200
    replay = exchange(oauth_client, code, verifier, registration["client_id"])
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert "already been used" in replay.json()["error_description"]


def test_expired_authorization_code_is_rejected(oauth_client, db):
    registration = register(oauth_client)
    verifier, challenge = pkce()
    login(oauth_client)
    code = approve(oauth_client, authorize_params(registration["client_id"], challenge))

    row = db.scalars(select(OAuthCode)).one()
    row.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()

    response = exchange(oauth_client, code, verifier, registration["client_id"])
    assert response.status_code == 400
    assert "expired" in response.json()["error_description"]


def test_redirect_uri_must_match_at_the_token_endpoint(oauth_client):
    registration = register(oauth_client)
    verifier, challenge = pkce()
    login(oauth_client)
    code = approve(oauth_client, authorize_params(registration["client_id"], challenge))

    response = exchange(
        oauth_client, code, verifier, registration["client_id"],
        redirect_uri="https://claude.ai/api/mcp/auth_callback/x",
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_unknown_client_at_the_token_endpoint_is_invalid_client(oauth_client):
    registration = register(oauth_client)
    verifier, challenge = pkce()
    login(oauth_client)
    code = approve(oauth_client, authorize_params(registration["client_id"], challenge))

    response = exchange(oauth_client, code, verifier, "nope")
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"


def test_unsupported_grant_type(oauth_client):
    response = oauth_client.post("/oauth/token", data={"grant_type": "password"})
    assert response.status_code == 400
    assert response.json()["error"] == "unsupported_grant_type"


# --------------------------------------------------------------------------- #
# Refresh rotation and theft mitigation
# --------------------------------------------------------------------------- #


def test_refresh_rotates_the_token_pair(oauth_client):
    tokens = grant_tokens(oauth_client)
    response = oauth_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
    )
    assert response.status_code == 200, response.text
    rotated = response.json()
    assert rotated["refresh_token"] != tokens["refresh_token"]
    assert rotated["access_token"] != tokens["access_token"]
    assert rotated["scope"] == "write"
    # The new access token works; the rotated-away one no longer does.
    assert mcp_rpc(oauth_client, "tools/list", token=rotated["access_token"]).status_code == 200
    assert mcp_rpc(oauth_client, "tools/list", token=tokens["access_token"]).status_code == 401


def test_replaying_a_rotated_refresh_token_revokes_the_whole_grant(oauth_client):
    """Standard theft mitigation: a replayed refresh token kills the grant."""
    tokens = grant_tokens(oauth_client)
    rotated = oauth_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
    ).json()

    replay = oauth_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
    )
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert "revoked" in replay.json()["error_description"]

    # The honest client's freshly-rotated pair is gone too — that is the point.
    assert mcp_rpc(oauth_client, "tools/list", token=rotated["access_token"]).status_code == 401
    reuse = oauth_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": rotated["refresh_token"]},
    )
    assert reuse.status_code == 400


def test_unknown_refresh_token_is_rejected(oauth_client):
    response = oauth_client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": "nope"}
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_expired_refresh_token_is_rejected(oauth_client, db):
    tokens = grant_tokens(oauth_client)
    row = db.scalars(select(OAuthToken)).one()
    row.refresh_expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    response = oauth_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
    )
    assert response.status_code == 400
    assert "expired" in response.json()["error_description"]


# --------------------------------------------------------------------------- #
# Access-token lifetime and revocation
# --------------------------------------------------------------------------- #


def test_expired_access_token_gets_the_discovery_challenge_again(oauth_client, db):
    tokens = grant_tokens(oauth_client)
    row = db.scalars(select(OAuthToken)).one()
    row.access_expires_at = utcnow() - timedelta(seconds=1)
    db.commit()

    response = mcp_rpc(oauth_client, "tools/list", token=tokens["access_token"])
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == (
        f'Bearer resource_metadata="{BASE_URL}/.well-known/oauth-protected-resource"'
    )
    # The refresh token still works, which is how the client recovers.
    assert oauth_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
    ).status_code == 200


@pytest.mark.parametrize("which", ["access_token", "refresh_token"])
def test_revocation_endpoint_accepts_either_token(oauth_client, which):
    tokens = grant_tokens(oauth_client)
    response = oauth_client.post("/oauth/revoke", data={"token": tokens[which]})
    assert response.status_code == 200
    assert mcp_rpc(oauth_client, "tools/list", token=tokens["access_token"]).status_code == 401


def test_revocation_of_an_unknown_token_is_still_200(oauth_client):
    """RFC 7009: never reveal whether a token existed."""
    assert oauth_client.post("/oauth/revoke", data={"token": "never-issued"}).status_code == 200


def test_access_token_records_last_used(oauth_client, db):
    tokens = grant_tokens(oauth_client)
    assert db.scalars(select(OAuthToken)).one().last_used_at is None
    mcp_rpc(oauth_client, "tools/list", token=tokens["access_token"])
    db.expire_all()
    assert db.scalars(select(OAuthToken)).one().last_used_at is not None


# --------------------------------------------------------------------------- #
# Scopes
# --------------------------------------------------------------------------- #


def test_read_scope_grant_is_a_read_only_connector(oauth_client):
    tokens = grant_tokens(oauth_client, scope="read")
    assert tokens["scope"] == "read"

    # Reads work even though the approving user is an admin...
    listed = mcp_rpc(
        oauth_client, "tools/call", token=tokens["access_token"],
        params={"name": "search_assets", "arguments": {}},
    )
    assert listed.status_code == 200
    assert listed.json()["result"]["isError"] is False

    # ...and writes come back as a readable permission error, not a crash.
    written = mcp_rpc(
        oauth_client, "tools/call", token=tokens["access_token"],
        params={"name": "create_asset", "arguments": {"name": "X", "category_id": 1}},
    )
    assert written.status_code == 200
    payload = written.json()["result"]
    assert payload["isError"] is True
    message = payload["content"][0]["text"]
    assert "Admin role required for this operation." in message
    assert "read-only" in message


def test_read_scope_consent_page_says_read_only(oauth_client):
    registration = register(oauth_client)
    login(oauth_client)
    _, challenge = pkce()
    page = oauth_client.get(
        "/oauth/authorize",
        params=authorize_params(registration["client_id"], challenge, scope="read"),
    )
    assert "Read-only access" in page.text
    assert "Read and write access" not in page.text


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(None, "read"), ("", "read"), ("read", "read"), ("read write", "write"),
     ("read offline_access", "read")],
)
def test_scope_normalization(requested, expected):
    """Unknown scope words are ignored rather than failing the authorization."""
    assert oauth_service.normalize_scope(requested) == expected


@pytest.mark.parametrize(("overrides", "error"), [
    ({"scope": "unknown"}, "invalid_scope"),
    ({"resource": "https://other.example/mcp"}, "invalid_target"),
    ({"resource": ["https://other.example/mcp", f"{BASE_URL}/mcp"]}, "invalid_target"),
])
def test_consent_rejects_invalid_target_or_scope(oauth_client, overrides, error):
    login(oauth_client)
    params = authorize_params(register(oauth_client)["client_id"], pkce()[1], **overrides)
    for response in (
        oauth_client.get("/oauth/authorize", params=params, follow_redirects=False),
        oauth_client.post("/oauth/authorize", data={**params, "decision": "approve"}, follow_redirects=False),
    ):
        assert query_of(response.headers["location"])["error"] == [error]


def test_resource_binding_and_refresh_cannot_widen_access(oauth_client, monkeypatch):
    login(oauth_client)
    client_id = register(oauth_client)["client_id"]
    verifier, challenge = pkce()
    url = f"{BASE_URL}/mcp"
    wrong = "https://other.example/mcp"
    params = authorize_params(client_id, challenge, resource=url, scope="write")
    assert oauth_client.get("/oauth/authorize", params=params).is_success
    code = approve(oauth_client, {**params, "scope": "read"})
    assert exchange(oauth_client, code, verifier, client_id, resource=wrong).json()["error"] == "invalid_target"
    pair = exchange(oauth_client, code, verifier, client_id, resource=url).json()
    assert pair["scope"] == "read"
    data = {"grant_type": "refresh_token", "refresh_token": pair["refresh_token"]}
    for extra, error in [({"resource": wrong}, "invalid_target"), ({"scope": "write"}, "invalid_scope")]:
        assert oauth_client.post("/oauth/token", data={**data, **extra}).json()["error"] == error
    monkeypatch.setattr(oauth_service, "get_settings", lambda: Settings(base_url="https://other.example"))
    assert oauth_client.post("/oauth/token", data=data).json()["error"] == "invalid_grant"
    assert mcp_rpc(oauth_client, "tools/list", pair["access_token"]).status_code == 401


def test_viewer_cannot_approve_future_write_access():
    assert oauth_service.consent_scope("write", "viewer") == "read"


def test_effective_role_never_widens_the_user():
    assert oauth_service.effective_role("read", "admin") == "viewer"
    assert oauth_service.effective_role("write", "admin") == "admin"
    assert oauth_service.effective_role("write", "viewer") == "viewer"


# --------------------------------------------------------------------------- #
# Admin -> API tokens -> Connected apps
# --------------------------------------------------------------------------- #


def test_admin_sees_highest_live_access_across_sessions(oauth_client, db):
    first = grant_tokens(oauth_client, scope="write")
    grant_tokens(oauth_client, scope="read")
    assert oauth_service.list_grants(db)[0].scope == "write"
    assert oauth_service.revoke_token(db, first["access_token"])
    assert oauth_service.list_grants(db)[0].scope == "read"


def test_admin_lists_and_revokes_connected_apps(oauth_client, db):
    tokens = grant_tokens(oauth_client)  # also leaves an admin session on the client

    page = oauth_client.get("/admin?tab=tokens")
    assert page.status_code == 200
    assert "Connected apps" in page.text
    assert "Claude" in page.text
    assert "Read &amp; write" in page.text

    grant = oauth_service.list_grants(db)[0]
    assert grant.client_name == "Claude"
    assert grant.user_label == ADMIN_EMAIL
    assert grant.active is True

    revoked = oauth_client.post(
        f"/admin/oauth-grants/{grant.client_pk}/{grant.user_id}/revoke"
    )
    assert revoked.status_code == 200
    assert "Connected app revoked." in revoked.text
    assert "Revoked" in revoked.text

    # The connector is off immediately, refresh included.
    assert mcp_rpc(oauth_client, "tools/list", token=tokens["access_token"]).status_code == 401
    assert oauth_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
    ).status_code == 400
    assert oauth_service.list_grants(db)[0].active is False


def test_revoking_an_already_revoked_grant_is_reported(oauth_client, db):
    grant_tokens(oauth_client)
    grant = oauth_service.list_grants(db)[0]
    oauth_client.post(f"/admin/oauth-grants/{grant.client_pk}/{grant.user_id}/revoke")
    again = oauth_client.post(f"/admin/oauth-grants/{grant.client_pk}/{grant.user_id}/revoke")
    assert again.status_code == 404
    assert "already been revoked" in again.text


def test_revoking_a_grant_is_audited(oauth_client, db):
    grant_tokens(oauth_client)
    grant = oauth_service.list_grants(db)[0]
    oauth_client.post(f"/admin/oauth-grants/{grant.client_pk}/{grant.user_id}/revoke")
    page = oauth_client.get("/admin?tab=audit&entity_type=oauth_grant")
    assert page.status_code == 200
    assert page.text.count("Claude") >= 2  # the create entry and the delete entry


# --------------------------------------------------------------------------- #
# Regression: the static API-token path is untouched
# --------------------------------------------------------------------------- #


def test_api_token_auth_on_mcp_still_works(oauth_client, db):
    """OAuth is additive: an API token authenticates /mcp exactly as before."""
    _, plaintext = create_api_token(db, "still-works", "admin", None)
    db.commit()
    response = mcp_rpc(oauth_client, "tools/list", token=plaintext)
    assert response.status_code == 200, response.text
    me = oauth_client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {plaintext}"}
    ).json()
    assert me["kind"] == "token" and me["label"] == "still-works"


def test_a_bogus_bearer_is_still_a_401(oauth_client):
    """Neither an API token nor an OAuth token: one rejection, no oracle."""
    response = oauth_client.get(
        "/api/v1/auth/me", headers={"Authorization": "Bearer neither-kind"}
    )
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or expired API token."
