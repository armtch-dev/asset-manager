"""Remote MCP endpoint served by the app itself, at ``/mcp``.

Enabled with ``MCP_ENABLED=true``; when it is off nothing is mounted and ``/mcp``
404s like any other unknown path. When it is on, the deployment exposes a single
connector URL — ``https://<your-host>/mcp`` — that Claude Code, claude.ai custom
connectors, or any other MCP client can point at directly. Nothing runs on the
user's machine.

Transport is the MCP streamable HTTP transport in **stateless** mode with JSON
responses: every request carries its own JSON-RPC message and is answered
in full, so any of the app's uvicorn workers can serve any request and no
session state is shared between them.

Authentication is the app's own: every request to ``/mcp`` must carry
``Authorization: Bearer <token>``. Two kinds of token work, and this module does
not care which:

* a static **API token** (Admin -> API tokens), for Claude Code and scripts; and
* an **OAuth access token** issued by the app's own authorization server
  (``app/web/oauth.py``), recommended for individual attribution. The 401 below
  advertises that flow through ``WWW-Authenticate: … resource_metadata=…``.

``_McpAuthGuard`` validates the header before a single byte reaches the MCP
machinery, and the tools then re-send that same header on their own calls. Both
kinds resolve in ``app/api/deps.current_actor``, so the token's role *is* the
permission model — a viewer token (or a read-scoped OAuth grant) yields a
read-only connector because the API itself refuses the writes — and the audit
trail attributes every change to whoever asked for it.

OAuth access tokens are honoured by the API only on these in-process calls. The
self-calls enter the app through ``_TrustedInProcess``, which sets a private key
in the ASGI scope (``app.api.deps.TRUSTED_SCOPE_KEY``); that key cannot be
supplied by a client, so the same token sent straight to ``/api/v1`` is refused.

A request that carries an ``Origin`` header must carry exactly one, equal to
``Settings.mcp_origin``, otherwise it is refused with 403 before authentication.
Clients that send no ``Origin`` (Claude's servers, Claude Code, scripts) are
unaffected.

Tools do not talk to the API over the network. They call this very FastAPI app
in-process through ``httpx.ASGITransport``, which keeps full parity with the
REST API (validation, permissions, auditing, business rules) while never opening
a socket back to ourselves.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from app.api.deps import TRUSTED_SCOPE_KEY, TRUSTED_SCOPE_VALUE
from app.errors import _problem_response
from app.version import app_version

if TYPE_CHECKING:  # pragma: no cover - imports for type checking only
    from fastapi import FastAPI

    from app.config import Settings

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

SERVER_NAME = "asset_manager_mcp"

#: Public path of the connector URL, i.e. https://assets.example.com/mcp
MCP_PATH = "/mcp"

API_PREFIX = "/api/v1"
REQUEST_TIMEOUT_SECONDS = 30.0

#: Host used for the in-process self-calls when ALLOWED_HOSTS is unset. It never
#: leaves the process — ASGITransport dials no socket — but TrustedHostMiddleware
#: still sees it, so a deployment that restricts hosts gets one of its own
#: (see ``self_call_host``).
FALLBACK_SELF_HOST = "mcp.local"

#: Key under which the guard hands the per-request caller to the tools
#: (``request.scope["state"]``). Passing it through the request scope rather than
#: a module global keeps several apps in one process — the test suite builds
#: more than one — from stealing each other's target app and token.
CALLER_SCOPE_KEY = "asset_manager_mcp_caller"

#: Asset statuses accepted by the API (``app/constants.py`` ASSET_STATUSES).
AssetStatus = Literal["in_stock", "assigned", "in_repair", "retired", "disposed", "lost"]
#: ``assigned`` is refused by POST /assets (assignment goes through assign_asset).
CreateAssetStatus = Literal["in_stock", "in_repair", "retired", "disposed", "lost"]
#: Asset conditions accepted by the API (ASSET_CONDITIONS).
AssetCondition = Literal["new", "good", "fair", "poor"]
#: Where a record came from (SOURCES): hand-entered, or pulled by a connector.
AssetSource = Literal["manual", "jumpcloud", "intune"]
#: Employment types accepted by the people API (CONTRACT_TYPES).
ContractType = Literal["full_time", "part_time", "contractor", "co_op"]

#: Fields kept in list responses. The full record (every column, custom fields,
#: connector metadata) is one ``get_asset`` call away; sending all of it for 50
#: rows would burn context for no gain.
ASSET_SUMMARY_FIELDS = (
    "id",
    "asset_tag",
    "name",
    "category_id",
    "category_name",
    "status",
    "condition",
    "brand",
    "model",
    "serial_number",
    "location_name",
    "company_name",
    "assigned_to",
    "assignee_name",
    "end_of_life_date",
    "source",
    "updated_at",
)

PERSON_SUMMARY_FIELDS = (
    "id",
    "full_name",
    "email",
    "contract_type",
    "department",
    "title",
    "location_name",
    "is_active",
    "source",
)

mcp = MCPServer(
    SERVER_NAME,
    version=app_version(),
    instructions=(
        "Tools for a self-hosted Asset Manager instance: IT hardware inventory, the people "
        "it is assigned to, and lost/stolen device reports. Start with "
        "list_categories_and_lookups to learn the category/location/vendor/company ids the "
        "other tools take, and search_assets or search_people to resolve names to ids. "
        "Write tools, and the lost/stolen report tools (even listing), require an admin role; "
        "with a viewer-role or read-scoped connection they return a permission error and "
        "everything else still works."
    ),
)


# --------------------------------------------------------------------------- #
# Trust boundaries: in-process marker and Origin
# --------------------------------------------------------------------------- #


class _TrustedInProcess:
    """ASGI wrapper that marks a request as coming from this module's own tools.

    ``httpx.ASGITransport`` cannot add scope entries, so the marker is set here,
    on the server-controlled scope. Wire requests never pass through this class.
    """

    def __init__(self, app: Any) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope[TRUSTED_SCOPE_KEY] = TRUSTED_SCOPE_VALUE
        await self._app(scope, receive, send)


# --------------------------------------------------------------------------- #
# Per-request caller
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Caller:
    """Everything a tool needs to call the API back in-process, per request."""

    #: The FastAPI app to re-enter, wrapped in ``_TrustedInProcess``. Injected by
    #: the guard, never imported, so this module has no import-time dependency on
    #: ``app.main``.
    app: Any
    #: Scheme + host for the self-call, e.g. "http://assets.example.com".
    base_url: str
    #: The caller's own Authorization header, forwarded verbatim.
    authorization: str


def _caller(ctx: Context) -> Caller:
    """The caller behind the MCP request currently being served."""
    request = getattr(ctx.request_context, "request", None)
    state = getattr(request, "scope", {}).get("state") or {}
    caller = state.get(CALLER_SCOPE_KEY)
    if caller is None:  # pragma: no cover - unreachable through the mounted route
        raise ToolError(
            "This tool can only be called over the Asset Manager /mcp endpoint, "
            "which supplies the API token it runs as."
        )
    return caller


def self_call_host(settings: Settings) -> str:
    """Host header the in-process self-calls should use.

    ``httpx.ASGITransport`` re-enters the app at the very top, so a self-call
    passes through ``TrustedHostMiddleware`` exactly like a request off the wire.
    With ALLOWED_HOSTS unset there is no host check and anything works; with it
    set, an arbitrary Host would come back as 400 "Invalid host header". So the
    first usable entry from the operator's own allowlist is used, with a
    wildcard turned into a concrete subdomain ("*.example.com" ->
    "mcp.example.com").
    """
    for host in settings.parsed_allowed_hosts():
        if host.startswith("*.") and len(host) > 2:
            return f"mcp{host[1:]}"
        if "*" not in host:
            return host
    return FALLBACK_SELF_HOST


# --------------------------------------------------------------------------- #
# HTTP plumbing (in-process; no socket is opened)
# --------------------------------------------------------------------------- #


@asynccontextmanager
async def _api_client(caller: Caller) -> AsyncIterator[httpx.AsyncClient]:
    """One client wired straight into the running app, as the calling token."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=caller.app),
        base_url=f"{caller.base_url}{API_PREFIX}",
        headers={
            "Authorization": caller.authorization,
            "Accept": "application/json",
            "User-Agent": f"{SERVER_NAME}/{app_version()}",
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    ) as client:
        yield client


