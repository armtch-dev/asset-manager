"""OAuth 2.1 endpoints: discovery, registration, consent, token, revocation.

Mounted only when ``MCP_ENABLED`` — the exact same gate as ``/mcp``, because
this authorization server exists to let claude.ai and Claude Desktop attach the
connector. With MCP off, every path here 404s along with /mcp.

The flow a Claude custom connector actually walks:

1. ``POST /mcp`` with no token -> 401 carrying
   ``WWW-Authenticate: Bearer resource_metadata="…/.well-known/oauth-protected-resource"``.
2. ``GET`` that document -> learns the authorization server is this app.
3. ``GET /.well-known/oauth-authorization-server`` -> the endpoint map below.
4. ``POST /oauth/register`` -> a client_id (public client, no secret).
5. Browser to ``GET /oauth/authorize`` -> the app's own login if needed, then the
   consent page, then a redirect back with ``code`` + ``state``.
6. ``POST /oauth/token`` with the PKCE verifier -> access + refresh tokens.
7. ``POST /mcp`` with ``Authorization: Bearer <access token>``.

Static API tokens keep working at /mcp throughout: ``current_actor`` tries the
API token first and only then the OAuth access token, so neither path knows
about the other.

Response shapes here are the OAuth ones (``{"error": "invalid_grant", …}``,
``Cache-Control: no-store``), not the app's problem+json — a client that cannot
parse the error simply retries forever.
"""

from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.datastructures import URL

from app.config import get_settings
from app.errors import problem
from app.services import oauth as oauth_service
from app.services.auth import SESSION_COOKIE, resolve_session
from app.services.oauth import SCOPES, OAuthError
from app.web import templates
from app.web.deps import DbSession

router = APIRouter()

#: Path of the resource this authorization server protects (app/mcp_server.py).
MCP_PATH = "/mcp"

PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
AUTHORIZATION_SERVER_PATH = "/.well-known/oauth-authorization-server"

#: Sent with every token/metadata response: these bodies must never be cached.
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _base_url() -> str:
    """Public origin of this deployment, without a trailing slash."""
    return get_settings().mcp_origin


def resource_metadata_url() -> str:
    """The URL /mcp's 401 points at, so a client can discover this flow."""
    return f"{_base_url()}{PROTECTED_RESOURCE_PATH}"


# --------------------------------------------------------------------------- #
# Discovery documents
# --------------------------------------------------------------------------- #


@router.get(PROTECTED_RESOURCE_PATH)
@router.get(f"{PROTECTED_RESOURCE_PATH}{MCP_PATH}")
def protected_resource_metadata() -> Response:
    """RFC 9728: "the resource is /mcp, and this app authorizes it".

    Registered twice on purpose. RFC 9728 §3.1 builds the metadata URL by
    inserting the resource's path component, so a client that starts from
    ``https://host/mcp`` looks for ``/.well-known/oauth-protected-resource/mcp``,
    while others (and the 401's explicit pointer) use the bare path.
    """
    base = _base_url()
    return JSONResponse(
        {
            "resource": oauth_service.resource_url(),
            "authorization_servers": [base],
            "scopes_supported": list(SCOPES),
            "bearer_methods_supported": ["header"],
        },
        headers=NO_STORE,
    )


@router.get(AUTHORIZATION_SERVER_PATH)
@router.get(f"{AUTHORIZATION_SERVER_PATH}{MCP_PATH}")
def authorization_server_metadata() -> Response:
    """RFC 8414: the endpoint map, PKCE requirement, and supported grants."""
    base = _base_url()
    return JSONResponse(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(SCOPES),
        },
        headers=NO_STORE,
    )


# --------------------------------------------------------------------------- #
# Dynamic client registration (RFC 7591)
# --------------------------------------------------------------------------- #


def _oauth_error_response(exc: OAuthError) -> JSONResponse:
    return JSONResponse(
        {"error": exc.error, "error_description": exc.description},
        status_code=exc.status,
        headers=NO_STORE,
    )


async def _registration_payload(request: Request) -> Any:
    try:
        return await request.json()
    except ValueError:
        return None


