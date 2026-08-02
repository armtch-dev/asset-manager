"""Tests for the standalone MCP server in ``mcp-server/``.

The MCP server is a separate installable package (``asset-manager-mcp``) that
talks to a *deployed* instance over HTTP — it shares no code with ``app/``. So
these tests never touch the FastAPI app or the database: they point the server's
httpx client at an ``httpx.MockTransport`` and assert on the request it builds
and the response it renders.

The package is importable either from an editable install
(``pip install -e ./mcp-server``) or straight from the source tree via the
``sys.path`` entry below.
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

MCP_SRC = Path(__file__).resolve().parent.parent / "mcp-server" / "src"
if str(MCP_SRC) not in sys.path:
    sys.path.insert(0, str(MCP_SRC))

pytest.importorskip("mcp", reason="the MCP SDK is a dev-only dependency of mcp-server/")

from asset_manager_mcp import server as mcp_server  # noqa: E402

BASE_URL = "https://assets.example.test"
TOKEN = "test-token-value"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ASSET_MANAGER_URL", BASE_URL)
    monkeypatch.setenv("ASSET_MANAGER_TOKEN", TOKEN)


@pytest.fixture()
def api(monkeypatch):
    """Install a MockTransport and hand back the list of captured requests."""
    captured: list[httpx.Request] = []

    def install(handler):
        def wrapped(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return handler(request)

        monkeypatch.setattr(mcp_server, "_TRANSPORT", httpx.MockTransport(wrapped))
        return captured

    return install


def problem(status: int, detail: str) -> httpx.Response:
    """A response shaped like the app's problem+json error handler."""
    return httpx.Response(
        status,
        json={"type": "about:blank", "title": "Forbidden", "status": status, "detail": detail},
        headers={"content-type": "application/problem+json"},
    )


def call(name: str, arguments: dict | None = None) -> str:
    """Invoke a tool through the server and return its text content."""
    result = asyncio.run(mcp_server.mcp.call_tool(name, arguments or {}))
    assert not result.is_error, result.content
    return result.content[0].text


def tools() -> dict:
    return {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}


# --------------------------------------------------------------------------- #
# Tool surface
# --------------------------------------------------------------------------- #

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


def test_server_exposes_the_expected_tools():
    assert set(tools()) == EXPECTED_TOOLS


def test_every_tool_is_documented_and_annotated():
    for name, tool in tools().items():
        assert tool.description, f"{name} has no description"
        assert len(tool.description) > 120, f"{name}'s description is too thin to be useful"
        assert tool.annotations is not None, f"{name} has no annotations"
        assert tool.annotations.title, f"{name} has no human-readable title"
        # Read-only vs. write is the distinction clients surface to users.
        assert tool.annotations.read_only_hint is (name not in WRITE_TOOLS), name
        assert tool.annotations.destructive_hint is False, name


def test_search_assets_schema_declares_documented_filters():
    schema = tools()["search_assets"].input_schema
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
    status_enum = properties["status"]["anyOf"][0]["enum"]
    assert status_enum == ["in_stock", "assigned", "in_repair", "retired", "disposed", "lost"]
    assert properties["per_page"]["maximum"] == 200


def test_write_tools_require_their_key_arguments():
    required = {name: set(tools()[name].input_schema.get("required", [])) for name in WRITE_TOOLS}
    assert required["create_asset"] == {"name", "category_id"}
    assert required["assign_asset"] == {"asset_id", "person_id"}
    assert required["reassign_asset"] == {"asset_id", "person_id"}
    assert required["return_asset"] == {"asset_id"}
    assert required["update_asset"] == {"asset_id"}
    assert required["dismiss_stolen_report"] == {"asset_id"}


def test_update_asset_documents_custom_fields_replacement():
    description = tools()["update_asset"].input_schema["properties"]["custom_fields"]["description"]
    assert "REPLACES" in description and "not merged" in description


# --------------------------------------------------------------------------- #
# Request building
# --------------------------------------------------------------------------- #


def test_search_assets_round_trips_filters_and_parses_results(api):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": 7,
                        "asset_tag": "AT-1A2B3C4D",
                        "name": "MacBook Pro 14",
                        "category_id": 1,
                        "category_name": "Laptop",
                        "status": "assigned",
                        "condition": None,
                        "brand": "Apple",
                        "model": None,
                        "serial_number": "C02XK1",
                        "location_name": "Berlin",
                        "company_name": None,
                        "assigned_to": 3,
                        "assignee_name": "Dana Ruiz",
                        "end_of_life_date": "2029-01-01",
                        "source": "manual",
                        "updated_at": "2026-05-01T10:00:00Z",
                        "cost": 2399.0,
                        "notes": "verbose field trimmed from list results",
                    }
                ],
                "page": 1,
                "per_page": 25,
                "total": 60,
            },
        )

    captured = api(handler)
    payload = json.loads(
        call(
            "search_assets",
            {"q": "macbook", "status": "assigned", "category_id": 1, "per_page": 25},
        )
    )

    request = captured[0]
    assert request.method == "GET"
    assert request.url.path == "/api/v1/assets"
    params = dict(request.url.params)
    assert params["q"] == "macbook"
    assert params["status"] == "assigned"
    assert params["category_id"] == "1"
    assert params["per_page"] == "25"
    assert params["sort"] == "-updated_at"
    # Unset optional filters are dropped rather than sent as empty strings.
    assert "assigned_to" not in params and "brand" not in params
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"

    assert payload["total"] == 60
    assert payload["count"] == 1
    assert payload["has_more"] is True
    assert payload["next_page"] == 2
    asset = payload["assets"][0]
    assert asset["asset_tag"] == "AT-1A2B3C4D"
    assert asset["assignee_name"] == "Dana Ruiz"
    # Nulls stripped, and list results are trimmed to the summary columns.
    assert "condition" not in asset and "model" not in asset
    assert "cost" not in asset and "notes" not in asset