def _problem_detail(response: httpx.Response) -> str:
    """Pull ``detail`` out of the API's problem+json body, if there is one."""
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:500]
    if not isinstance(body, dict):
        return str(body)[:500]
    detail = body.get("detail") or body.get("title") or ""
    errors = body.get("errors")
    if errors:
        detail = f"{detail} {json.dumps(errors, default=str)}".strip()
    return str(detail)[:1000]


def _raise_for_status(response: httpx.Response) -> None:
    """Turn an API error response into a ToolError the model can act on."""
    if response.status_code < 400:
        return
    detail = _problem_detail(response) or f"HTTP {response.status_code}"
    status = response.status_code
    if status == 401:
        raise ToolError(
            f"{detail} The API rejected this connector's credentials: they are wrong, "
            "revoked, or expired. Reconnect the connector to sign in again, or create a "
            "fresh API token under Admin -> API tokens and update the connector's "
            "Authorization header."
        )
    if status == 403:
        raise ToolError(
            f"{detail} This operation needs an admin role (write tools and the lost/stolen "
            "report tools): an admin-role API token, or an OAuth connection approved by an "
            "admin with write scope. This connector is viewer-role / read-only; the "
            "inventory read tools still work."
        )
    if status == 404:
        raise ToolError(
            f"{detail} Check the id — search_assets / search_people resolve names to ids."
        )
    if status == 409:
        raise ToolError(
            f"{detail} The record is not in a state that allows this; re-read it with "
            "get_asset and pick the matching tool (assign vs. reassign vs. return)."
        )
    if status == 422:
        raise ToolError(f"Asset Manager rejected the request as invalid: {detail}")
    if status == 429:
        raise ToolError(f"{detail} Rate limited — wait before retrying.")
    raise ToolError(f"Asset Manager returned HTTP {status}: {detail}")


async def _request(
    method: str,
    path: str,
    caller: Caller,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> Any:
    """Send one API request and return the decoded body (None for 204s).

    Pass ``client`` to reuse one across several calls (see
    ``list_categories_and_lookups``); otherwise a client is opened per call.
    """
    if client is None:
        async with _api_client(caller) as owned:
            return await _request(
                method, path, caller, params=params, json_body=json_body, client=owned
            )

    try:
        response = await client.request(
            method,
            path,
            params={k: v for k, v in (params or {}).items() if v is not None},
            json=json_body,
        )
    except httpx.TimeoutException as exc:
        raise ToolError(
            f"Asset Manager did not answer within {REQUEST_TIMEOUT_SECONDS:.0f}s "
            f"({method} {path}). The request may be unusually large; try a smaller page."
        ) from exc
    except httpx.HTTPError as exc:
        raise ToolError(
            f"Asset Manager failed to handle {method} {path} internally: "
            f"{type(exc).__name__}. Check the application logs."
        ) from exc

    _raise_for_status(response)
    if response.status_code == 204 or not response.content:
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise ToolError(
            f"Asset Manager returned a non-JSON body for {method} {path}."
        ) from exc


# --------------------------------------------------------------------------- #
# Response shaping
# --------------------------------------------------------------------------- #


def _compact(value: Any) -> Any:
    """Drop null-valued keys recursively — most asset columns are empty."""
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_compact(v) for v in value]
    return value


def _pick(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: record[key] for key in fields if key in record}


def _dumps(payload: Any) -> str:
    return json.dumps(_compact(payload), default=str, ensure_ascii=False)