@router.post("/oauth/register")
def register(db: DbSession, payload: Annotated[Any, Depends(_registration_payload)]) -> Response:
    """Open dynamic registration. Public clients only; no secret is issued.

    Open on purpose: a connector has no way to pre-arrange credentials, and a
    registration by itself grants nothing — a client_id only becomes useful once
    a signed-in human approves it on the consent screen. Repeat registrations of
    the same name + redirect URIs return the existing record instead of piling up
    rows (Claude re-registers whenever a connector is re-added).
    """
    if not isinstance(payload, dict):
        return _oauth_error_response(
            OAuthError("invalid_client_metadata", "Send a JSON object of client metadata.")
        )

    redirect_uris = payload.get("redirect_uris")
    if not isinstance(redirect_uris, list):
        return _oauth_error_response(
            OAuthError("invalid_redirect_uri", "redirect_uris must be a list of URIs.")
        )
    try:
        client = oauth_service.register_client(
            db, str(payload.get("client_name") or ""), [str(uri) for uri in redirect_uris]
        )
    except OAuthError as exc:
        return _oauth_error_response(exc)

    return JSONResponse(
        {
            "client_id": client.client_id,
            "client_id_issued_at": int(client.created_at.timestamp()),
            "client_name": client.client_name,
            "redirect_uris": list(client.redirect_uris or []),
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": " ".join(SCOPES),
        },
        status_code=201,
        headers=NO_STORE,
    )


# --------------------------------------------------------------------------- #
# Authorization endpoint
# --------------------------------------------------------------------------- #


def _error_redirect(redirect_uri: str, error: str, description: str, state: str | None) -> Response:
    """Bounce a redirectable error back to the client, per RFC 6749 §4.1.2.1."""
    url = URL(redirect_uri).include_query_params(error=error, error_description=description)
    if state is not None:
        url = url.include_query_params(state=state)
    return RedirectResponse(str(url), status_code=302)


@router.get("/oauth/authorize")
def authorize_page(
    request: Request,
    db: DbSession,
    response_type: str = "",
    client_id: str = "",
    redirect_uri: str = "",
    scope: str = "",
    state: str | None = None,
    code_challenge: str = "",
    code_challenge_method: str = "",
) -> Response:
    """Show the consent screen (after signing in, if the visitor is anonymous).

    Validation order matters. A bad ``client_id`` or ``redirect_uri`` must NOT be
    redirected to — that would turn this endpoint into an open redirector — so
    those two render the app's own error page. Everything else is reported by
    redirecting back to the (now trusted) client with ``error=``.
    """
    cookie = request.cookies.get(SESSION_COOKIE)
    user = resolve_session(db, cookie) if cookie else None
    if user is None:
        # Resume exactly where we left off once the password (and 2FA) are done.
        resume = f"{request.url.path}?{request.url.query}" if request.url.query else request.url.path
        return RedirectResponse(
            str(URL("/login").include_query_params(next=resume)), status_code=303
        )

    client = oauth_service.get_client(db, client_id)
    if client is None:
        problem(400, "Unknown OAuth client_id. Re-add the connector so it registers again.")
    if redirect_uri not in (client.redirect_uris or []):
        problem(
            400,
            "The redirect_uri does not match this client's registration, so the "
            "authorization was not sent anywhere.",
        )

    if response_type != "code":
        return _error_redirect(
            redirect_uri, "unsupported_response_type",
            "Only response_type=code is supported.", state,
        )
    if not code_challenge:
        return _error_redirect(
            redirect_uri, "invalid_request",
            "PKCE is required: send code_challenge with code_challenge_method=S256.", state,
        )
    if code_challenge_method != "S256":
        return _error_redirect(
            redirect_uri, "invalid_request",
            "Only code_challenge_method=S256 is supported.", state,
        )

    try:
        oauth_service.validate_resource(request.query_params.getlist("resource"))
        normalized = oauth_service.consent_scope(scope, user.role)
    except OAuthError as exc:
        return _error_redirect(redirect_uri, exc.error, exc.description, state)
    return templates.TemplateResponse(
        request,
        "oauth_consent.html",
        {
            "client_name": client.client_name,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": normalized,
            "descriptions": oauth_service.SCOPE_DESCRIPTIONS,
            "callback_host": urlsplit(redirect_uri).hostname,
            "resource": oauth_service.resource_url(),
            "code_challenge": code_challenge,
            "code_challenge_method": code_challenge_method,
            "user": user,
            "resume_url": f"{request.url.path}?{request.url.query}",
        },
    )


