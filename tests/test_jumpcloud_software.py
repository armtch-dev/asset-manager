"""JumpCloud software preview: synthetic callback responses, no client or credentials."""

import httpx
import pytest

from app.integrations.jumpcloud_software import fetch_installs

MAC = "/api/v2/systeminsights/apps"
WIN = "/api/v2/systeminsights/programs"
LINUX = "/api/v2/systeminsights/linux_packages"
APPS = "/api/v2/softwareapps"
STATUS = APPS + "/app-1/statuses"
APP = {"id": "app-1", "displayName": "Studio"}
PROGRAM = {"name": "Studio", "system_id": "pc", "version": "1.0"}


@pytest.fixture
def feed():
    routes, calls = {}, []

    def get(path, params=None):
        assert params.keys() == {"limit", "skip"}
        assert 0 < params["limit"] <= (100 if path.startswith(APPS) else 10000)
        calls.append((path, params["skip"]))
        assert len(calls) < 15
        reply = routes.get(calls[-1], routes.get(path, []))
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    return get, routes, calls


def test_empty_selection_does_not_read_anything(feed):
    get, _, calls = feed
    assert fetch_installs(get, [" \t"]) == {"rows": [], "sources": {}}
    assert not calls


def test_allowlist_platform_fields_and_privacy(feed):
    get, routes, calls = feed
    routes[MAC] = [
        {"bundle_name": " sTudio ", "bundle_identifier": "org.studio", "system_id": "mac",
         "bundle_short_version": "2", "bundle_version": "123", "path": "/Users/private",
         "collection_time": "2026-01-01T12:00:00+01:00", "last_opened_time": 9876},
        {"bundle_identifier": "org.example", "bundle_version": "45", "system_id": "other"},
        {"display_name": "Editor", "system_id": "third", "name": "Editor.app"},
        {"bundle_name": "Studio Pro", "system_id": "private"},
    ]
    routes[WIN] = [
        {**PROGRAM, "publisher": "Publisher", "identifying_number": "{XX-YY}",
         "install_source": "private", "uninstall_string": "private"},
        {"name": "Studio 2", "system_id": "private"},
    ]
    routes[LINUX] = [{"name": "studio", "system_id": "linux", "version": "2.3-4",
                      "maintainer_or_vendor": "Vendor <private@example.org>",
                      "install_time": 999, "mount_namespace_id": "private"}]
    routes[APPS] = [{"displayName": "Studio Pro", "id": "private"}]
    result = fetch_installs(get, [" Studio ", "org.example", "Editor"])
    assert calls == [(path, 0) for path in (MAC, WIN, LINUX, APPS)]
    assert "private" not in str(result)
    mac, other, third, win, linux = result["rows"]
    assert mac == {
        "title": "Studio", "system_id": "mac", "platform": "macOS", "identifier": "org.studio",
        "version": "2", "collected_at": "2026-01-01T11:00:00Z", "publisher": None,
        "deployment": None, "deployed_version": None,
    }
    assert (other["title"], other["version"]) == ("org.example", "45")
    assert third["title"] == "Editor"
    assert (win["platform"], win["identifier"], win["publisher"]) == ("Windows", "{XX-YY}", "Publisher")
    assert (linux["platform"], linux["identifier"], linux["publisher"]) == ("Linux", "studio", "Vendor")
    assert linux["version"] == "2.3-4" and linux["collected_at"] is None
    assert result["sources"]["statuses"] == "not_applicable"


def test_same_title_cannot_override_distinct_bundle_or_word_boundary(feed):
    get, routes, _ = feed
    routes[MAC] = [{"bundle_identifier": "org.a", "bundle_name": "Pro Tool", "system_id": "mac"},
                   {"bundle_name": "ProTool", "system_id": "another"}]
    routes[APPS] = [{**APP, "displayName": "Pro Tool", "settings": [{"bundleId": "org.b"}]}]
    routes[STATUS] = [{"systemId": "mac", "state": "failed"}]
    install, deployment = fetch_installs(get, ["Pro Tool"])["rows"]
    assert install["deployment"] is None and deployment["platform"] is None


def test_bundle_id_matches_managed_settings_across_catalog_pages(feed):
    get, routes, calls = feed
    routes[MAC] = [{"bundle_identifier": "org.studio", "system_id": "mac"}]
    routes[APPS] = [{"id": f"other{i}", "displayName": "Other"} for i in range(100)]
    routes[APPS, 100] = [{**APP, "settings": [{"bundleId": "org.STUDIO", "location": "private"}]}]
    routes[STATUS] = [{"systemId": "mac", "state": "pending"}]
    result = fetch_installs(get, ["org.studio"])
    assert calls[-2:] == [(APPS, 100), (STATUS, 0)]
    row, = result["rows"]
    assert row["deployment"] == "pending" and row["platform"] == "macOS"
    assert "private" not in str(result)


