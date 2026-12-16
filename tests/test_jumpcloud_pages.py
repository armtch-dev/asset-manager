"""JumpCloud core snapshots fail closed; optional pages are all-or-nothing per path."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from threading import Barrier

import httpx
import pytest

from app.integrations import base, jumpcloud
from app.integrations.jumpcloud import DISK_INFO_PATH, SYSTEM_INFO_PATH, JumpCloudConnector

SYSTEMS = "/api/systems"
USERS = "/api/systemusers"
FIRST = "/api/v2/systems/a/associations"
SECOND = "/api/v2/systems/b/associations"
EDGE = {"to": {"type": "user", "id": "u"}}
DISK = {"system_id": "a", "disk_size": 2**30}

@pytest.fixture
def feed(monkeypatch):
    calls, sleeps = [], []
    monkeypatch.setattr(base.time, "sleep", sleeps.append)
    routes = {SYSTEMS: {"results": [{"_id": "a"}, {"_id": "b"}], "totalCount": 2}}

    def respond(request):
        assert request.method == "GET"
        path = request.url.path
        skip = int(request.url.params.get("skip", 0))
        calls.append((path, skip))
        assert len(calls) < 30, "paging did not terminate"
        reply = routes.get((path, skip), routes.get(path, []))
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(respond)) as client:
        yield JumpCloudConnector(client), routes, calls, sleeps

@pytest.mark.parametrize("flags, active, known", [
    ({"activated": True, "suspended": False}, True, True),
    ({"activated": False, "suspended": False}, False, True),
    ({"activated": True, "suspended": True}, False, True),
    ({"activated": True}, False, False), ({"suspended": False}, False, False),
    ({"activated": 1, "suspended": 0}, False, False),
    ({"activated": "true", "suspended": None}, False, False),
])
def test_activity_requires_explicit_booleans(feed, flags, active, known):
    connector, routes, _, _ = feed
    row = {"_id": "u", "email": "test@example.com", **flags}
    routes[USERS] = {"results": [row], "totalCount": 1}
    user, = connector.fetch_users({})
    assert user.is_active is active
    assert user.activity_known is known

@pytest.mark.parametrize("payload", [
    [], {}, {"totalCount": 0}, {"results": []}, {"results": {}, "totalCount": 0},
    {"results": [], "totalCount": -1}, {"results": [], "totalCount": False},
    {"results": [], "totalCount": "0"}, {"results": [], "totalCount": 1},
    {"results": [{"_id": "a"}], "totalCount": 0},
    {"results": [None], "totalCount": 1}, {"results": [{}], "totalCount": 1},
    {"results": [{"_id": " "}], "totalCount": 1}, {"results": [{"_id": 1}], "totalCount": 1},
    {"results": [{"_id": "a"}, {"_id": "a"}], "totalCount": 2},
])
def test_invalid_core_page_rejected_even_for_users_without_email(feed, payload):
    connector, routes, _, _ = feed
    routes[USERS] = payload
    with pytest.raises(ValueError):
        list(connector.fetch_users({}))
    assert USERS in connector.unavailable

@pytest.mark.parametrize("second", [
    {"results": [{"_id": "b"}], "totalCount": 3},
    {"results": [{"_id": "a"}], "totalCount": 2},
    {"results": [], "totalCount": 2},
    httpx.Response(503), httpx.ReadTimeout("unavailable"),
])
def test_broken_second_device_page_yields_no_snapshot(feed, second):
    connector, routes, calls, sleeps = feed
    routes[SYSTEMS] = {"results": [{"_id": "a"}], "totalCount": 2}
    routes[SYSTEMS, 1] = second
    with pytest.raises((ValueError, httpx.HTTPError)):
        next(connector.fetch_devices({}))
    attempts = 1 if isinstance(second, dict) else base.RETRY_ATTEMPTS
    assert calls.count((SYSTEMS, 1)) == attempts
    assert len(sleeps) == attempts - 1
    assert SYSTEMS in connector.unavailable

@pytest.mark.parametrize("failure", [
    httpx.Response(429), httpx.Response(503), httpx.ReadError("private"),
    httpx.Response(200, text="private"), {}, [None], [DISK],
])
def test_discard_incomplete_or_repeating_disk_pages(feed, monkeypatch, failure):
    connector, routes, calls, _ = feed
    monkeypatch.setattr(jumpcloud, "PAGE_SIZE", 1)
    routes[DISK_INFO_PATH, 0] = [DISK]
    routes[DISK_INFO_PATH, 1] = failure
    devices = list(connector.fetch_devices({}))
    assert devices[0].storage_gb is None
    assert (DISK_INFO_PATH, 2) not in calls
    warnings = connector.pop_warnings()
    assert warnings and "private" not in str(warnings)
    if failure == [DISK]:
        assert "disk_info" in warnings[0] and "repeated page" in warnings[0]
        assert "skip=1" in warnings[0]
    assert connector.unavailable == {DISK_INFO_PATH}
    routes[DISK_INFO_PATH, 1] = []
    assert next(connector.fetch_devices({})).storage_gb == 1
    assert connector.unavailable == set()

def test_bad_disk_does_not_stop_later_pages_or_poison_next_run(feed, monkeypatch):
    connector, routes, calls, _ = feed
    monkeypatch.setattr(jumpcloud, "PAGE_SIZE", 1)
    routes[DISK_INFO_PATH, 0] = [{**DISK, "disk_size": "0"}]
    routes[DISK_INFO_PATH, 1] = [DISK]
    routes[DISK_INFO_PATH, 2] = [{**DISK, "system_id": "b", "disk_size": str(256 << 30)}]
    routes[DISK_INFO_PATH, 3] = []
    assert [d.storage_gb for d in connector.fetch_devices({})] == [None, 256]
    assert (DISK_INFO_PATH, 3) in calls and connector.invalid_storage == {"a"}
    assert DISK_INFO_PATH not in connector.unavailable
    assert len(connector.pop_warnings()) == 1
    routes[DISK_INFO_PATH, 0] = [{**DISK, "disk_size": "12884901888"}]
    assert [d.storage_gb for d in connector.fetch_devices({})] == [13, 256]
    assert not connector.invalid_storage


@pytest.mark.parametrize("failure", [httpx.Response(404), [EDGE], [{}], {"results": []}])
def test_incomplete_binding_is_not_unique_and_does_not_hide_next_device(feed, monkeypatch, failure):
    connector, routes, _, _ = feed
    monkeypatch.setattr(jumpcloud, "PAGE_SIZE", 1)
    routes[FIRST, 0] = routes[SECOND, 0] = [EDGE]
    routes[FIRST, 1] = failure
    assert [d.assigned_user_external_id for d in connector.fetch_devices({})] == [None, "u"]
    assert connector.unavailable == {FIRST}
    assert connector.pop_warnings()

@pytest.mark.parametrize("status", [403, 429])
def test_systemic_binding_failure_stops_sweep_and_discards_partial_user(feed, monkeypatch, status):
    connector, routes, calls, _ = feed
    monkeypatch.setattr(jumpcloud, "PAGE_SIZE", 1)
    routes[FIRST, 0] = [EDGE]
    routes[FIRST, 1] = httpx.Response(status)
    assert [d.assigned_user_external_id for d in connector.fetch_devices({})] == [None, None]
    assert (SECOND, 0) not in calls
    assert connector.unavailable == {FIRST, SECOND}
    warning, = connector.pop_warnings()
    assert str(status) in warning
    assert ("rate limited" in warning) == (status == 429)

@pytest.mark.parametrize("wait", ["600", format_datetime(datetime.now(UTC) + timedelta(hours=1))])
def test_long_retry_after_deferred_not_retried_early(feed, wait):
    connector, routes, calls, sleeps = feed
    routes[SYSTEM_INFO_PATH] = httpx.Response(429, headers={"Retry-After": wait})
    assert len(list(connector.fetch_devices({}))) == 2
    assert calls.count((SYSTEM_INFO_PATH, 0)) == 1
    assert sleeps == []
    assert connector.unavailable == {SYSTEM_INFO_PATH}


def test_concurrent_runs_share_client_not_coverage_or_headers(monkeypatch):
    barrier = Barrier(2)
    monkeypatch.setattr(base.time, "sleep", lambda _: None)

    def respond(request):
        assert "x-org-id" not in request.headers
        key = request.headers["x-api-key"]
        if request.url.path == SYSTEMS:
            barrier.wait(timeout=5)
            return httpx.Response(200, json={"totalCount": 1, "results": [{"_id": "a"}]})
        if request.url.path == SYSTEM_INFO_PATH and key == "degraded":
            raise httpx.ReadTimeout("private")
        return httpx.Response(200, json=[])

    def run(key):
        connector = JumpCloudConnector(client)
        assert len(list(connector.fetch_devices({"api_key": key}))) == 1
        return connector.unavailable, connector.pop_warnings()

    with (
        httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(respond)) as client,
        ThreadPoolExecutor(2) as pool,
    ):
        degraded, clean = pool.map(run, ["degraded", "clean"])
    assert degraded[0] == {SYSTEM_INFO_PATH} and degraded[1]
    assert clean == (set(), [])