def _page(
    payload: dict[str, Any],
    key: str,
    fields: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Wrap the API's ``Page`` envelope with explicit pagination hints."""
    items = payload.get("items") or []
    if fields is not None:
        items = [_pick(item, fields) for item in items]
    page = int(payload.get("page", 1))
    per_page = int(payload.get("per_page", len(items) or 1))
    total = int(payload.get("total", len(items)))
    seen = (page - 1) * per_page + len(items)
    has_more = seen < total
    return {
        "total": total,
        "count": len(items),
        "page": page,
        "per_page": per_page,
        "has_more": has_more,
        "next_page": page + 1 if has_more else None,
        key: items,
    }


def _asset_filters(
    q: str | None,
    status: str | None,
    category_id: int | None,
    assigned_to: int | None,
    company_id: int | None,
    location_id: int | None,
    vendor_id: int | None,
    condition: str | None,
    source: str | None,
    brand: str | None,
) -> dict[str, Any]:
    return {
        "q": q,
        "status": status,
        "category_id": category_id,
        "assigned_to": assigned_to,
        "company_id": company_id,
        "location_id": location_id,
        "vendor_id": vendor_id,
        "condition": condition,
        "source": source,
        "brand": brand,
    }


# --------------------------------------------------------------------------- #
# Connection / reference data
# --------------------------------------------------------------------------- #


@mcp.tool(
    name="check_connection",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Check Asset Manager Connection",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def check_connection(ctx: Context) -> str:
    """Verify the API token this connector is using, and report its role.

    Calls ``GET /api/v1/auth/me``. Use this first when a tool failed with a
    permission error, or when you need to know up front whether writes are
    possible: the reported ``role`` is ``admin`` (all tools usable) or
    ``viewer`` (read-only; create/update/assign/return/reassign/dismiss will be
    refused with 403 by the server).

    Returns:
        str: JSON object ``{"kind": "token"|"user", "id": int, "label": str,
        "role": "admin"|"viewer", "can_write": bool}``. The API token itself is
        never included.

    Error Handling:
        - Bad or revoked token -> "The API rejected this connector's API token...".
    """
    actor = await _request("GET", "/auth/me", _caller(ctx))
    return _dumps({**actor, "can_write": actor.get("role") == "admin"})


@mcp.tool(
    name="list_categories_and_lookups",
    structured_output=False,
    annotations=ToolAnnotations(
        title="List Categories and Lookup Values",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def list_categories_and_lookups(ctx: Context) -> str:
    """List every category, location, vendor and company with its numeric id.

    Cheap reference data for the rest of the server: ``create_asset`` and
    ``update_asset`` take ``category_id`` / ``location_id`` / ``vendor_id`` /
    ``company_id``, and ``search_assets`` filters on the same ids, so call this
    once at the start of a task and reuse the mapping instead of guessing ids.
    Categories flagged ``is_computer`` are the ones treated as computers by the
    directory/MDM sync.

    Returns:
        str: JSON object with four arrays:
        {
            "categories": [{"id": int, "name": str, "is_computer": bool}],
            "locations":  [{"id": int, "name": str}],
            "vendors":    [{"id": int, "name": str, "contact": str, "url": str}],
            "companies":  [{"id": int, "name": str, "notes": str}]
        }
        Null fields are omitted; timestamps are dropped as noise.

    Examples:
        - Use when: "Add a MacBook" -> look up the "Laptop" category id first.
        - Use when: "How many assets in Berlin?" -> resolve the location id, then
          call search_assets with location_id.
        - Don't use when: you need the assets themselves (use search_assets).
    """
    caller = _caller(ctx)
    keep = ("id", "name", "is_computer", "contact", "url", "notes")
    async with _api_client(caller) as client:
        categories, locations, vendors, companies = await asyncio.gather(
            _request("GET", "/categories", caller, client=client),
            _request("GET", "/locations", caller, client=client),
            _request("GET", "/vendors", caller, client=client),
            _request("GET", "/companies", caller, client=client),
        )
    return _dumps(
        {
            "categories": [_pick(item, keep) for item in categories],
            "locations": [_pick(item, keep) for item in locations],
            "vendors": [_pick(item, keep) for item in vendors],
            "companies": [_pick(item, keep) for item in companies],
        }
    )


# --------------------------------------------------------------------------- #
# Assets — read
# --------------------------------------------------------------------------- #


@mcp.tool(
    name="search_assets",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Search Assets",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def search_assets(
    ctx: Context,
    q: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Case-insensitive substring search over asset tag, name, serial number, "
                "model and synced hostname (e.g. 'macbook', 'AT-1A2B3C4D', 'C02XK1'). It does "
                "not search brand: use the brand filter. Omit to browse with filters only."
            ),
            max_length=200,
        ),
    ] = None,
    status: Annotated[
        AssetStatus | None,
        Field(default=None, description="Lifecycle status filter."),
    ] = None,
    category_id: Annotated[
        int | None,
        Field(default=None, description="Category id from list_categories_and_lookups.", ge=1),
    ] = None,
    assigned_to: Annotated[
        int | None,
        Field(
            default=None,
            description="Person id — returns only assets currently held by that person.",
            ge=1,
        ),
    ] = None,
    company_id: Annotated[
        int | None, Field(default=None, description="Owning company id.", ge=1)
    ] = None,
    location_id: Annotated[
        int | None, Field(default=None, description="Location id.", ge=1)
    ] = None,
    vendor_id: Annotated[
        int | None, Field(default=None, description="Vendor id.", ge=1)
    ] = None,
    condition: Annotated[
        AssetCondition | None, Field(default=None, description="Physical condition filter.")
    ] = None,
    source: Annotated[
        AssetSource | None,
        Field(
            default=None,
            description="Record origin: hand-entered ('manual') or synced from a connector.",
        ),
    ] = None,
    brand: Annotated[
        str | None,
        Field(
            default=None,
            description="Case-insensitive substring match on brand, e.g. 'Apple'.",
            max_length=100,
        ),
    ] = None,
    include_deleted: Annotated[
        bool,
        Field(default=False, description="Include soft-deleted assets (normally hidden)."),
    ] = False,
    sort: Annotated[
        str,
        Field(
            default="-updated_at",
            description=(
                "Sort field, '-' prefix for descending. Only these are accepted: "
                "'updated_at', 'created_at', 'asset_tag', 'name', 'status' "
                "(e.g. '-updated_at', 'name'); anything else is a 422."
            ),
        ),
    ] = "-updated_at",
    page: Annotated[int, Field(default=1, description="1-based page number.", ge=1)] = 1,
    per_page: Annotated[
        int, Field(default=25, description="Results per page (1-200).", ge=1, le=200)
    ] = 25,
) -> str:
    """Search and filter the hardware inventory; the main way to find assets and their ids.

    Every filter is ANDed. ``q`` matches tag, name, serial, model and hostname
    (not brand; use ``brand``). Results are trimmed to the columns that matter for
    identifying an asset — call ``get_asset`` for the full record (cost,
    warranty, purchase date, notes, custom fields, connector metadata).

    Args:
        See parameter descriptions; all filters are optional. Numeric filters
        take ids from ``list_categories_and_lookups`` (categories, locations,
        vendors, companies) or ``search_people`` (``assigned_to``).

    Returns:
        str: JSON object
        {
            "total": int,        # matches across all pages
            "count": int,        # rows in this response
            "page": int, "per_page": int,
            "has_more": bool, "next_page": int (omitted on the last page),
            "assets": [
                {"id": int, "asset_tag": str, "name": str, "category_id": int,
                 "category_name": str, "status": str, "condition": str,
                 "brand": str, "model": str, "serial_number": str,
                 "location_name": str, "company_name": str,
                 "assigned_to": int, "assignee_name": str,
                 "end_of_life_date": "YYYY-MM-DD", "source": str,
                 "updated_at": ISO-8601}
            ]
        }
        Null fields are omitted, so an unassigned asset simply has no
        ``assigned_to``/``assignee_name`` key.

    Examples:
        - Use when: "Which laptops are unassigned?" -> category_id=<Laptop>, status="in_stock".
        - Use when: "What does Dana have?" -> resolve with search_people, then assigned_to=<id>.
        - Use when: "Find serial C02XK1" -> q="C02XK1".
        - Use when: "All Apple hardware" -> brand="Apple".
        - Don't use when: you already have an asset id and need full detail (use get_asset).

    Error Handling:
        - 401/403 -> token problem; run check_connection.
        - Unsupported sort field -> 422 listing the rejected value; use updated_at,
          created_at, asset_tag, name or status.
    """
    payload = await _request(
        "GET",
        "/assets",
        _caller(ctx),
        params={
            **_asset_filters(
                q, status, category_id, assigned_to, company_id,
                location_id, vendor_id, condition, source, brand,
            ),
            "include_deleted": include_deleted,
            "sort": sort,
            "page": page,
            "per_page": per_page,
        },
    )
    return _dumps(_page(payload, "assets", ASSET_SUMMARY_FIELDS))


@mcp.tool(
    name="get_asset",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Get Asset",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def get_asset(
    ctx: Context,
    asset_id: Annotated[
        int, Field(description="Numeric asset id (the 'id' from search_assets).", ge=1)
    ],
    include_history: Annotated[
        bool,
        Field(
            default=False,
            description=(
                "Also fetch the assignment chain and the audit trail for this asset — "
                "answers 'who had this before?' and 'who changed this?'."
            ),
        ),
    ] = False,
) -> str:
    """Fetch one asset in full, optionally with its assignment and audit history.

    Use after ``search_assets`` has narrowed things to a single asset, or
    whenever you hold an asset id and need fields the search summary omits:
    cost/currency, purchase and warranty dates, notes, ``custom_fields``, and
    connector metadata (``source``, ``external_id``).

    Args:
        asset_id (int): Numeric asset id.
        include_history (bool): Add ``assignments`` and ``audit`` arrays.

    Returns:
        str: JSON object with the full asset record:
        {
            "id": int, "asset_tag": str, "serial_number": str, "name": str,
            "category_id": int, "category_name": str, "status": str,
            "condition": str, "brand": str, "model": str,
            "purchase_date": "YYYY-MM-DD", "cost": float, "currency": str,
            "warranty_expires": "YYYY-MM-DD", "end_of_life_date": "YYYY-MM-DD",
            "vendor_id": int, "vendor_name": str, "location_id": int,
            "location_name": str, "company_id": int, "company_name": str,
            "notes": str, "custom_fields": {...}, "source": str,
            "external_id": str, "assigned_to": int, "assignee_name": str,
            "deleted_at": ISO-8601, "created_at": ISO-8601, "updated_at": ISO-8601
        }
        With include_history=true, two extra arrays:
            "assignments": [{"id": int, "asset_id": int, "person_id": int,
                             "person_name": str, "assigned_at": ISO-8601,
                             "returned_at": ISO-8601|absent, "assigned_by": str,
                             "note": str}]
            "audit":       [{"id": int, "created_at": ISO-8601, "actor": str,
                             "action": str, "entity_type": str,
                             "entity_id": int, "diff": {...}}]
        Null fields are omitted.

    Examples:
        - Use when: "What did we pay for AT-1A2B3C4D?" -> get_asset with its id.
        - Use when: "Who used this laptop before Dana?" -> include_history=true.
        - Don't use when: you only have a name or serial (search_assets first).

    Error Handling:
        - 404 -> "Asset <id> not found."; re-resolve the id with search_assets.
    """
    caller = _caller(ctx)
    async with _api_client(caller) as client:
        asset = await _request("GET", f"/assets/{asset_id}", caller, client=client)
        if include_history:
            history = await _request(
                "GET", f"/assets/{asset_id}/history", caller, client=client
            )
            asset = {**asset, **history}
    return _dumps(asset)


# --------------------------------------------------------------------------- #
# Assets — write
# --------------------------------------------------------------------------- #


@mcp.tool(
    name="create_asset",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Create Asset",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def create_asset(
    ctx: Context,
    name: Annotated[
        str,
        Field(
            description="Human-readable name, e.g. 'MacBook Pro 14 (M3)'.",
            min_length=1,
            max_length=200,
        ),
    ],
    category_id: Annotated[
        int,
        Field(description="Category id from list_categories_and_lookups. Required.", ge=1),
    ],
    asset_tag: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Inventory tag, 1-50 characters. Leave unset to let the instance "
                "generate one (e.g. 'AT-1A2B3C4D'); must be unique if given."
            ),
            min_length=1,
            max_length=50,
        ),
    ] = None,
    serial_number: Annotated[
        str | None,
        Field(
            default=None,
            description="Manufacturer serial, 1-100 characters; unique if given.",
            min_length=1,
            max_length=100,
        ),
    ] = None,
    status: Annotated[
        CreateAssetStatus,
        Field(
            default="in_stock",
            description=(
                "Initial lifecycle status. 'assigned' is not accepted at creation: "
                "create the asset, then call assign_asset."
            ),
        ),
    ] = "in_stock",
    condition: Annotated[
        AssetCondition | None, Field(default=None, description="Physical condition.")
    ] = None,
    brand: Annotated[
        str | None,
        Field(default=None, description="Brand, e.g. 'Apple'.", min_length=1, max_length=100),
    ] = None,
    model: Annotated[
        str | None,
        Field(default=None, description="Model, e.g. 'A2918'.", min_length=1, max_length=150),
    ] = None,
    purchase_date: Annotated[
        str | None, Field(default=None, description="Purchase date, 'YYYY-MM-DD'.")
    ] = None,
    cost: Annotated[
        float | None,
        Field(default=None, description="Purchase cost, 0 to 9999999999.99.", ge=0,
              le=9999999999.99, allow_inf_nan=False),
    ] = None,
    currency: Annotated[
        str,
        Field(
            default="USD",
            description="Three-letter uppercase ISO currency code for 'cost', e.g. 'EUR'.",
            pattern=r"^[A-Z]{3}$",
        ),
    ] = "USD",
    warranty_expires: Annotated[
        str | None, Field(default=None, description="Warranty end date, 'YYYY-MM-DD'.")
    ] = None,
    end_of_life_date: Annotated[
        str | None,
        Field(
            default=None,
            description="Planned end of life, 'YYYY-MM-DD'; drives the EOL forecast.",
        ),
    ] = None,
    vendor_id: Annotated[
        int | None, Field(default=None, description="Vendor id.", ge=1)
    ] = None,
    location_id: Annotated[
        int | None, Field(default=None, description="Location id.", ge=1)
    ] = None,
    company_id: Annotated[
        int | None, Field(default=None, description="Owning company id.", ge=1)
    ] = None,
    notes: Annotated[str | None, Field(default=None, description="Free-text notes.")] = None,
    custom_fields: Annotated[
        dict[str, Any] | None,
        Field(default=None, description="Arbitrary extra key/value data stored on the asset."),
    ] = None,
) -> str:
    """Create a new asset in the inventory. Requires an admin-role API token.

    Only ``name`` and ``category_id`` are required — resolve the category id
    with ``list_categories_and_lookups`` first. Leave ``asset_tag`` unset unless
    you are recording a pre-printed label; the instance generates one. The new
    asset starts unassigned: use ``assign_asset`` afterwards to give it to
    someone rather than setting ``status="assigned"`` here.

    Returns:
        str: JSON of the created asset, same shape as get_asset (including the
        generated ``id`` and ``asset_tag``).

    Examples:
        - Use when: "Register a new MacBook for the Berlin office" -> name, category_id,
          serial_number, location_id.
        - Don't use when: the asset already exists (use update_asset).

    Error Handling:
        - 403 -> the token is viewer-role and cannot write.
        - 409 -> duplicate asset_tag or serial_number.
        - 422 -> unknown category_id or a malformed date; the API's message is surfaced.
    """
    payload: dict[str, Any] = {
        "name": name,
        "category_id": category_id,
        "asset_tag": asset_tag,
        "serial_number": serial_number,
        "status": status,
        "condition": condition,
        "brand": brand,
        "model": model,
        "purchase_date": purchase_date,
        "cost": cost,
        "currency": currency,
        "warranty_expires": warranty_expires,
        "end_of_life_date": end_of_life_date,
        "vendor_id": vendor_id,
        "location_id": location_id,
        "company_id": company_id,
        "notes": notes,
        "custom_fields": custom_fields if custom_fields is not None else {},
    }
    created = await _request(
        "POST",
        "/assets",
        _caller(ctx),
        json_body={k: v for k, v in payload.items() if v is not None},
    )
    return _dumps(created)


