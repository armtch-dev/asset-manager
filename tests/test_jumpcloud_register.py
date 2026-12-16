"""Synthetic JumpCloud Assets responses; never contact a tenant."""

import httpx
import pytest

from app.integrations import base
from app.integrations.jumpcloud import JumpCloudConnector
from app.integrations.jumpcloud_assets import AssetRegister

CONFIG = {"id": "c", "label": "Status", "scope": "Device", "default": True, "mandatory": False}
OPTION = {"id": "opt", "value": "Stock", "editable": False}
ASSET = {"id": "stock", "fields": {"Status": {"editable": False, "value": None}}}
EVENT = {
    "eventType": "ASSET_HISTORY_EVENT_TYPE_UPDATE_FIELDS",
    "occurredAt": "2026-01-02T10:00:00Z",
    "actionSource": "ACTION_SOURCE_SYSTEM",
    "actor": {"type": "ACTOR_TYPE_SYSTEM", "name": "System"},
    "changedFields": [{"label": "RAM", "oldValue": {"value": 0}, "newValue": {"value": 8}}],
}


@pytest.fixture
def feed(monkeypatch):
    replies, calls = [], []
    monkeypatch.setattr(base.time, "sleep", lambda _: None)

    def respond(request):
        assert request.method == "GET"
        assert request.headers["x-api-key"] == "test-key"
        assert request.headers["x-org-id"] == "org"
        assert request.headers["accept"] == "application/json"
        calls.append((request.url.path.removeprefix("/api/v2/assets/"), dict(request.url.params)))
        reply = replies.pop(0)
        return httpx.Response(reply) if isinstance(reply, int) else httpx.Response(200, json=reply)

    with (
        httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(respond)) as client,
        JumpCloudConnector(client)._http() as http,
    ):
        yield AssetRegister(http, {"api_key": "test-key", "org_id": "org"}), replies, calls


def page(*rows, total=None):
    return {"results": rows, "totalCount": len(rows) if total is None else total}


def test_discovery_keeps_duplicate_labels_and_rereads_options(feed):
    register, replies, calls = feed
    configs = [CONFIG, {**CONFIG, "id": "b", "scope": "Common"}]
    renamed = {**OPTION, "value": "In stock"}
    replies.extend([page(*configs), page(OPTION), page(renamed)])
    assert register.configurations() == configs
    assert register.options("c") == [OPTION]
    assert register.options("c") == [renamed]
    assert calls == [("field-configurations", {})] + [("field-configurations/c/select-options", {})] * 2


@pytest.mark.parametrize("kind", ["devices", "accessories", "locations"])
def test_projection_pagination_and_detail_keep_original_shapes(feed, kind):
    register, replies, calls = feed
    fields = {
        "Encrypted": {"editable": False, "value": False},
        "Purchase Cost": {"editable": True, "value": {"amount": 0, "currency": "USD"}},
        "Status": {"editable": True, "value": {"id": "opt", "name": "Stock"}},
    }
    item = {"id": "linked", "fields": fields, "extra": "preserved"}
    if kind == "devices":
        item["jcSystemId"] = "sys-1"
    replies.extend([page(ASSET, total=2), page(item, total=2), item])
    rows = register.inventory(kind, list(fields))
    assert rows == [ASSET, item]
    assert rows[1]["fields"]["Encrypted"]["value"] is False
    assert register.detail(kind, "linked") == item
    assert calls == [
        (kind, {"limit": "100", "skip": str(i), "fields": ",".join(fields)}) for i in range(2)
    ] + [(f"{kind}/linked", {})]


def test_summary_by_system_is_not_detail_and_only_summary_allows_404(feed):
    register, replies, calls = feed
    summary = {
        "id": "stock", "connectedAccessoryCount": 0, "assetStatus": {"id": "o", "name": "New"},
        "purchaseCost": {"amount": 0, "currency": "USD"},
        "warrantyExpiredDate": "2028-01-01", "deployedDate": "2026-01-01T00:00:00Z",
    }
    replies.extend([503, summary, 404, 403, 404])
    assert register.summary("sys") == summary
    assert register.summary("sys") is None
    with pytest.raises(httpx.HTTPStatusError):
        register.summary("sys")
    with pytest.raises(httpx.HTTPStatusError):
        register.detail("devices", "stock")
    assert calls[:4] == [("devices/jc-system/sys", {})] * 4


@pytest.mark.parametrize("second", [
    page(ASSET, total=2), page(total=2), page({**ASSET, "id": "other"}, total=3),
    {"results": []}, page(total=True), page(ASSET, total=0), 403,
])
def test_incomplete_inventory_never_returns_a_partial_list(feed, second):
    register, replies, _ = feed
    replies.extend([page(ASSET, total=2), second])
    with pytest.raises((ValueError, httpx.HTTPStatusError)):
        register.inventory("devices", ["Status"])


@pytest.mark.parametrize(("method", "args", "payload"), [
    ("configurations", (), {"results": []}),
    ("configurations", (), page(CONFIG, total=2)),
    ("configurations", (), page({**CONFIG, "mandatory": 1})),
    ("options", ("c",), page(OPTION, OPTION)),
    ("options", ("c",), page({**OPTION, "editable": None})),
    ("inventory", ("devices", []), page({**ASSET, "jcSystemId": " "})),
    ("inventory", ("devices", []), page({**ASSET, "id": "../path"})),
    ("detail", ("devices", "other"), ASSET),
    ("detail", ("devices", "stock"), {**ASSET, "fields": {"A": {"editable": True}}}),
    ("detail", ("devices", "stock"), {**ASSET, "fields": {"A": {"value": 0}}}),
    ("summary", ("sys",), {"id": "a"}),
    ("summary", ("sys",), {"id": "a", "connectedAccessoryCount": False}),
    ("summary", ("sys",), {"id": "a", "connectedAccessoryCount": 0, "assetStatus": {}}),
    ("history", ("devices", "a"), page({**EVENT, "actor": {}})),
    ("history", ("devices", "a"), page({**EVENT, "changedFields": [None]})),
])
def test_reject_invalid_contract(feed, method, args, payload):
    register, replies, _ = feed
    replies.append(payload)
    with pytest.raises(ValueError):
        getattr(register, method)(*args)


def test_history_has_no_event_id_and_repeated_pages_are_rejected(feed):
    register, replies, calls = feed
    newer = {**EVENT, "occurredAt": "2026-01-03T10:00:00Z"}
    replies.extend(page(e, total=2) for e in [newer, EVENT, EVENT, dict(reversed(EVENT.items()))])
    assert register.history("locations", "a") == [newer, EVENT]
    assert calls[1] == ("locations/a/history", {"limit": "100", "skip": "1"})
    with pytest.raises(ValueError):
        register.history("accessories", "a")


def test_unsafe_paths_rejected_before_request(feed):
    register, _, calls = feed
    for method, args in [
        (register.options, ("..",)), (register.summary, ("x?admin",)),
        (register.history, ("devices", "a%2Fb")), (register.detail, ("devices", "a/b")),
        (register.inventory, ("../other", [])), (register.inventory, ("devices", ["A,B"])),
    ]:
        with pytest.raises(ValueError):
            method(*args)
    assert not calls
