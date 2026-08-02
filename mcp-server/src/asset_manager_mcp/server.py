"""MCP server for a self-hosted Asset Manager instance.

Wraps the instance's REST API (``/api/v1``) as MCP tools over stdio. Configured
entirely by two environment variables:

``ASSET_MANAGER_URL``
    Base URL of the deployment, e.g. ``https://assets.example.com``. A trailing
    slash and a trailing ``/api/v1`` are both tolerated.
``ASSET_MANAGER_TOKEN``
    A static API token created under Admin -> API tokens, sent as a bearer
    token. The token's role decides what this server can do: a ``viewer`` token
    yields a read-only server (write tools surface the API's 403 verbatim), an
    ``admin`` token unlocks the write tools.

The token is only ever placed in an ``Authorization`` header; it is never
logged, echoed into an error message, or written to stdout (which stdio
transport reserves for the protocol).
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Annotated, Any, AsyncIterator, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

SERVER_NAME = "asset_manager_mcp"
SERVER_VERSION = "0.1.0"

URL_ENV_VAR = "ASSET_MANAGER_URL"
TOKEN_ENV_VAR = "ASSET_MANAGER_TOKEN"

API_PREFIX = "/api/v1"
REQUEST_TIMEOUT_SECONDS = 30.0

#: Asset statuses accepted by the API (``app/constants.py`` ASSET_STATUSES).
AssetStatus = Literal["in_stock", "assigned", "in_repair", "retired", "disposed", "lost"]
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

#: Test seam. When set, every request goes through this transport instead of the
#: network, which is how ``tests/test_mcp_server.py`` fakes the API. Production
#: code never assigns it.
_TRANSPORT: httpx.AsyncBaseTransport | None = None

mcp = MCPServer(
    SERVER_NAME,
    version=SERVER_VERSION,
    instructions=(
        "Tools for a self-hosted Asset Manager instance: IT hardware inventory, the people "
        "it is assigned to, and lost/stolen device reports. Start with "
        "list_categories_and_lookups to learn the category/location/vendor/company ids the "
        "other tools take, and search_assets or search_people to resolve names to ids. "
        "Write tools require an admin-role API token; with a viewer token they return a "
        "permission error and everything else still works."
    ),
)


# --------------------------------------------------------------------------- #
# HTTP plumbing
# --------------------------------------------------------------------------- #


def _base_url() -> str:
    """Normalized API root, e.g. ``https://assets.example.com/api/v1``.

    Tolerates a trailing slash and a pasted-in ``/api/v1`` suffix so operators
    cannot mis-configure the server in the two obvious ways.
    """
    raw = (os.environ.get(URL_ENV_VAR) or "").strip()
    if not raw:
        raise ToolError(
            f"{URL_ENV_VAR} is not set. Point it at your Asset Manager deployment, "
            "e.g. ASSET_MANAGER_URL=https://assets.example.com"
        )
    url = raw.rstrip("/")
    if url.endswith(API_PREFIX):
        url = url[: -len(API_PREFIX)]
    if not url.startswith(("http://", "https://")):
        raise ToolError(
            f"{URL_ENV_VAR} must start with http:// or https:// (got {url!r})."
        )
    return f"{url}{API_PREFIX}"


def _token() -> str:
    token = (os.environ.get(TOKEN_ENV_VAR) or "").strip()
    if not token:
        raise ToolError(
            f"{TOKEN_ENV_VAR} is not set. Create an API token in Asset Manager under "
            "Admin -> API tokens (it is shown once) and export it as "
            f"{TOKEN_ENV_VAR}. An admin-role token allows writes; a viewer-role token "
            "makes this server read-only."
        )
    return token


@asynccontextmanager
async def _api_client() -> AsyncIterator[httpx.AsyncClient]:
    """One configured, authenticated client. Credentials stay in the header."""
    async with httpx.AsyncClient(
        base_url=_base_url(),
        headers={
            "Authorization": f"Bearer {_token()}",
            "Accept": "application/json",
            "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}",
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
        transport=_TRANSPORT,
        follow_redirects=True,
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
            f"{detail} The API rejected {TOKEN_ENV_VAR}: it is wrong, revoked, or expired. "
            "Create a fresh token under Admin -> API tokens."
        )
    if status == 403:
        raise ToolError(
            f"{detail} This operation needs an admin-role API token; the configured "
            f"{TOKEN_ENV_VAR} is viewer-role, which is read-only. Read tools still work."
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
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> Any:
    """Send one API request and return the decoded body (None for 204s).

    Pass ``client`` to reuse a connection across several calls (see
    ``list_categories_and_lookups``); otherwise a client is opened per call.
    """
    if client is None:
        async with _api_client() as owned:
            return await _request(method, path, params=params, json_body=json_body, client=owned)

    try:
        response = await client.request(
            method,
            path,
            params={k: v for k, v in (params or {}).items() if v is not None},
            json=json_body,
        )
    except httpx.TimeoutException as exc:
        raise ToolError(
            f"Asset Manager did not respond within {REQUEST_TIMEOUT_SECONDS:.0f}s "
            f"({method} {path}). It may be down or unreachable from this machine."
        ) from exc
    except httpx.HTTPError as exc:
        raise ToolError(
            f"Could not reach Asset Manager at {_base_url()}: {type(exc).__name__}. "
            f"Check {URL_ENV_VAR} and that the instance is running."
        ) from exc

    _raise_for_status(response)
    if response.status_code == 204 or not response.content:
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise ToolError(
            f"Asset Manager returned a non-JSON body for {method} {path}. "
            f"Is {URL_ENV_VAR} pointing at the app and not at a proxy or login page?"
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
async def check_connection() -> str:
    """Verify the configured Asset Manager URL and API token, and report the token's role.

    Calls ``GET /api/v1/auth/me``. Use this first when a tool failed with a
    permission or connection error, or when you need to know up front whether
    writes are possible: the reported ``role`` is ``admin`` (all tools usable)
    or ``viewer`` (read-only; create/update/assign/return/reassign/dismiss will
    be refused with 403 by the server).

    Returns:
        str: JSON object ``{"base_url": str, "kind": "token"|"user", "id": int,
        "label": str, "role": "admin"|"viewer", "can_write": bool}``. The API
        token itself is never included.

    Error Handling:
        - Missing ASSET_MANAGER_URL / ASSET_MANAGER_TOKEN -> setup instructions.
        - Bad or revoked token -> "The API rejected ASSET_MANAGER_TOKEN...".
        - Unreachable host / timeout -> connection error naming the base URL.
    """
    actor = await _request("GET", "/auth/me")
    return _dumps(
        {
            "base_url": _base_url(),
            **actor,
            "can_write": actor.get("role") == "admin",
        }
    )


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
async def list_categories_and_lookups() -> str:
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
    keep = ("id", "name", "is_computer", "contact", "url", "notes")
    async with _api_client() as client:
        categories, locations, vendors, companies = await asyncio.gather(
            _request("GET", "/categories", client=client),
            _request("GET", "/locations", client=client),
            _request("GET", "/vendors", client=client),
            _request("GET", "/companies", client=client),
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
    q: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Free-text search over asset tag, name, serial number, brand and model "
                "(e.g. 'macbook', 'AT-1A2B3C4D', 'C02XK1'). Omit to browse with filters only."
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
        Field(default=None, description="Exact brand match, e.g. 'Apple'.", max_length=100),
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
                "Sort field, '-' prefix for descending. Useful: '-updated_at', 'name', "
                "'asset_tag', 'end_of_life_date', '-cost'."
            ),
        ),
    ] = "-updated_at",
    page: Annotated[int, Field(default=1, description="1-based page number.", ge=1)] = 1,
    per_page: Annotated[
        int, Field(default=25, description="Results per page (1-200).", ge=1, le=200)
    ] = 25,
) -> str:
    """Search and filter the hardware inventory; the main way to find assets and their ids.

    Every filter is ANDed. Results are trimmed to the columns that matter for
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
        - Don't use when: you already have an asset id and need full detail (use get_asset).

    Error Handling:
        - 401/403 -> token problem; run check_connection.
        - Unknown sort field -> the API's validation message is surfaced verbatim.
    """
    payload = await _request(
        "GET",
        "/assets",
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
    async with _api_client() as client:
        asset = await _request("GET", f"/assets/{asset_id}", client=client)
        if include_history:
            history = await _request("GET", f"/assets/{asset_id}/history", client=client)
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
                "Inventory tag. Leave unset to let the instance generate one "
                "(e.g. 'AT-1A2B3C4D'); must be unique if given."
            ),
            max_length=100,
        ),
    ] = None,
    serial_number: Annotated[
        str | None,
        Field(
            default=None,
            description="Manufacturer serial; must be unique if given.",
            max_length=200,
        ),
    ] = None,
    status: Annotated[
        AssetStatus,
        Field(
            default="in_stock",
            description="Initial lifecycle status. Use assign_asset to hand it to a person.",
        ),
    ] = "in_stock",
    condition: Annotated[
        AssetCondition | None, Field(default=None, description="Physical condition.")
    ] = None,
    brand: Annotated[
        str | None, Field(default=None, description="Brand, e.g. 'Apple'.", max_length=100)
    ] = None,
    model: Annotated[
        str | None, Field(default=None, description="Model, e.g. 'A2918'.", max_length=100)
    ] = None,
    purchase_date: Annotated[
        str | None, Field(default=None, description="Purchase date, 'YYYY-MM-DD'.")
    ] = None,
    cost: Annotated[
        float | None, Field(default=None, description="Purchase cost.", ge=0)
    ] = None,
    currency: Annotated[
        str, Field(default="USD", description="ISO currency code for 'cost'.", max_length=8)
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
        "POST", "/assets", json_body={k: v for k, v in payload.items() if v is not None}
    )
    return _dumps(created)


@mcp.tool(
    name="update_asset",
    structured_output=False,
    annotations=ToolAnnotations(
        title="Update Asset",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def update_asset(
    asset_id: Annotated[int, Field(description="Numeric asset id to update.", ge=1)],
    name: Annotated[
        str | None, Field(default=None, description="New name.", max_length=200)
    ] = None,
    category_id: Annotated[
        int | None, Field(default=None, description="New category id.", ge=1)
    ] = None,
    asset_tag: Annotated[
        str | None,
        Field(default=None, description="New inventory tag; must stay unique.", max_length=100),
    ] = None,
    serial_number: Annotated[
        str | None, Field(default=None, description="New serial; must stay unique.", max_length=200)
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
        str | None, Field(default=None, description="New brand.", max_length=100)
    ] = None,
    model: Annotated[
        str | None, Field(default=None, description="New model.", max_length=100)
    ] = None,
    purchase_date: Annotated[
        str | None, Field(default=None, description="'YYYY-MM-DD'.")
    ] = None,
    cost: Annotated[float | None, Field(default=None, description="New cost.", ge=0)] = None,
    currency: Annotated[
        str | None, Field(default=None, description="New currency code.", max_length=8)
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
                "REPLACES the whole custom_fields object — it is not merged key by key. "
                "To change one key, call get_asset first and send the merged dict; to "
                "leave custom fields alone, omit this parameter entirely."
            ),
        ),
    ] = None,
) -> str:
    """Partially update an asset. Only the parameters you pass are changed. Admin token required.

    Mirrors ``PATCH /api/v1/assets/{id}``: omitted parameters are left untouched,
    so this is a true partial update. The one field that does not behave
    incrementally is ``custom_fields``, which is written wholesale — read the
    current value with ``get_asset``, merge locally, and send the result.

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
    updated = await _request("PATCH", f"/assets/{asset_id}", json_body=body)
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
    return _dumps(await _request("POST", f"/assets/{asset_id}/assign", json_body=body))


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
    return _dumps(await _request("POST", f"/assets/{asset_id}/return"))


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
    return _dumps(await _request("POST", f"/assets/{asset_id}/reassign", json_body=body))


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
    return _dumps(await _request("GET", f"/people/{person_id}"))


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
async def get_dashboard_stats() -> str:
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
    return _dumps(await _request("GET", "/stats"))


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
    payload = await _request("GET", "/reports", params={"page": page, "per_page": per_page})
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
    await _request("POST", f"/reports/assets/{asset_id}/dismiss")
    return _dumps({"dismissed": True, "asset_id": asset_id})


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def main() -> None:
    """Run the server over stdio (the transport MCP desktop clients launch)."""
    mcp.run(transport="stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