def test_last_page_reports_no_more_results(api):
    api(
        lambda request: httpx.Response(
            200, json={"items": [], "page": 3, "per_page": 25, "total": 50}
        )
    )
    payload = json.loads(call("search_assets", {"page": 3}))
    assert payload["has_more"] is False
    assert "next_page" not in payload  # nulls are stripped from every response


def test_base_url_normalization_tolerates_slash_and_api_prefix(api, monkeypatch):
    monkeypatch.setenv("ASSET_MANAGER_URL", f"{BASE_URL}/api/v1/")
    captured = api(lambda request: httpx.Response(200, json={"id": 3, "full_name": "Dana Ruiz"}))
    call("get_person", {"person_id": 3})
    assert str(captured[0].url) == f"{BASE_URL}/api/v1/people/3"


def test_get_asset_can_merge_history(api):
    def handler(request):
        if request.url.path.endswith("/history"):
            return httpx.Response(
                200,
                json={
                    "assignments": [
                        {"id": 1, "asset_id": 7, "person_id": 3, "person_name": "Dana Ruiz",
                         "assigned_at": "2026-01-05T09:00:00Z", "returned_at": None,
                         "assigned_by": "admin@example.com", "note": None}
                    ],
                    "audit": [],
                },
            )
        return httpx.Response(200, json={"id": 7, "asset_tag": "AT-1A2B3C4D", "notes": None})

    captured = api(handler)
    payload = json.loads(call("get_asset", {"asset_id": 7, "include_history": True}))
    assert [request.url.path for request in captured] == [
        "/api/v1/assets/7",
        "/api/v1/assets/7/history",
    ]
    assert payload["assignments"][0]["person_name"] == "Dana Ruiz"
    assert "returned_at" not in payload["assignments"][0]
    assert "notes" not in payload


def test_create_asset_sends_only_supplied_fields(api):
    captured = api(lambda request: httpx.Response(201, json={"id": 12, "asset_tag": "AT-9Z"}))
    call("create_asset", {"name": "MacBook Pro 14", "category_id": 1, "brand": "Apple"})
    body = json.loads(captured[0].content)
    assert captured[0].method == "POST"
    assert captured[0].url.path == "/api/v1/assets"
    assert body == {
        "name": "MacBook Pro 14",
        "category_id": 1,
        "brand": "Apple",
        "status": "in_stock",
        "currency": "USD",
        "custom_fields": {},
    }


def test_update_asset_is_a_partial_patch(api):
    captured = api(lambda request: httpx.Response(200, json={"id": 7, "status": "in_repair"}))
    call("update_asset", {"asset_id": 7, "status": "in_repair"})
    assert captured[0].method == "PATCH"
    assert json.loads(captured[0].content) == {"status": "in_repair"}


def test_update_asset_without_any_field_is_rejected_locally(api):
    captured = api(lambda request: httpx.Response(200, json={}))
    with pytest.raises(Exception, match="Nothing to update"):
        asyncio.run(mcp_server.mcp.call_tool("update_asset", {"asset_id": 7}))
    assert captured == []


def test_assign_asset_posts_person_and_note(api):
    captured = api(lambda request: httpx.Response(200, json={"id": 7, "assigned_to": 3}))
    call("assign_asset", {"asset_id": 7, "person_id": 3, "note": "onboarding"})
    assert captured[0].url.path == "/api/v1/assets/7/assign"
    assert json.loads(captured[0].content) == {"person_id": 3, "note": "onboarding"}


def test_return_and_reassign_hit_their_own_endpoints(api):
    captured = api(lambda request: httpx.Response(200, json={"id": 7}))
    call("return_asset", {"asset_id": 7})
    call("reassign_asset", {"asset_id": 7, "person_id": 9})
    assert [request.url.path for request in captured] == [
        "/api/v1/assets/7/return",
        "/api/v1/assets/7/reassign",
    ]
    assert json.loads(captured[1].content) == {"person_id": 9}