@router.post("/oauth/authorize")
def authorize_submit(
    request: Request,
    db: DbSession,
    client_id: Annotated[str, Form()] = "",
    redirect_uri: Annotated[str, Form()] = "",
    scope: Annotated[str, Form()] = "",
    state: Annotated[str | None, Form()] = None,
    code_challenge: Annotated[str, Form()] = "",
    code_challenge_method: Annotated[str, Form()] = "",
    decision: Annotated[str, Form()] = "deny",
    resource: Annotated[list[str] | None, Form()] = None,
) -> Response:
    """Record the consent decision and redirect back to the client.

    The session cookie is ``SameSite=lax``, so a cross-site POST arrives without
    it and lands on the login redirect below — that is what stands in for a CSRF
    token on this form.
    """
    cookie = request.cookies.get(SESSION_COOKIE)
    user = resolve_session(db, cookie) if cookie else None
    if user is None:
        return RedirectResponse("/login", status_code=303)

    client = oauth_service.get_client(db, client_id)
    if client is None or redirect_uri not in (client.redirect_uris or []):
        problem(400, "This authorization request is no longer valid. Reconnect the app.")

    if decision != "approve":
        return _error_redirect(
            redirect_uri, "access_denied", "The user declined the request.", state
        )
    if code_challenge_method != "S256" or not code_challenge:
        return _error_redirect(
            redirect_uri, "invalid_request",
            "PKCE is required: send code_challenge with code_challenge_method=S256.", state,
        )

    try:
        oauth_service.validate_resource(resource or [])
        granted = oauth_service.consent_scope(scope, user.role)
    except OAuthError as exc:
        return _error_redirect(redirect_uri, exc.error, exc.description, state)
    code = oauth_service.create_authorization_code(
        db,
        client,
        user,
        scope=granted,
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
    )
    url = URL(redirect_uri).include_query_params(code=code)
    if state is not None:
        # State is opaque to us and is echoed back byte for byte — it is the
        # client's only CSRF defence for its own callback.
        url = url.include_query_params(state=state)
    return RedirectResponse(str(url), status_code=302)


# --------------------------------------------------------------------------- #
# Token and revocation endpoints
# --------------------------------------------------------------------------- #


def _token_response(pair: oauth_service.TokenPair) -> JSONResponse:
    body: dict[str, Any] = {
        "access_token": pair.access_token,
        "token_type": "Bearer",
        "expires_in": pair.expires_in,
        "refresh_token": pair.refresh_token,
        "scope": pair.scope,
    }
    return JSONResponse(body, headers=NO_STORE)


@router.post("/oauth/token")
def token(
    db: DbSession,
    grant_type: Annotated[str, Form()] = "",
    code: Annotated[str, Form()] = "",
    redirect_uri: Annotated[str, Form()] = "",
    client_id: Annotated[str, Form()] = "",
    code_verifier: Annotated[str, Form()] = "",
    refresh_token: Annotated[str, Form()] = "",
    resource: Annotated[list[str] | None, Form()] = None,
    scope: Annotated[str, Form()] = "",
) -> Response:
    """Both grants, form-encoded, no client authentication (public clients)."""
    try:
        oauth_service.validate_resource(resource or [])
        if grant_type == "authorization_code":
            pair = oauth_service.exchange_code(
                db,
                code=code,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_verifier=code_verifier,
            )
        elif grant_type == "refresh_token":
            pair = oauth_service.refresh(
                db, refresh_token=refresh_token, client_id=client_id or None, scope=scope
            )
        else:
            raise OAuthError(
                "unsupported_grant_type",
                "grant_type must be authorization_code or refresh_token.",
            )
    except OAuthError as exc:
        return _oauth_error_response(exc)
    return _token_response(pair)


@router.post("/oauth/revoke")
def revoke(
    db: DbSession,
    token: Annotated[str, Form()] = "",
    token_type_hint: Annotated[str, Form()] = "",
) -> Response:
    """RFC 7009: always 200, whether or not the token existed.

    Answering "unknown token" would let anyone probe which tokens are live, and
    the spec's stated outcome — the token is no longer usable — holds either way.
    """
    oauth_service.revoke_token(db, token)
    return Response(status_code=200, headers=NO_STORE)