@mcp.tool(
    name="update_asset",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Update Asset",
        readOnlyHint=False,
        # custom_fields is written wholesale, so a careless call can erase keys.
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def update_asset(
    ctx: Context,
    asset_id: Annotated[int, Field(description="Numeric asset id to update.", ge=1)],
    name: Annotated[
        str | None, Field(default=None, description="New name.", max_length=200)
    ] = None,
    category_id: Annotated[
        int | None, Field(default=None, description="New category id.", ge=1)
    ] = None,
    asset_tag: Annotated[
        str | None,
        Field(
            default=None,
            description="New inventory tag, 1-50 characters; must stay unique.",
            min_length=1,
            max_length=50,
        ),
    ] = None,
    serial_number: Annotated[
        str | None,
        Field(
            default=None,
            description="New serial, 1-100 characters; must stay unique.",
            min_length=1,
            max_length=100,
        ),
    ] = None,
    status: Annotated[
        AssetStatus | None,
        Field(
            default=None,
            description=(
                "New lifecycle status. Do not use this to change who holds the asset — "
                "assign_asset / return_asset / reassign_asset maintain the history."
            ),
        ),
    ] = None,
    condition: Annotated[
        AssetCondition | None, Field(default=None, description="New condition.")
    ] = None,
    brand: Annotated[
        str | None, Field(default=None, description="New brand.", min_length=1, max_length=100)
    ] = None,
    model: Annotated[
        str | None, Field(default=None, description="New model.", min_length=1, max_length=150)
    ] = None,
    purchase_date: Annotated[
        str | None, Field(default=None, description="'YYYY-MM-DD'.")
    ] = None,
    cost: Annotated[
        float | None,
        Field(default=None, description="New cost, 0 to 9999999999.99.", ge=0,
              le=9999999999.99, allow_inf_nan=False),
    ] = None,
    currency: Annotated[
        str | None,
        Field(
            default=None,
            description="New three-letter uppercase ISO currency code, e.g. 'EUR'.",
            pattern=r"^[A-Z]{3}$",
        ),
    ] = None,
    warranty_expires: Annotated[
        str | None, Field(default=None, description="'YYYY-MM-DD'.")
    ] = None,
    end_of_life_date: Annotated[
        str | None, Field(default=None, description="'YYYY-MM-DD'.")
    ] = None,
    vendor_id: Annotated[
        int | None, Field(default=None, description="New vendor id.", ge=1)
    ] = None,
    location_id: Annotated[
        int | None, Field(default=None, description="New location id.", ge=1)
    ] = None,
    company_id: Annotated[
        int | None, Field(default=None, description="New company id.", ge=1)
    ] = None,
    notes: Annotated[
        str | None, Field(default=None, description="Replacement notes text.")
    ] = None,
    custom_fields: Annotated[
        dict[str, Any] | None,
        Field(
            default=None,
            description=(
                "DESTRUCTIVE: REPLACES the whole custom_fields object — it is not merged "
                "key by key, so any key you omit is deleted. To change one key, call get_asset first and send the merged dict; to "
                "leave custom fields alone, omit this parameter entirely."
            ),
        ),
    ] = None,
) -> str:
    """Partially update an asset. Only the parameters you pass are changed. Admin token required.

    Mirrors ``PATCH /api/v1/assets/{id}``: omitted parameters are left untouched,
    so this is a true partial update. The one field that does not behave
    incrementally is ``custom_fields``, which is written wholesale and can
    delete keys you leave out (hence the destructive hint) — read the current
    value with ``get_asset``, merge locally, and send the result.

    Changing who holds an asset is NOT done here: ``status="assigned"`` would
    leave the assignment history empty. Use ``assign_asset``, ``return_asset``
    or ``reassign_asset`` instead.

    Returns:
        str: JSON of the updated asset, same shape as get_asset.

    Examples:
        - Use when: "Mark AT-1A2B as in repair" -> asset_id, status="in_repair".
        - Use when: "Set the EOL date to 2029-01-01" -> end_of_life_date.
        - Don't use when: handing the asset to someone (use assign/reassign).

    Error Handling:
        - 403 -> viewer-role token.
        - 404 -> unknown asset_id.
        - 409 -> the new asset_tag or serial_number is already taken.
    """
    fields: dict[str, Any] = {
        "name": name,
        "category_id": category_id,
        "asset_tag": asset_tag,
        "serial_number": serial_number,
        "status": status,
        "condition": condition,
        "brand": brand,
        "model": model,
        "purchase_date": purchase_date,
        "cost": cost,
        "currency": currency,
        "warranty_expires": warranty_expires,
        "end_of_life_date": end_of_life_date,
        "vendor_id": vendor_id,
        "location_id": location_id,
        "company_id": company_id,
        "notes": notes,
        "custom_fields": custom_fields,
    }
    body = {k: v for k, v in fields.items() if v is not None}
    if not body:
        raise ToolError(
            "Nothing to update: pass at least one field besides asset_id "
            "(e.g. status, name, location_id)."
        )
    updated = await _request("PATCH", f"/assets/{asset_id}", _caller(ctx), json_body=body)
    return _dumps(updated)


@mcp.tool(
    name="assign_asset",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Assign Asset to Person",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def assign_asset(
    ctx: Context,
    asset_id: Annotated[int, Field(description="Numeric asset id to hand out.", ge=1)],
    person_id: Annotated[
        int, Field(description="Person id from search_people who receives the asset.", ge=1)
    ],
    note: Annotated[
        str | None,
        Field(default=None, description="Optional handover note recorded on the assignment."),
    ] = None,
) -> str:
    """Assign an unassigned asset to a person, opening an assignment record. Admin token required.

    The asset's status becomes ``assigned`` and the handover is written to its
    assignment history and audit trail. Only works when the asset is currently
    free: if it already has a holder use ``reassign_asset`` (direct handover) or
    ``return_asset`` followed by this tool. Retired/disposed assets are refused.

    Args:
        asset_id (int): Asset to hand out.
        person_id (int): Recipient; resolve names with search_people.
        note (str|None): Free-text handover note.

    Returns:
        str: JSON of the updated asset (same shape as get_asset), now carrying
        ``assigned_to`` and ``assignee_name``.

    Examples:
        - Use when: "Give laptop AT-1A2B to Dana" -> resolve both ids, then call.
        - Don't use when: someone else already holds it (use reassign_asset).

    Error Handling:
        - 409 "already has an open assignment" -> use reassign_asset.
        - 409 "is retired and cannot be assigned" -> the lifecycle status forbids it.
        - 404 -> unknown asset_id or person_id.
        - 403 -> viewer-role token.
    """
    body: dict[str, Any] = {"person_id": person_id}
    if note is not None:
        body["note"] = note
    return _dumps(
        await _request("POST", f"/assets/{asset_id}/assign", _caller(ctx), json_body=body)
    )


@mcp.tool(
    name="return_asset",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Return Asset to Stock",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def return_asset(
    ctx: Context,
    asset_id: Annotated[int, Field(description="Numeric asset id being handed back.", ge=1)],
) -> str:
    """Take an assigned asset back from its holder and return it to stock. Admin token required.

    Closes the open assignment (stamping ``returned_at``) and sets the asset's
    status to ``in_stock``. Use this at offboarding or whenever hardware comes
    back without going straight to someone else; if it is going directly to a
    new holder, ``reassign_asset`` does both halves in one transaction.

    Returns:
        str: JSON of the updated asset, now ``in_stock`` and with no assignee.

    Examples:
        - Use when: "Dana left, collect her laptop" -> return_asset per asset id.
        - Don't use when: the asset is going straight to another person
          (use reassign_asset so it is never briefly free).

    Error Handling:
        - 409 "has no open assignment to return" -> it is already in stock.
        - 403 -> viewer-role token.
    """
    return _dumps(await _request("POST", f"/assets/{asset_id}/return", _caller(ctx)))


@mcp.tool(
    name="reassign_asset",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Reassign Asset to a Different Person",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
async def reassign_asset(
    ctx: Context,
    asset_id: Annotated[int, Field(description="Numeric asset id to hand over.", ge=1)],
    person_id: Annotated[int, Field(description="Person id of the new holder.", ge=1)],
    note: Annotated[
        str | None, Field(default=None, description="Optional handover note.")
    ] = None,
) -> str:
    """Hand an already-assigned asset directly to a different person. Admin token required.

    Equivalent to return-then-assign but in one transaction, so the asset is
    never briefly unassigned and the history reads as a clean chain (a
    ``return`` entry followed by an ``assign`` entry). Requires an open
    assignment: for an asset sitting in stock use ``assign_asset``, and passing
    the current holder's id is refused as a no-op.

    Returns:
        str: JSON of the updated asset with the new ``assigned_to`` /
        ``assignee_name``.

    Examples:
        - Use when: "Move Dana's monitor to Sam" -> asset_id, person_id=<Sam>.
        - Don't use when: the asset is unassigned (use assign_asset).

    Error Handling:
        - 409 "no open assignment" -> use assign_asset instead.
        - 409 on the same holder -> nothing to change.
        - 404 -> unknown asset_id or person_id.
        - 403 -> viewer-role token.
    """
    body: dict[str, Any] = {"person_id": person_id}
    if note is not None:
        body["note"] = note
    return _dumps(
        await _request("POST", f"/assets/{asset_id}/reassign", _caller(ctx), json_body=body)
    )


# --------------------------------------------------------------------------- #
# People
# --------------------------------------------------------------------------- #


@mcp.tool(
    name="search_people",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Search People",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def search_people(
    ctx: Context,
    q: Annotated[
        str | None,
        Field(
            default=None,
            description="Free-text search over name and email, e.g. 'dana' or '@example.com'.",
            max_length=200,
        ),
    ] = None,
    contract_type: Annotated[
        ContractType | None, Field(default=None, description="Employment type filter.")
    ] = None,
    department: Annotated[
        str | None,
        Field(
            default=None,
            description="Exact department match, e.g. 'Engineering'.",
            max_length=100,
        ),
    ] = None,
    page: Annotated[int, Field(default=1, description="1-based page number.", ge=1)] = 1,
    per_page: Annotated[
        int, Field(default=25, description="Results per page (1-200).", ge=1, le=200)
    ] = 25,
) -> str:
    """Search the people directory; the way to turn a person's name into the id other tools need.

    ``assign_asset``, ``reassign_asset`` and ``search_assets(assigned_to=...)``
    all take a numeric person id — start here. Results are trimmed to
    identifying fields; ``get_person`` returns the full record.

    Returns:
        str: JSON object
        {
            "total": int, "count": int, "page": int, "per_page": int,
            "has_more": bool, "next_page": int (omitted on the last page),
            "people": [{"id": int, "full_name": str, "email": str,
                        "contract_type": str, "department": str, "title": str,
                        "location_name": str, "is_active": bool, "source": str}]
        }
        Null fields are omitted.

    Examples:
        - Use when: "What has Dana Ruiz got?" -> q="Dana Ruiz", then search_assets(assigned_to=id).
        - Use when: "List all contractors" -> contract_type="contractor".
        - Don't use when: you need someone's full profile (use get_person).

    Error Handling:
        - 401/403 -> token problem; run check_connection.
    """
    payload = await _request(
        "GET",
        "/people",
        _caller(ctx),
        params={
            "q": q,
            "contract_type": contract_type,
            "department": department,
            "page": page,
            "per_page": per_page,
        },
    )
    return _dumps(_page(payload, "people", PERSON_SUMMARY_FIELDS))


@mcp.tool(
    name="get_person",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Get Person",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def get_person(
    ctx: Context,
    person_id: Annotated[
        int, Field(description="Numeric person id (the 'id' from search_people).", ge=1)
    ],
) -> str:
    """Fetch one person's full directory record.

    Adds what ``search_people`` trims: notes, the location id, the connector
    origin (``source``/``external_id``) and timestamps. To see what they
    currently hold, call ``search_assets`` with ``assigned_to=<person_id>``.

    Returns:
        str: JSON object
        {"id": int, "full_name": str, "email": str, "contract_type": str,
         "department": str, "title": str, "location_id": int,
         "location_name": str, "notes": str, "is_active": bool,
         "source": str, "external_id": str,
         "created_at": ISO-8601, "updated_at": ISO-8601}
        Null fields are omitted.

    Examples:
        - Use when: "What's Sam's department and email?" -> get_person.
        - Don't use when: you only have a name (search_people first).

    Error Handling:
        - 404 -> "Person <id> not found."
    """
    return _dumps(await _request("GET", f"/people/{person_id}", _caller(ctx)))


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #


@mcp.tool(
    name="get_dashboard_stats",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Get Dashboard Statistics",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def get_dashboard_stats(ctx: Context) -> str:
    """Get inventory totals, per-category counts, the EOL forecast and recent activity.

    One call answers most "how many / what's expiring / what changed" questions
    without paging through assets. Counts come straight from the app's dashboard,
    so they always agree with the UI.

    Returns:
        str: JSON object
        {
            "assets": {"total": int, "assigned": int, "in_stock": int,
                       "in_repair": int, "retired": int,
                       "expiring_within_90_days": int, "past_end_of_life": int},
            "license_renewals_within_90_days": int,
            "assets_by_category": [{"name": str, "count": int}],
            "end_of_life_by_year": [{"year": int, "count": int}],
            "end_of_life_overdue": int,
            "recent_activity": [{"id": int, "created_at": ISO-8601, "actor": str,
                                 "action": str, "entity_type": str,
                                 "entity_id": int, "diff": {...}}]
        }

    Examples:
        - Use when: "How many laptops do we have?" -> read assets_by_category.
        - Use when: "What's going end-of-life next year?" -> end_of_life_by_year.
        - Don't use when: you need the individual assets behind a number
          (use search_assets with the matching filter).
    """
    return _dumps(await _request("GET", "/stats", _caller(ctx)))


# --------------------------------------------------------------------------- #
# Lost / stolen reports
# --------------------------------------------------------------------------- #


@mcp.tool(
    name="list_stolen_reports",
    structured_output=False,
    annotations=ToolAnnotations(
        title="List Lost/Stolen Device Reports",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def list_stolen_reports(
    ctx: Context,
    page: Annotated[int, Field(default=1, description="1-based page number.", ge=1)] = 1,
    per_page: Annotated[
        int, Field(default=25, description="Reports per page (1-200).", ge=1, le=200)
    ] = 25,
) -> str:
    """List lost/stolen device reports, newest first, including already-dismissed ones.

    Reports are filed anonymously by whoever scans an asset's public QR label, so
    they arrive without an account behind them. Each row carries a ``status`` of
    ``open`` or ``dismissed`` — filter on that to see what still needs handling,
    then close them with ``dismiss_stolen_report``. Requires an admin-role token:
    the reports endpoints are admin-only even for reading.

    Returns:
        str: JSON object
        {
            "total": int, "count": int, "page": int, "per_page": int,
            "has_more": bool, "next_page": int (omitted on the last page),
            "reports": [{"id": int, "asset_id": int, "asset_tag": str,
                         "asset_name": str, "reported_at": ISO-8601,
                         "reporter_name": str, "reporter_email": str,
                         "reporter_phone": str, "status": "open"|"dismissed",
                         "dismissed_at": ISO-8601, "dismissed_by": str,
                         "notes": str, "created_at": ISO-8601}]
        }
        Null fields are omitted, so an open report simply has no
        ``dismissed_at``/``dismissed_by`` keys.

    Examples:
        - Use when: "Any devices reported found or stolen?" -> list and filter status=="open".
        - Use when: "Who reported AT-1A2B?" -> read reporter_* on the matching row.

    Error Handling:
        - 403 -> a viewer-role token cannot read reports at all; use an admin token.
    """
    payload = await _request(
        "GET", "/reports", _caller(ctx), params={"page": page, "per_page": per_page}
    )
    return _dumps(_page(payload, "reports"))


@mcp.tool(
    name="dismiss_stolen_report",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Dismiss Lost/Stolen Reports for an Asset",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def dismiss_stolen_report(
    ctx: Context,
    asset_id: Annotated[
        int,
        Field(
            description=(
                "Numeric ASSET id (not a report id) — every open report for that asset is "
                "closed at once. Take it from the 'asset_id' field of list_stolen_reports."
            ),
            ge=1,
        ),
    ],
) -> str:
    """Close every open lost/stolen report for one asset and clear its warning banner.

    Dismissal is per asset, not per report: the API closes all open reports for
    the given asset in one go and removes the flag from the asset's page. The
    reports stay in the history with ``status="dismissed"`` and a record of who
    dismissed them. Safe to repeat — an asset with nothing open is a no-op.
    Requires an admin-role API token.

    Args:
        asset_id (int): The asset whose open reports should be closed.

    Returns:
        str: JSON object ``{"dismissed": true, "asset_id": int}``. The API
        itself returns 204 No Content.

    Examples:
        - Use when: "The stolen MacBook turned up, clear the alert" -> asset_id.
        - Don't use when: you want to add follow-up notes — that is a separate
          per-report endpoint this server does not expose.

    Error Handling:
        - 404 -> unknown asset_id.
        - 403 -> viewer-role token; dismissing requires admin.
    """
    await _request("POST", f"/reports/assets/{asset_id}/dismiss", _caller(ctx))
    return _dumps({"dismissed": True, "asset_id": asset_id})


# --------------------------------------------------------------------------- #
# Transport: auth guard + mounting
# --------------------------------------------------------------------------- #

_AUTH_HINT = (
    "Sign in with OAuth (claude.ai / Claude Desktop do this for you when you add the "
    "connector), or send an Asset Manager API token as 'Authorization: Bearer <token>' "
    "with every request to /mcp. Create one under Admin -> API tokens: an admin-role "
    "token allows writes, a viewer-role token makes the connector read-only."
)


class _McpAuthGuard:
    """ASGI wrapper that authenticates /mcp before the MCP machinery sees it.

    The token is checked by asking the app itself (``GET /api/v1/auth/me``),
    which runs the same ``current_actor`` path as every other bearer request,
    entered through ``_TrustedInProcess`` so OAuth access tokens resolve too:
    one code path for token lookup, expiry, and last-used bookkeeping. A session
    cookie cannot be used here — the header is mandatory — so /mcp is reachable
    only with a real API token or OAuth access token.

    On success the caller (target app, self-call host, and the untouched
    Authorization header) is placed in the request scope for the tools to pick
    up, so nothing about a request leaks into module state.
    """

    def __init__(
        self,
        mcp_app: Any,
        app: FastAPI,
        base_url: str,
        resource_metadata_url: str,
        origin: str,
    ) -> None:
        self._mcp_app = mcp_app
        self._app = _TrustedInProcess(app)
        self._base_url = base_url
        self._resource_metadata_url = resource_metadata_url
        self._origin = origin

    def _unauthorized(self, detail: str):
        # RFC 9728: the resource_metadata pointer is how an MCP client discovers
        # that this endpoint can be reached with OAuth at all. claude.ai and
        # Claude Desktop only offer OAuth when a 401 carries it, so this header
        # is the entire entry point to app/web/oauth.py.
        return _problem_response(
            401,
            f"{detail} {_AUTH_HINT}",
            headers={
                "WWW-Authenticate": (
                    f'Bearer resource_metadata="{self._resource_metadata_url}"'
                )
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Origin is only sent by browsers; absent is fine (server-to-server
        # clients), present must be ours. Checked before anything else so a
        # foreign page learns nothing about tokens.
        origins = Headers(scope=scope).getlist("origin")
        if origins and (len(origins) > 1 or not self._origin or origins[0] != self._origin):
            await _problem_response(
                403, "Origin not allowed for this MCP endpoint."
            )(scope, receive, send)
            return

        if scope["method"] != "POST":
            # Stateless + JSON responses means there is no server-initiated
            # channel to hang a GET stream on and no session for DELETE to end,
            # so the spec's answer is 405 rather than a connection left open.
            await _problem_response(
                405,
                "Only POST is supported on /mcp: this MCP endpoint is stateless and "
                "answers each JSON-RPC request inline.",
                headers={"Allow": "POST"},
            )(scope, receive, send)
            return

        authorization = Headers(scope=scope).get("authorization", "")
        if not authorization.lower().startswith("bearer ") or not authorization[7:].strip():
            await self._unauthorized("Missing bearer token.")(scope, receive, send)
            return

        caller = Caller(app=self._app, base_url=self._base_url, authorization=authorization)
        async with _api_client(caller) as client:
            response = await client.get("/auth/me")
        if response.status_code != 200:
            await self._unauthorized(
                _problem_detail(response) or "Invalid or expired API token."
            )(scope, receive, send)
            return

        scope.setdefault("state", {})[CALLER_SCOPE_KEY] = caller
        await self._mcp_app(scope, receive, send)


def mount_mcp(app: FastAPI, settings: Settings) -> None:
    """Serve the MCP endpoint at /mcp on ``app``. Called only when MCP_ENABLED.

    Stateless + JSON responses: no session is kept between requests, so the
    endpoint works unchanged across several uvicorn workers behind a proxy.
    The session manager needs a running task group, so it is parked on
    ``app.state`` for the app's lifespan to enter (see ``app/main.py``).
    """
    mcp_app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=True,
        stateless_http=True,
        # The SDK's DNS-rebinding protection is a localhost-only allowlist, which
        # would reject the deployment's real Host. Host checking is the job of
        # ALLOWED_HOSTS/TrustedHostMiddleware here and Origin is validated by
        # _McpAuthGuard against Settings.mcp_origin; every request also needs a token.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.state.mcp_session_manager = mcp.session_manager
    # Imported here so the OAuth router and the MCP endpoint stay one feature
    # behind one env var (see app/main.py).
    from app.web.oauth import resource_metadata_url

    # A plain Route (not a Mount) so the connector URL is exactly "/mcp": a
    # mount would only match "/mcp/" and redirect the POST.
    app.router.routes.append(
        Route(
            MCP_PATH,
            endpoint=_McpAuthGuard(
                mcp_app,
                app,
                f"http://{self_call_host(settings)}",
                resource_metadata_url(),
                settings.mcp_origin,
            ),
        )
    )