def test_lookups_are_fetched_in_one_pass(api):
    bodies = {
        "/api/v1/categories": [{"id": 1, "name": "Laptop", "is_computer": True,
                                "created_at": "2026-01-01T00:00:00Z"}],
        "/api/v1/locations": [{"id": 2, "name": "Berlin"}],
        "/api/v1/vendors": [{"id": 3, "name": "Apple", "contact": None, "url": None}],
        "/api/v1/companies": [{"id": 4, "name": "ACME", "notes": None}],
    }
    captured = api(lambda request: httpx.Response(200, json=bodies[request.url.path]))
    payload = json.loads(call("list_categories_and_lookups"))
    assert sorted(request.url.path for request in captured) == sorted(bodies)
    assert payload["categories"] == [{"id": 1, "name": "Laptop", "is_computer": True}]
    assert payload["vendors"] == [{"id": 3, "name": "Apple"}]


def test_dismiss_stolen_report_targets_the_asset_and_handles_204(api):
    captured = api(lambda request: httpx.Response(204))
    payload = json.loads(call("dismiss_stolen_report", {"asset_id": 7}))
    assert captured[0].method == "POST"
    assert captured[0].url.path == "/api/v1/reports/assets/7/dismiss"
    assert payload == {"dismissed": True, "asset_id": 7}


def test_check_connection_reports_role_without_leaking_the_token(api):
    api(lambda request: httpx.Response(
        200, json={"kind": "token", "id": 2, "label": "mcp", "role": "viewer"}
    ))
    payload = json.loads(call("check_connection"))
    assert payload == {
        "base_url": f"{BASE_URL}/api/v1",
        "kind": "token",
        "id": 2,
        "label": "mcp",
        "role": "viewer",
        "can_write": False,
    }
    assert TOKEN not in json.dumps(payload)


# --------------------------------------------------------------------------- #
# Error mapping
# --------------------------------------------------------------------------- #


def test_viewer_token_403_becomes_a_readable_tool_error(api):
    api(lambda request: problem(403, "Admin role required for this operation."))
    with pytest.raises(Exception) as excinfo:
        asyncio.run(mcp_server.mcp.call_tool("create_asset", {"name": "X", "category_id": 1}))
    message = str(excinfo.value)
    assert "Admin role required for this operation." in message
    assert "admin-role API token" in message
    assert "viewer-role" in message
    assert TOKEN not in message


def test_401_points_at_the_token_env_var(api):
    api(lambda request: problem(401, "Invalid or expired API token."))
    with pytest.raises(Exception, match="ASSET_MANAGER_TOKEN"):
        asyncio.run(mcp_server.mcp.call_tool("search_assets", {}))


def test_409_suggests_the_right_assignment_tool(api):
    api(lambda request: problem(409, "Asset AT-1A2B3C4D already has an open assignment."))
    with pytest.raises(Exception) as excinfo:
        asyncio.run(mcp_server.mcp.call_tool("assign_asset", {"asset_id": 7, "person_id": 3}))
    assert "already has an open assignment" in str(excinfo.value)
    assert "reassign" in str(excinfo.value)


def test_422_validation_errors_are_surfaced(api):
    api(lambda request: httpx.Response(
        422,
        json={
            "type": "about:blank", "title": "Unprocessable Entity", "status": 422,
            "detail": "Request validation failed.",
            "errors": [{"loc": ["body", "category_id"], "msg": "Input should be a valid integer"}],
        },
        headers={"content-type": "application/problem+json"},
    ))
    with pytest.raises(Exception) as excinfo:
        asyncio.run(mcp_server.mcp.call_tool("create_asset", {"name": "X", "category_id": 1}))
    assert "Request validation failed." in str(excinfo.value)
    assert "category_id" in str(excinfo.value)


def test_404_tells_the_model_how_to_re_resolve_the_id(api):
    api(lambda request: problem(404, "Asset 999 not found."))
    with pytest.raises(Exception, match="search_assets"):
        asyncio.run(mcp_server.mcp.call_tool("get_asset", {"asset_id": 999}))


def test_unreachable_host_names_the_url_env_var(api):
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    api(handler)
    with pytest.raises(Exception, match="ASSET_MANAGER_URL"):
        asyncio.run(mcp_server.mcp.call_tool("get_dashboard_stats", {}))


def test_timeout_is_reported_as_such(api):
    def handler(request):
        raise httpx.ReadTimeout("too slow", request=request)

    api(handler)
    with pytest.raises(Exception, match="did not respond within 30s"):
        asyncio.run(mcp_server.mcp.call_tool("get_dashboard_stats", {}))


def test_missing_configuration_explains_the_setup(monkeypatch):
    monkeypatch.delenv("ASSET_MANAGER_TOKEN")
    with pytest.raises(Exception, match="Admin -> API tokens"):
        asyncio.run(mcp_server.mcp.call_tool("get_dashboard_stats", {}))

    monkeypatch.delenv("ASSET_MANAGER_URL")
    with pytest.raises(Exception, match="ASSET_MANAGER_URL is not set"):
        asyncio.run(mcp_server.mcp.call_tool("get_dashboard_stats", {}))


def test_non_json_body_hints_at_a_misconfigured_url(api):
    api(lambda request: httpx.Response(200, text="<html>login</html>"))
    with pytest.raises(Exception, match="non-JSON body"):
        asyncio.run(mcp_server.mcp.call_tool("get_dashboard_stats", {}))


def test_console_script_entry_point_is_importable():
    from asset_manager_mcp.server import main

    assert callable(main)