def test_deployments_join_by_title_and_system_not_just_system(feed):
    get, routes, calls = feed
    routes[WIN] = [PROGRAM, {**PROGRAM, "name": "Editor"}]
    routes[APPS] = [{**APP, "displayName": " STUDIO ", "organization": "private"},
                    {"id": "private", "displayName": "Editor plus"}]
    routes[STATUS] = [
        {"systemId": "pc", "softwareAppId": "app-1", "state": "failed", "version": "2.0",
         "timestamp": "2026-02-01T00:00:00Z", "details": "private", "id": "private"},
        {"systemId": "pc", "state": "pending", "timestamp": "2026-01-01T00:00:00Z"},
        {"systemId": "unseen", "state": "installed", "version": "3.0"},
    ]
    result = fetch_installs(get, ["Studio", "Editor"])
    assert set(result["sources"].values()) == {"ok"}
    assert "private" not in str((result, calls))
    observed, editor, unobserved = result["rows"]
    assert (observed["version"], observed["deployment"], observed["deployed_version"]) == (
        "1.0", "failed", "2.0"
    )
    assert editor["deployment"] is None
    assert unobserved == {
        "title": "Studio", "platform": None, "system_id": "unseen", "version": None,
        "identifier": None, "publisher": None, "collected_at": None,
        "deployment": "installed", "deployed_version": "3.0",
    }


@pytest.mark.parametrize(("failure", "state"), [
    (httpx.Response(403), "http_403"), (httpx.Response(500), "http_500"),
    (httpx.Response(200, content=b"private"), "invalid"), (httpx.ReadTimeout("private"), "network"),
    ({"results": []}, "invalid"), ([None], "invalid"), ([{"name": "Studio"}], "invalid"),
    ([PROGRAM] * 1000, "invalid"),
])
def test_incomplete_inventory_discards_earlier_pages_but_not_other_sources(feed, failure, state):
    get, routes, calls = feed
    routes[WIN] = [PROGRAM] * 1000
    routes[WIN, 1000] = failure
    routes[LINUX] = [{"system_id": "unix", "name": "Studio"}]
    routes[APPS] = [APP]
    routes[STATUS] = [{"systemId": "pc", "state": "pending"}]
    result = fetch_installs(get, ["Studio"])
    assert (WIN, 1000) in calls
    assert result["sources"]["programs"] == state
    linux, deployment = result["rows"]
    assert linux["platform"] == "Linux"
    assert deployment["version"] is None and deployment["deployment"] == "pending"
    assert "private" not in str(result)


@pytest.mark.parametrize("bad_id", [None, "..", "a/b", "%2f", "?x", "#foo", " a"])
def test_no_arbitrary_paths_or_status_reads_from_invalid_catalog(feed, bad_id):
    get, routes, calls = feed
    routes[APPS] = [APP, {**APP, "id": bad_id}]
    result = fetch_installs(get, ["Studio"])
    assert calls[-1] == (APPS, 0) and len(calls) == 4
    assert result["sources"]["softwareapps"] == "invalid"
    assert result["sources"]["statuses"] == "deferred"


def test_failed_status_page_discards_all_statuses_and_keeps_install(feed):
    get, routes, _ = feed
    routes[WIN] = [PROGRAM]
    routes[APPS] = [APP]
    routes[STATUS] = [{"systemId": f"s{i}", "state": "failed"} for i in range(100)]
    routes[STATUS, 100] = [{"systemId": "pc", "softwareAppId": "other", "state": "failed"}]
    result = fetch_installs(get, ["Studio"])
    assert result["sources"]["statuses"] == "invalid"
    row, = result["rows"]
    assert row["version"] == "1.0" and row["deployment"] is None


@pytest.mark.parametrize(("failure", "state"), [
    (ValueError("private"), "budget"), (httpx.Response(429), "http_429"),
    (httpx.HTTPStatusError("private", request=httpx.Request("GET", MAC),
                           response=httpx.Response(429)), "http_429"),
])
def test_stop_immediately_on_exhausted_budget_or_throttle(feed, failure, state):
    get, routes, calls = feed
    routes[WIN] = [PROGRAM] * 1000
    routes[WIN, 1000] = failure
    result = fetch_installs(get, ["Studio"])
    assert calls == [(MAC, 0), (WIN, 0), (WIN, 1000)]
    assert result == {"rows": [], "sources": {
        "apps": "ok", "programs": state, "linux_packages": "deferred",
        "softwareapps": "deferred", "statuses": "deferred",
    }}
