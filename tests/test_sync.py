import json
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import scheduler as scheduler_module
from app.integrations import CONNECTORS, decrypt_settings, encrypt_settings
from app.integrations import jumpcloud as jumpcloud_module
from app.integrations.apple_models import prettify_apple_model
from app.integrations.base import ExternalDevice, ExternalUser, guess_category
from app.integrations.intune import IntuneConnector
from app.integrations.jumpcloud import JumpCloudConnector
from app.models import (
    Asset,
    Assignment,
    AuditLog,
    Category,
    Integration,
    Person,
    SyncRun,
    utcnow,
)
from app.services import sync as sync_module
from app.services.assets import assign_asset, return_asset, set_assignment_sync_ignored
from app.services.auth import Actor
from app.services.sync import (
    ASSIGNMENT_SYNC_IGNORED_FLAG,
    INTERRUPTED_LOG_LINE,
    finalize_stale_runs,
    run_sync,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _admin_actor() -> Actor:
    return Actor(kind="user", id=1, label="admin@test.local", role="admin")


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


# --- Settings encryption -------------------------------------------------------


def test_settings_encryption_round_trip():
    settings = {"api_key": "s3cret-value", "tenant_id": "abc"}
    blob = encrypt_settings(settings)
    assert "s3cret-value" not in blob
    assert decrypt_settings(blob) == settings
    assert decrypt_settings("") == {}
    assert decrypt_settings("   ") == {}


# --- Category heuristic ---------------------------------------------------------


@pytest.mark.parametrize(
    ("clues", "expected"),
    [
        (("iOS 18.5", None, "iPhone15,3"), "Mobile Phone"),
        (("iOS 18.5", None, None), "Mobile Phone"),  # bare os string is enough
        ((None, None, "iPhone15,3"), "Mobile Phone"),  # bare model is enough
        (("Android", "pixel-8", None), "Mobile Phone"),
        (("iPadOS 17.5", None, None), "Tablet"),
        ((None, "IPAD-FRONTDESK", "iPad (10th generation)"), "Tablet"),
        (("iOS", None, "iPad13,4"), "Tablet"),  # older iPads report os "iOS"
        (("Mac OS X", "aria-macbook", "MacBook Pro"), "Laptop"),
        (("Windows", None, "ThinkPad X1 Carbon Notebook"), "Laptop"),  # not an "ipad"
        (("Ubuntu", "build-tower", "ThinkStation P3 Tower"), "Desktop"),
        (("Linux", "helios-server", None), "Laptop"),  # "ios" only as a word
        ((None, None, None), "Laptop"),  # default
    ],
)
def test_guess_category(clues, expected):
    assert guess_category(*clues) == expected


# --- JumpCloud connector mapping ------------------------------------------------


INSIGHTS_FIXTURES = {
    "/api/v2/systeminsights/system_info": "jumpcloud_systeminsights_system_info.json",
    "/api/v2/systeminsights/disk_info": "jumpcloud_systeminsights_disk_info.json",
    "/api/v2/systeminsights/interface_details": "jumpcloud_systeminsights_interface_details.json",
    "/api/v2/systeminsights/mounts": "jumpcloud_systeminsights_mounts.json",
}


ASSOCIATIONS_RE = re.compile(r"^/api/v2/systems/([^/]+)/associations$")


def jumpcloud_client(
    insights_failures: dict[str, int] | None = None,
    bindings_status: int | None = None,
    associations: dict[str, list] | None = None,
) -> tuple[httpx.Client, list[str], list[str]]:
    systems_pages = load_fixture("jumpcloud_systems.json")
    users_pages = load_fixture("jumpcloud_users.json")
    insights_rows = {path: load_fixture(name) for path, name in INSIGHTS_FIXTURES.items()}
    associations_map = (
        associations if associations is not None
        else load_fixture("jumpcloud_system_associations.json")
    )
    api_keys: list[str] = []
    binding_calls: list[str] = []  # system ids whose associations endpoint was hit

    def handler(request: httpx.Request) -> httpx.Response:
        api_keys.append(request.headers.get("x-api-key", ""))
        association_match = ASSOCIATIONS_RE.match(request.url.path)
        if association_match:
            binding_calls.append(association_match.group(1))
            if bindings_status is not None:
                return httpx.Response(bindings_status)
            assert request.url.params.get("targets") == "user"
            rows = associations_map.get(association_match.group(1), [])
            skip = int(request.url.params.get("skip", 0))
            limit = int(request.url.params.get("limit", 100))
            return httpx.Response(200, json=rows[skip : skip + limit])
        if request.url.path == "/api/v2/applemdms":
            return httpx.Response(200, json=[])  # no Apple MDM configured here
        if request.url.path in insights_rows:
            status = (insights_failures or {}).get(request.url.path)
            if status is not None:
                return httpx.Response(status)
            # System Insights v2 list endpoints return a bare JSON array
            # (no totalCount); slice the flat fixture by limit/skip.
            skip = int(request.url.params.get("skip", 0))
            limit = int(request.url.params.get("limit", 100))
            return httpx.Response(200, json=insights_rows[request.url.path][skip : skip + limit])
        if request.url.path == "/api/systems":
            pages = systems_pages
        elif request.url.path == "/api/systemusers":
            pages = users_pages
        else:
            return httpx.Response(404)
        skip = int(request.url.params.get("skip", 0))
        offset = 0
        for page in pages:
            if skip == offset:
                return httpx.Response(200, json=page)
            offset += len(page["results"])
        return httpx.Response(200, json={"totalCount": offset, "results": []})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://console.jumpcloud.com"
    )
    return client, api_keys, binding_calls


def test_jumpcloud_devices_mapping_and_pagination(monkeypatch):
    # PAGE_SIZE=2 forces every endpoint to paginate; the insights fixtures then
    # serve full pages followed by a short page (e.g. interface_details: 2+2+2+1),
    # proving the bare-array pagination loop terminates without a totalCount.
    monkeypatch.setattr(jumpcloud_module, "PAGE_SIZE", 2)
    client, api_keys, binding_calls = jumpcloud_client()
    connector = JumpCloudConnector(client=client)
    devices = list(connector.fetch_devices({"api_key": "jc-key"}))

    assert [d.external_id for d in devices] == [
        "jc-sys-001",
        "jc-sys-002",
        "jc-sys-003",
        "jc-sys-004",
        "jc-sys-005",
    ]
    assert api_keys and all(key == "jc-key" for key in api_keys)
    assert connector.pop_warnings() == []

    # Bindings: jc-sys-001 comes from primarySystemUser in the base payload —
    # no associations call for it; the rest (null/absent primary) are looked up
    # via the direct-association graph endpoint, one call each.
    assert [d.assigned_user_external_id for d in devices] == [
        "jc-user-001",  # primarySystemUser
        "jc-user-002",  # direct association
        None,
        None,
        None,
    ]
    assert sorted(set(binding_calls)) == ["jc-sys-002", "jc-sys-003", "jc-sys-004", "jc-sys-005"]

    mac = devices[0]
    assert mac.serial_number == "C02XL0GYJGH5"
    assert mac.name == "aria-macbook"
    assert mac.hostname == "aria-mbp.local"
    assert mac.os == "Mac OS X"
    assert mac.os_version == "14.5"
    assert mac.cpu == "Apple M3 Pro"
    assert mac.memory_gb == 18.0  # insights physical_memory 19327352832 (int)
    assert mac.storage_gb == 462.4  # two insights disks summed: 494384795648 + 2147483648
    # Insights MACs: zero MAC and blank dropped, dash-separated normalized.
    assert mac.mac_addresses == ["a4:83:e7:11:22:33", "a4:83:e7:aa:bb:cc"]
    assert mac.agent_version == "1.178.1"
    assert mac.last_contact_at == datetime(2026, 7, 10, 8, 30, tzinfo=UTC)
    assert mac.model == "MacBook Pro (14-inch, Nov 2023)"
    assert mac.brand == "Apple"  # blank insights hardware_vendor falls back to base "make"
    assert mac.category_hint == "Laptop"
    assert mac.raw["_id"] == "jc-sys-001"

    tower = devices[1]
    assert tower.cpu == "AMD Ryzen 9 7950X 16-Core Processor"  # insights beats base "processor"
    assert tower.memory_gb == 64.0  # numeric-string physical_memory "68719476736"
    # String disk_size; zero-size and repeated disk ignored. The machine also
    # has a (smaller) mounts row, but disk_info wins whenever it has a sum.
    assert tower.storage_gb == 953.9
    assert tower.mac_addresses == ["3c:ec:ef:44:55:66", "3c:ec:ef:77:88:99"]  # dupe dropped
    assert tower.brand == "LENOVO"
    assert tower.model == "30GSCTO1WW"
    assert tower.category_hint == "Desktop"

    # Edge case: no serial number, never contacted, absent from System Insights.
    loaner = devices[2]
    assert loaner.serial_number is None
    assert loaner.last_contact_at is None
    assert loaner.memory_gb is None
    assert loaner.storage_gb is None
    assert loaner.mac_addresses == []
    assert loaner.brand is None
    assert loaner.category_hint == "Laptop"

    # APFS Mac: osquery disk_info has no rows for it, so storage falls back to
    # the mounts sweep. "/" and "/System/Volumes/Data" both report the shared
    # container (string blocks x blocks_size = 494384795648 bytes); the max is
    # taken — summing the overlapping volumes would report 920.9 GB instead.
    air = devices[3]
    assert air.storage_gb == 460.4
    assert air.category_hint == "Laptop"

    # iPhones arrive from /api/systems too; os/model must map them to phones.
    # This tenant's payload carries the raw hardware identifier, which the
    # Apple model prettifier expands while keeping the identifier visible.
    iphone = devices[4]
    assert iphone.os == "iOS 18.5"
    assert iphone.model == "iPhone 14 Pro Max (iPhone15,3)"
    assert iphone.brand == "Apple"
    assert iphone.category_hint == "Mobile Phone"


def test_jumpcloud_insights_denied_degrades_to_base_fields_with_warning():
    client, _, _ = jumpcloud_client(
        insights_failures={"/api/v2/systeminsights/system_info": 403}
    )
    connector = JumpCloudConnector(client=client)
    devices = list(connector.fetch_devices({"api_key": "jc-key"}))

    # Devices still sync; system_info fields fall back to the base payload.
    assert [d.external_id for d in devices] == [
        "jc-sys-001",
        "jc-sys-002",
        "jc-sys-003",
        "jc-sys-004",
        "jc-sys-005",
    ]
    mac = devices[0]
    assert mac.cpu == "Apple M3 Pro"  # base payload
    assert mac.memory_gb == 18.0  # base totalMemory
    assert mac.brand == "Apple"
    assert mac.model == "MacBook Pro (14-inch, Nov 2023)"
    assert mac.storage_gb == 462.4  # disk_info endpoint still worked
    assert mac.mac_addresses == ["a4:83:e7:11:22:33", "a4:83:e7:aa:bb:cc"]

    warnings = connector.pop_warnings()
    assert warnings == [
        ("System Insights unavailable (HTTP 403) — CPU/memory/storage/MACs not synced. "
        "Enable System Insights in JumpCloud.")
    ]
    assert connector.pop_warnings() == []  # drained by the first read


def test_jumpcloud_users_mapping_skips_users_without_email():
    client, _, _ = jumpcloud_client()
    connector = JumpCloudConnector(client=client)
    users = list(connector.fetch_users({"api_key": "jc-key"}))

    assert [u.external_id for u in users] == ["jc-user-001", "jc-user-002"]
    assert users[0].full_name == "Aria Stone"
    assert users[0].email == "aria@example.com"
    assert users[0].department == "Engineering"
    assert users[0].is_active is True
    assert users[1].full_name == "Ben Okafor"  # firstname + lastname
    assert users[1].is_active is False  # suspended


def test_jumpcloud_test_connection():
    client, _, _ = jumpcloud_client()
    assert JumpCloudConnector(client=client).test_connection({"api_key": "jc-key"})[0] is True

    denied = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(401)),
        base_url="https://console.jumpcloud.com",
    )
    ok, message = JumpCloudConnector(client=denied).test_connection({"api_key": "bad"})
    assert ok is False
    assert "401" in message


# --- JumpCloud device->user bindings ----------------------------------------------
#
# Binding sources (see JumpCloudConnector._fetch_bindings): primarySystemUser
# from the base /api/systems payload first (zero calls), then the per-system
# direct-association graph endpoint GET /api/v2/systems/{id}/associations
# ?targets=user (bare array, limit/skip) for systems without a primary user.


def test_jumpcloud_multi_user_binding_is_ambiguous_and_paginates(monkeypatch):
    # Three directly-bound users with PAGE_SIZE=2 force the associations sweep
    # to paginate 2+1; the "3 bound users" warning proves all pages were read,
    # and the binding is dropped as ambiguous.
    monkeypatch.setattr(jumpcloud_module, "PAGE_SIZE", 2)
    client, _, _ = jumpcloud_client(
        associations={
            "jc-sys-002": [
                {"to": {"id": "jc-user-001", "type": "user"}},
                {"to": {"id": "jc-user-002", "type": "user"}},
                {"to": {"id": "jc-user-003", "type": "user"}},
            ],
        }
    )
    connector = JumpCloudConnector(client=client)
    devices = {d.external_id: d for d in connector.fetch_devices({"api_key": "jc-key"})}

    assert devices["jc-sys-002"].assigned_user_external_id is None  # ambiguous
    assert devices["jc-sys-001"].assigned_user_external_id == "jc-user-001"  # primary untouched
    assert connector.pop_warnings() == [
        "device build-tower has 3 bound users upstream — ambiguous, assignment not synced"
    ]


def test_jumpcloud_bindings_denied_degrades_with_warning_and_stops_sweep():
    client, _, binding_calls = jumpcloud_client(bindings_status=403)
    connector = JumpCloudConnector(client=client)
    devices = {d.external_id: d for d in connector.fetch_devices({"api_key": "jc-key"})}

    # Devices still sync; only the association-derived bindings are lost —
    # the primarySystemUser binding needs no extra call and survives.
    assert len(devices) == 5
    assert devices["jc-sys-001"].assigned_user_external_id == "jc-user-001"
    assert devices["jc-sys-002"].assigned_user_external_id is None
    assert connector.pop_warnings() == [
        ("Device-user bindings unavailable (HTTP 403) — assignments not synced. "
        "Grant the API key read access to system-user associations in JumpCloud.")
    ]
    # The sweep stops on the first denial instead of collecting one 403 per system.
    assert len(binding_calls) == 1


# --- JumpCloud Apple Silicon CPU inference ----------------------------------------
#
# Agentless (MDM-only) Macs have no System Insights rows (the agent collects
# them: https://jumpcloud.com/support/system-insights) and Apple MDM's
# DeviceInformation has no CPU/RAM keys (https://support.apple.com/guide/
# deployment/device-information-queries-depa9e8e14a4/web), so the chip is
# inferred from the Apple Silicon designator in the marketing model name.


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("MacBook Air (15-inch, M4, 2025)", "Apple M4"),
        ("MacBook Pro (16-inch, M3 Pro, Nov 2023)", "Apple M3 Pro"),
        ("MacBook Pro (16-inch, 2019)", None),  # Intel Mac: SKU unknowable, never guessed
        ("ThinkPad X1 Carbon", None),
        ("Latitude M4400", None),  # "M4" inside a word never matches
    ],
)
def test_apple_silicon_cpu_inference_from_model(model, expected):
    device = jumpcloud_module._map_device(
        {"_id": "sys-x", "os": "Mac OS X", "hardwareModel": model}
    )
    assert device.cpu == expected


def test_cpu_inference_never_overrides_real_insights_cpu():
    device = jumpcloud_module._map_device(
        {"_id": "sys-x", "os": "Mac OS X", "hardwareModel": "MacBook Air (15-inch, M4, 2025)"},
        info={"cpu_brand": "Apple M4 (10 cores)"},
    )
    assert device.cpu == "Apple M4 (10 cores)"  # insights wins; inference is last


# --- Apple model prettifying ----------------------------------------------------
#
# On Apple Silicon, JumpCloud System Insights reports hardware_model as the raw
# model identifier ("Mac16,12"), not a marketing name, so the prettifier now
# covers Macs as well as iPhones/iPads. Names/identifiers sourced from Apple's
# "Identify your <model>" + Tech Specs pages and EveryMac's per-family
# by-identifier lists (see app/integrations/apple_models.py for the URLs).


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Macs: identifier -> marketing name with the "(identifier)" suffix.
        ("Mac16,12", "MacBook Air (13-inch, M4, 2025) (Mac16,12)"),  # the live symptom
        ("Mac16,1", "MacBook Pro (14-inch, M4, 2024) (Mac16,1)"),
        ("Mac15,3", "MacBook Pro (14-inch, Nov 2023) (Mac15,3)"),
        ("Mac14,3", "Mac mini (2023) (Mac14,3)"),
        ("Mac16,9", "Mac Studio (2025) (Mac16,9)"),
        ("iMac21,1", "iMac (24-inch, M1, 2021) (iMac21,1)"),
        # Old-style per-family identifier forms still map.
        ("MacBookPro18,3", "MacBook Pro (14-inch, 2021) (MacBookPro18,3)"),
        ("MacBookAir10,1", "MacBook Air (M1, 2020) (MacBookAir10,1)"),
        ("Macmini9,1", "Mac mini (M1, 2020) (Macmini9,1)"),
        ("MacBookPro16,1", "MacBook Pro (16-inch, 2019) (MacBookPro16,1)"),
        # Unknown-but-well-formed Mac identifiers fall back verbatim (never guessed).
        ("Mac99,9", "Mac99,9"),
        ("MacBookPro99,9", "MacBookPro99,9"),
        # iPhone/iPad behaviour is unchanged (regression guard).
        ("iPhone15,3", "iPhone 14 Pro Max (iPhone15,3)"),
        ("iPad13,4", "iPad Pro 11-inch (3rd generation) (iPad13,4)"),
        ("iPhone99,9", "iPhone99,9"),
        # Non-identifier strings and None pass through untouched.
        ("MacBook Pro", "MacBook Pro"),
        ("MacBook Air (15-inch, M4, 2025)", "MacBook Air (15-inch, M4, 2025)"),
        (None, None),
    ],
)
def test_prettify_apple_model(raw, expected):
    assert prettify_apple_model(raw) == expected


def test_apple_silicon_identifier_maps_to_cpu_end_to_end():
    # Live symptom reproduced through the connector mapping: an agent-managed Mac
    # whose System Insights system_info row carries hardware_model "Mac16,12".
    # It must prettify to the marketing name and, through that, infer the chip.
    device = jumpcloud_module._map_device(
        {"_id": "sys-air", "os": "Mac OS X"},
        info={"hardware_model": "Mac16,12"},
    )
    assert device.model == "MacBook Air (13-inch, M4, 2025) (Mac16,12)"
    assert device.cpu == "Apple M4"


# --- JumpCloud mobile (Apple MDM) enrichment ------------------------------------
#
# Mobile devices have no JumpCloud agent, so System Insights never covers them
# and GET /api/systems returns only os/version/serialNumber/mdm for them (no
# model/storage/CPU/memory/MAC — verified against the JumpCloud v1 System schema
# at https://docs.jumpcloud.com/api/1.0/index.yaml, which has no model field).
# Model / storage / Wi-Fi MAC come from the Apple MDM enrichment sweep:
# GET /api/v2/applemdms then GET /api/v2/applemdms/{id}/devices (apple-mdm-device
# schema in https://docs.jumpcloud.com/api/2.0/index.yaml), joined by serial.
# The mobile systems fixture therefore carries NO hardware fields on purpose.

APPLE_MDMS_PATH = "/api/v2/applemdms"
APPLE_MDM_DEVICES_PATH = "/api/v2/applemdms/mdm-abc/devices"


def jumpcloud_mobile_client(mdms_status: int | None = None) -> httpx.Client:
    systems_pages = load_fixture("jumpcloud_systems_mobile.json")
    applemdms = load_fixture("jumpcloud_applemdms.json")
    mdm_devices = load_fixture("jumpcloud_applemdm_devices.json")

    def slice_array(rows, request):
        skip = int(request.url.params.get("skip", 0))
        limit = int(request.url.params.get("limit", 100))
        return httpx.Response(200, json=rows[skip : skip + limit])

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == APPLE_MDMS_PATH:
            if mdms_status is not None:
                return httpx.Response(mdms_status)
            return slice_array(applemdms, request)
        if path == APPLE_MDM_DEVICES_PATH:
            return slice_array(mdm_devices, request)
        if ASSOCIATIONS_RE.match(path):
            return httpx.Response(200, json=[])  # nobody bound in this tenant
        if path.startswith("/api/v2/systeminsights/"):
            return httpx.Response(200, json=[])  # agentless mobiles have no insights
        if path == "/api/systems":
            skip = int(request.url.params.get("skip", 0))
            offset = 0
            for page in systems_pages:
                if skip == offset:
                    return httpx.Response(200, json=page)
                offset += len(page["results"])
            return httpx.Response(200, json={"totalCount": offset, "results": []})
        return httpx.Response(404)

    return httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://console.jumpcloud.com"
    )


def test_jumpcloud_apple_mdm_enrichment(monkeypatch):
    # PAGE_SIZE=2 forces the /applemdms/{id}/devices sweep (4 rows) to paginate
    # 2+2(+empty), proving the bare-array pager terminates.
    monkeypatch.setattr(jumpcloud_module, "PAGE_SIZE", 2)
    connector = JumpCloudConnector(client=jumpcloud_mobile_client())
    devices = list(connector.fetch_devices({"api_key": "jc-key"}))
    by_id = {d.external_id: d for d in devices}
    # The only warning is the MDM-only info line, exactly once, counting the
    # agentless Mac but NOT the iPhones/iPads (which can never run the agent).
    assert connector.pop_warnings() == [
        ("1 device(s) are MDM-only (no JumpCloud agent) — "
        "CPU/memory unavailable; install the agent for full hardware data")
    ]

    # Live-evidence case: an MDM-enrolled MacBook Air (M4, 2025) without the
    # agent — model/storage/Wi-Fi MAC from Apple MDM, CPU inferred from the
    # Apple Silicon designator in the marketing name, memory genuinely
    # unavailable (no System Insights, no RAM key in Apple MDM).
    mac = by_id["jc-mac-005"]
    assert mac.model == "MacBook Air (15-inch, M4, 2025)"
    assert mac.cpu == "Apple M4"
    assert mac.memory_gb is None
    assert mac.storage_gb == 245.1
    assert mac.mac_addresses == ["aa:bb:cc:77:88:99"]
    assert mac.brand == "Apple"
    assert mac.category_hint == "Laptop"

    # Enriched from Apple MDM by serial: friendly marketing name, GB capacity
    # (deviceCapacity is already GB, not bytes), Wi-Fi MAC. No CPU/memory: the
    # MDM payload has none, so they stay None (never fabricated).
    iphone = by_id["jc-ios-001"]
    assert iphone.model == "iPhone 15 Pro"
    assert iphone.brand == "Apple"  # inferred from os (no vendor in the payload)
    assert iphone.storage_gb == 256.0
    assert iphone.mac_addresses == ["aa:bb:cc:11:22:33"]
    assert iphone.cpu is None
    assert iphone.memory_gb is None
    assert iphone.category_hint == "Mobile Phone"

    # MDM modelName is itself an identifier -> prettified with the raw suffix.
    ipad = by_id["jc-ios-002"]
    assert ipad.model == "iPad Pro 11-inch (3rd generation) (iPad13,4)"
    assert ipad.storage_gb == 128.0
    assert ipad.mac_addresses == ["aa:bb:cc:44:55:66"]
    assert ipad.category_hint == "Tablet"

    # Unknown-but-documented identifier falls back to the raw identifier verbatim.
    loaner = by_id["jc-ios-003"]
    assert loaner.model == "iPhone99,9"
    assert loaner.storage_gb is None
    assert loaner.mac_addresses == []
    assert loaner.brand == "Apple"

    # Not present in Apple MDM (BYOD): no model/storage invented; brand inferred.
    byod = by_id["jc-ios-004"]
    assert byod.model is None
    assert byod.storage_gb is None
    assert byod.memory_gb is None
    assert byod.mac_addresses == []
    assert byod.brand == "Apple"
    assert byod.category_hint == "Mobile Phone"


@pytest.mark.parametrize("status", [403, 406])  # 406: live-tenant content negotiation
def test_jumpcloud_apple_mdm_denied_degrades_with_warning(status):
    connector = JumpCloudConnector(client=jumpcloud_mobile_client(mdms_status=status))
    devices = list(connector.fetch_devices({"api_key": "jc-key"}))

    # Mobiles still sync from the base payload; MDM-only fields are just absent.
    assert [d.external_id for d in devices] == [
        "jc-ios-001",
        "jc-ios-002",
        "jc-ios-003",
        "jc-ios-004",
        "jc-mac-005",
    ]
    iphone = devices[0]
    assert iphone.model is None
    assert iphone.storage_gb is None
    assert iphone.brand == "Apple"  # still inferred from os
    assert iphone.category_hint == "Mobile Phone"

    # Without MDM data the agentless Mac has no model, so no chip to infer.
    mac = devices[4]
    assert mac.model is None
    assert mac.cpu is None

    assert connector.pop_warnings() == [
        (f"Apple MDM device details unavailable (HTTP {status}) — "
        "model/storage/Wi-Fi MAC for iPhones/iPads not synced. "
        "Grant the API key MDM read access in JumpCloud."),
        ("1 device(s) are MDM-only (no JumpCloud agent) — "
        "CPU/memory unavailable; install the agent for full hardware data"),
    ]


# --- Intune connector mapping ----------------------------------------------------


def intune_client() -> httpx.Client:
    device_pages = load_fixture("intune_devices.json")
    user_pages = load_fixture("intune_users.json")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer fake-token"
        if "managedDevices" in request.url.path:
            pages = device_pages
        elif request.url.path.startswith("/v1.0/users"):
            pages = user_pages
        else:
            return httpx.Response(404)
        page = pages[1] if request.url.params.get("$skiptoken") == "page2" else pages[0]
        return httpx.Response(200, json=page)

    return httpx.Client(transport=httpx.MockTransport(handler))


def intune_connector() -> IntuneConnector:
    return IntuneConnector(client=intune_client(), token_provider=lambda settings: "fake-token")


def test_intune_devices_mapping_and_nextlink_pagination():
    devices = list(intune_connector().fetch_devices({"tenant_id": "t"}))

    assert [d.external_id for d in devices] == ["int-dev-001", "int-dev-002", "int-dev-003"]

    pc = devices[0]
    assert pc.serial_number == "5CG1234ABC"
    assert pc.name == "FRONTDESK-PC"
    assert pc.hostname == "FRONTDESK-PC"
    assert pc.os == "Windows"
    assert pc.os_version == "10.0.22631.3737"
    assert pc.memory_gb == 16.0
    assert pc.storage_gb == 476.0
    assert pc.mac_addresses == ["F0DEF1112233", "F0DEF1112244"]
    assert pc.brand == "HP"
    assert pc.model == "EliteDesk 800 G9 Desktop Mini"
    assert pc.category_hint == "Desktop"
    assert pc.last_contact_at == datetime(2026, 7, 12, 6, 15, 44, tzinfo=UTC)

    laptop = devices[1]
    assert laptop.mac_addresses == ["A0B1C2D3E4F5"]  # null ethernet MAC dropped
    assert laptop.category_hint == "Laptop"

    # Edge case: empty serial, zero-byte hardware counters.
    ipad = devices[2]
    assert ipad.serial_number is None
    assert ipad.memory_gb is None
    assert ipad.storage_gb is None
    assert ipad.mac_addresses == []
    assert ipad.category_hint == "Tablet"  # operatingSystem iOS + iPad model


def test_intune_users_mapping_skips_users_without_mail():
    users = list(intune_connector().fetch_users({"tenant_id": "t"}))

    assert [u.external_id for u in users] == ["int-user-001", "int-user-003"]
    assert users[0].full_name == "Maya Lin"
    assert users[0].department == "Design"
    assert users[0].is_active is True
    assert users[1].is_active is False  # accountEnabled: false


def test_intune_test_connection_reports_token_failure():
    def broken_token(settings: dict) -> str:
        raise RuntimeError("invalid client secret")

    connector = IntuneConnector(client=intune_client(), token_provider=broken_token)
    ok, message = connector.test_connection({})
    assert ok is False
    assert "invalid client secret" in message


# --- Sync engine (fake in-memory connector) ---------------------------------------


class FakeConnector:
    provider = "fake"

    def __init__(self):
        self.devices: list[ExternalDevice] = []
        self.users: list[ExternalUser] = []
        self.warnings: list[str] = []
        self.device_error: Exception | None = None

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        return True, "ok"

    def fetch_users(self, settings: dict):
        yield from self.users

    def fetch_devices(self, settings: dict):
        yield from self.devices
        if self.device_error is not None:
            raise self.device_error

    def pop_warnings(self) -> list[str]:
        warnings, self.warnings = self.warnings, []
        return warnings


@pytest.fixture()
def fake_connector():
    connector = FakeConnector()
    CONNECTORS["fake"] = connector
    yield connector
    CONNECTORS.pop("fake", None)


@pytest.fixture()
def integration(db, fake_connector):
    row = Integration(
        provider="fake", name="Fake MDM", settings_encrypted=encrypt_settings({"api_key": "k"})
    )
    db.add(row)
    db.commit()
    return row


def make_device(**overrides) -> ExternalDevice:
    data = {
        "external_id": "dev-1",
        "serial_number": "SN-001",
        "name": "test-laptop",
        "hostname": "test-laptop.local",
        "os": "macOS",
        "os_version": "14.5",
        "cpu": "Apple M3",
        "memory_gb": 16.0,
        "storage_gb": 512.0,
        "mac_addresses": ["aa:bb:cc:dd:ee:ff"],
        "agent_version": "1.0.0",
        "last_contact_at": datetime(2026, 7, 1, 12, 0, tzinfo=UTC),
        "model": "MacBook Air",
        "brand": "Apple",
        "category_hint": "Laptop",
        "raw": {"id": "dev-1"},
    }
    data.update(overrides)
    return ExternalDevice(**data)


def make_user(**overrides) -> ExternalUser:
    data = {
        "external_id": "u-1",
        "full_name": "Ada Lovelace",
        "email": "ada@example.com",
        "department": "Engineering",
        "is_active": True,
    }
    data.update(overrides)
    return ExternalUser(**data)


def test_sync_creates_person_asset_detail_and_category(db, fake_connector, integration):
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(category_hint="Server")]

    run = run_sync(db, integration)

    assert run.status == "success"
    assert run.created_count == 2
    assert run.error_count == 0
    assert "created" in run.log

    person = db.scalar(select(Person).where(Person.email == "ada@example.com"))
    assert person.source == "fake"
    assert person.external_id == "u-1"
    assert person.contract_type == "full_time"
    assert person.department == "Engineering"

    asset = db.scalar(select(Asset).where(Asset.external_id == "dev-1"))
    assert asset.source == "fake"
    assert asset.status == "in_stock"
    assert re.match(r"^AT-[0-9A-F]{8}$", asset.asset_tag)
    assert asset.serial_number == "SN-001"

    category = db.get(Category, asset.category_id)
    assert category.name == "Server"  # autocreated from the hint
    assert category.is_computer is True  # Laptop/Desktop/Server hints are computers
    assert asset.custom_fields["synced_category_hint"] == "Server"  # stored on create

    detail = asset.computer_detail
    assert detail is not None
    assert detail.hostname == "test-laptop.local"
    assert detail.memory_gb == 16.0
    assert detail.mac_addresses == ["aa:bb:cc:dd:ee:ff"]
    assert detail.raw == {"id": "dev-1"}

    assert integration.last_sync_status == "success"
    assert integration.last_sync_at is not None
    audit = db.scalar(select(AuditLog).where(AuditLog.action == "sync"))
    assert audit is not None
    assert audit.entity_type == "integration"


def test_sync_links_manual_asset_by_serial_without_touching_manual_fields(
    db, fake_connector, integration
):
    laptop_category = db.scalar(select(Category).where(Category.name == "Laptop"))
    manual = Asset(
        asset_tag="IT-9001",
        serial_number="SN-001",
        name="Manually entered laptop",
        category_id=laptop_category.id,
        status="in_repair",
        cost=Decimal("1999.00"),
        purchase_date=date(2025, 1, 15),
        end_of_life_date=date(2029, 1, 15),
        notes="engraved with owner initials",
    )
    db.add(manual)
    db.commit()

    fake_connector.devices = [make_device()]
    run = run_sync(db, integration)

    assert run.status == "success"
    assert run.created_count == 0
    assert run.updated_count == 1
    assert "asset IT-9001 linked by serial" in run.log

    assert db.scalar(select(Asset).where(Asset.serial_number == "SN-001")).id == manual.id
    # Adopted: source/external_id set, synced fields refreshed.
    assert manual.source == "fake"
    assert manual.external_id == "dev-1"
    assert manual.name == "test-laptop"
    assert manual.brand == "Apple"
    assert manual.computer_detail is not None
    # Manual-only fields untouched.
    assert manual.status == "in_repair"
    assert manual.cost == Decimal("1999.00")
    assert manual.purchase_date == date(2025, 1, 15)
    assert manual.end_of_life_date == date(2029, 1, 15)
    assert manual.notes == "engraved with owner initials"


def synced_asset(db, category_name: str, custom_fields: dict | None = None) -> Asset:
    """An asset a previous sync run created (source/external_id match make_device)."""
    category = db.scalar(select(Category).where(Category.name == category_name))
    asset = Asset(
        asset_tag="IT-7001",
        serial_number="SN-001",
        name="previously-synced",
        category_id=category.id,
        status="in_stock",
        source="fake",
        external_id="dev-1",
        custom_fields=custom_fields or {},
    )
    db.add(asset)
    db.commit()
    return asset


@pytest.mark.parametrize(
    ("source", "external_id"),
    [("intune", "other"), ("fake", "other"), ("manual", "other")],
)
def test_sync_email_collision_preserves_owner(
    db, fake_connector, integration, source, external_id
):
    person = Person(
        full_name="Original", email="ada@example.com", source=source,
        external_id=external_id, is_active=False,
    )
    db.add(person)
    db.commit()
    fake_connector.users = [make_user(email="ADA@example.com")]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]

    run = run_sync(db, integration)

    assert run.status == "success"
    assert run.skipped_count == 1
    assert "email already linked" in run.log
    assert (person.source, person.external_id, person.full_name, person.is_active) == (
        source, external_id, "Original", False,
    )
    assert len(db.scalars(select(Person)).all()) == 1
    assert db.scalars(select(Assignment)).all() == []


def test_sync_adopts_unlinked_manual_person(db, fake_connector, integration):
    person = Person(full_name="Original", email="ada@example.com")
    db.add(person)
    db.commit()
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]

    run = run_sync(db, integration)

    assert run.status == "success"
    assert (person.source, person.external_id, person.full_name) == (
        "fake", "u-1", "Ada Lovelace",
    )
    assert db.scalar(select(Assignment)).person_id == person.id


@pytest.mark.parametrize(
    ("source", "external_id", "deleted"),
    [
        ("intune", "other", False), ("fake", "other", False),
        ("manual", "other", False), ("manual", None, True),
        ("fake", "dev-1", True), ("fake", "other", True),
    ],
)
def test_sync_serial_collision_preserves_owner_and_tombstone(
    db, fake_connector, integration, source, external_id, deleted
):
    asset = synced_asset(db, "Laptop")
    asset.source = source
    asset.external_id = external_id
    asset.deleted_at = utcnow() if deleted else None
    db.commit()
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]

    run = run_sync(db, integration)

    assert run.status == "success"
    assert run.skipped_count == 1
    assert "skipped" in run.log
    assert (asset.source, asset.external_id, asset.name, asset.status) == (
        source, external_id, "previously-synced", "in_stock",
    )
    assert (asset.deleted_at is not None) == deleted
    assert asset.computer_detail is None
    assert asset.custom_fields == (
        {"missing_upstream": True} if source == "fake" and not deleted else {}
    )
    assert len(db.scalars(select(Asset)).all()) == 1
    assert db.scalars(select(Assignment)).all() == []


def test_sync_corrects_legacy_laptop_to_mobile_phone(db, fake_connector, integration):
    # The live bug: an iPhone synced before mobile hints existed sits in
    # "Laptop" with no stored hint. The targeted migration recategorizes it.
    asset = synced_asset(db, "Laptop")
    fake_connector.devices = [make_device(category_hint="Mobile Phone")]

    run = run_sync(db, integration)

    assert run.status == "success"
    assert "asset IT-7001 category corrected to Mobile Phone" in run.log
    category = db.get(Category, asset.category_id)
    assert category.name == "Mobile Phone"
    assert category.is_computer is False
    assert "category 'Mobile Phone' created" not in run.log  # seeded, not autocreated
    assert asset.custom_fields["synced_category_hint"] == "Mobile Phone"  # stored going forward


def test_sync_never_recategorizes_adopted_manual_asset(db, fake_connector, integration):
    # No stored hint and the asset sits outside Laptop/Desktop: a manual or
    # adopted record the user categorized — the migration must not touch it.
    asset = synced_asset(db, "Monitor")
    fake_connector.devices = [make_device(category_hint="Mobile Phone")]

    run = run_sync(db, integration)

    assert "category corrected" not in run.log
    assert db.get(Category, asset.category_id).name == "Monitor"
    assert asset.custom_fields["synced_category_hint"] == "Mobile Phone"  # hint still recorded


def test_sync_respects_user_category_override(db, fake_connector, integration):
    # Stored hint says the sync put it in "Laptop", but the user moved it to
    # "Desktop" since. Stored hint != current category -> never recategorize.
    asset = synced_asset(db, "Desktop", custom_fields={"synced_category_hint": "Laptop"})
    fake_connector.devices = [make_device(category_hint="Mobile Phone")]

    run = run_sync(db, integration)

    assert "category corrected" not in run.log
    assert db.get(Category, asset.category_id).name == "Desktop"
    assert asset.custom_fields["synced_category_hint"] == "Mobile Phone"


def test_sync_corrects_when_stored_hint_matches_current_category(db, fake_connector, integration):
    # Stored hint == current category: the category is whatever the sync set,
    # so a changed hint may move it (user demonstrably never intervened).
    asset = synced_asset(db, "Laptop", custom_fields={"synced_category_hint": "Laptop"})
    fake_connector.devices = [make_device(category_hint="Tablet")]

    run = run_sync(db, integration)

    assert "asset IT-7001 category corrected to Tablet" in run.log
    category = db.get(Category, asset.category_id)
    assert category.name == "Tablet"
    assert category.is_computer is False  # Tablet autocreates as a non-computer
    assert "category 'Tablet' created" in run.log  # not seeded
    assert asset.custom_fields["synced_category_hint"] == "Tablet"


def test_second_unchanged_run_counts_skipped(db, fake_connector, integration):
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device()]

    first = run_sync(db, integration)
    assert first.created_count == 2

    second = run_sync(db, integration)
    assert second.status == "success"
    assert second.created_count == 0
    assert second.updated_count == 0
    assert second.skipped_count == 2


def test_missing_upstream_flag_set_and_cleared(db, fake_connector, integration):
    fake_connector.devices = [make_device()]
    run_sync(db, integration)
    asset = db.scalar(select(Asset).where(Asset.external_id == "dev-1"))

    fake_connector.devices = []
    gone = run_sync(db, integration)
    assert asset.custom_fields.get("missing_upstream") is True
    assert gone.updated_count == 1
    assert "missing upstream" in gone.log

    fake_connector.devices = [make_device()]
    back = run_sync(db, integration)
    assert "missing_upstream" not in asset.custom_fields
    assert back.updated_count == 1
    assert db.scalar(select(Asset).where(Asset.deleted_at.isnot(None))) is None  # no deletions


def test_connector_warnings_reach_the_sync_run_log(db, fake_connector, integration):
    fake_connector.devices = [make_device()]
    fake_connector.warnings = [
        ("System Insights unavailable (HTTP 403) — CPU/memory/storage/MACs not synced. "
        "Enable System Insights in JumpCloud.")
    ]

    run = run_sync(db, integration)

    assert run.status == "success"  # warnings never fail the run
    assert run.created_count == 1
    assert "warning: System Insights unavailable (HTTP 403)" in run.log

    # Warnings were drained; a clean follow-up run logs none.
    second = run_sync(db, integration)
    assert "warning:" not in second.log


# --- Sync engine: device->user binding assignments ---------------------------------


def test_sync_creates_assignment_from_device_binding(db, fake_connector, integration):
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]

    run = run_sync(db, integration)

    assert run.status == "success"
    asset = db.scalar(select(Asset).where(Asset.external_id == "dev-1"))
    person = db.scalar(select(Person).where(Person.email == "ada@example.com"))
    assert asset.status == "assigned"
    assignment = asset.open_assignment
    assert assignment is not None
    assert assignment.person_id == person.id
    assert assignment.assigned_by == "sync"
    assert assignment.note == "Synced from fake device binding"
    assert f"asset {asset.asset_tag} assigned to ada@example.com" in run.log
    audit = db.scalar(select(AuditLog).where(AuditLog.action == "assign"))
    assert audit is not None
    assert audit.actor == "system:sync"
    assert audit.entity_id == asset.id
    assert audit.diff["after"]["status"] == "assigned"


def test_sync_assignment_is_idempotent_across_runs(db, fake_connector, integration):
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]

    run_sync(db, integration)
    second = run_sync(db, integration)

    assert second.status == "success"
    assert "assigned to" not in second.log  # silent: already assigned to the bound person
    assignments = db.scalars(select(Assignment)).all()
    assert len(assignments) == 1  # no duplicate assignment
    assert assignments[0].returned_at is None


def test_sync_never_reassigns_locally_assigned_asset(db, fake_connector, integration):
    # Locally the asset is assigned to Bob; upstream binds it to Ada. The local
    # assignment always wins — the sync only logs the divergence.
    asset = synced_asset(db, "Laptop")
    bob = Person(full_name="Bob Stone", email="bob@example.com")
    db.add(bob)
    db.flush()
    db.add(Assignment(asset_id=asset.id, person_id=bob.id, assigned_by="admin"))
    asset.status = "assigned"
    db.commit()

    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]
    run = run_sync(db, integration)

    assert run.status == "success"
    assert (
        f"asset {asset.asset_tag} bound to ada@example.com upstream "
        "but already assigned locally — skipped"
    ) in run.log
    assignments = db.scalars(select(Assignment)).all()
    assert len(assignments) == 1
    assert assignments[0].person_id == bob.id
    assert assignments[0].returned_at is None  # never auto-returned


def test_sync_skips_binding_to_unknown_person(db, fake_connector, integration):
    fake_connector.devices = [make_device(assigned_user_external_id="u-404")]

    run = run_sync(db, integration)

    assert run.status == "success"
    assert "bound to unknown user u-404 upstream — assignment skipped" in run.log
    assert db.scalars(select(Assignment)).all() == []
    assert db.scalar(select(Asset).where(Asset.external_id == "dev-1")).status == "in_stock"


def test_sync_skips_binding_to_inactive_person(db, fake_connector, integration):
    fake_connector.users = [make_user(is_active=False)]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]

    run = run_sync(db, integration)

    assert "bound to ada@example.com upstream but person is inactive — assignment skipped" in (
        run.log
    )
    assert db.scalars(select(Assignment)).all() == []


def test_sync_leaves_open_assignment_when_upstream_binding_disappears(
    db, fake_connector, integration
):
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]
    run_sync(db, integration)

    fake_connector.devices = [make_device()]  # binding gone upstream
    run = run_sync(db, integration)

    assert run.status == "success"
    asset = db.scalar(select(Asset).where(Asset.external_id == "dev-1"))
    assert asset.status == "assigned"  # humans decide returns, never the sync
    assignment = asset.open_assignment
    assert assignment is not None
    assert assignment.returned_at is None


# --- Sync engine: per-asset assignment opt-out -------------------------------------
#
# Without the flag every run re-creates the assignment as soon as the asset has
# no open one, so an admin's deliberate return would be undone on the next run.


def test_sync_skips_binding_for_assignment_sync_ignored_asset(db, fake_connector, integration):
    asset = synced_asset(db, "Laptop", {ASSIGNMENT_SYNC_IGNORED_FLAG: True})
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]

    run = run_sync(db, integration)

    assert run.status == "success"
    assert (
        f"asset {asset.asset_tag} upstream binding ignored "
        "(assignment sync disabled for this asset)"
    ) in run.log
    assert db.scalars(select(Assignment)).all() == []
    db.refresh(asset)
    assert asset.status == "in_stock"
    # Assignment only: the rest of the sync still updated the asset.
    assert asset.name == "test-laptop"


def test_manual_return_of_flagged_asset_is_not_undone_by_next_sync(
    db, fake_connector, integration
):
    """The reported gap: return an asset by hand, and the sync re-assigns it."""
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device(assigned_user_external_id="u-1")]
    run_sync(db, integration)
    asset = db.scalar(select(Asset).where(Asset.external_id == "dev-1"))

    # An admin detaches the asset, then returns it manually.
    set_assignment_sync_ignored(db, asset.id, True, _admin_actor())
    return_asset(db, asset.id, _admin_actor())

    run = run_sync(db, integration)

    db.refresh(asset)
    assert asset.status == "in_stock"  # stays returned
    assert asset.open_assignment is None
    assert f"asset {asset.asset_tag} upstream binding ignored" in run.log
    assert "assigned to ada@example.com" not in run.log


def test_flag_does_not_block_manual_assign_and_return(db, fake_connector, integration):
    asset = synced_asset(db, "Laptop", {ASSIGNMENT_SYNC_IGNORED_FLAG: True})
    person = Person(full_name="Bob Stone", email="bob@example.com")
    db.add(person)
    db.commit()

    assign_asset(db, asset.id, person.id, "hand-carried", _admin_actor())
    db.refresh(asset)
    assert asset.status == "assigned"
    assert asset.open_assignment.person_id == person.id

    return_asset(db, asset.id, _admin_actor())
    db.refresh(asset)
    assert asset.status == "in_stock"
    assert asset.open_assignment is None


def test_unflagged_assets_are_unaffected_by_the_opt_out(db, fake_connector, integration):
    # Two devices, only the first detached: the second still syncs its binding.
    flagged = synced_asset(db, "Laptop", {ASSIGNMENT_SYNC_IGNORED_FLAG: True})
    fake_connector.users = [make_user(), make_user(external_id="u-2", email="bob@example.com")]
    fake_connector.devices = [
        make_device(assigned_user_external_id="u-1"),
        make_device(external_id="dev-2", serial_number="SN-002", assigned_user_external_id="u-2"),
    ]

    run = run_sync(db, integration)

    other = db.scalar(select(Asset).where(Asset.external_id == "dev-2"))
    assert other.status == "assigned"
    assert other.open_assignment.person.email == "bob@example.com"
    db.refresh(flagged)
    assert flagged.open_assignment is None
    assert f"asset {other.asset_tag} assigned to bob@example.com" in run.log


def test_reconcile_still_flags_missing_upstream_when_assignment_sync_ignored(
    db, fake_connector, integration
):
    """The opt-out governs assignment only — other phases are untouched."""
    asset = synced_asset(db, "Laptop", {ASSIGNMENT_SYNC_IGNORED_FLAG: True})
    fake_connector.devices = []  # the device is gone upstream

    run_sync(db, integration)

    db.refresh(asset)
    assert asset.custom_fields["missing_upstream"] is True
    assert asset.custom_fields[ASSIGNMENT_SYNC_IGNORED_FLAG] is True  # preserved


# --- Service layer: set_assignment_sync_ignored -------------------------------------


def _audit_updates(db, asset_id: int) -> list[AuditLog]:
    return list(
        db.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "asset",
                AuditLog.entity_id == asset_id,
                AuditLog.action == "update",
            )
        ).all()
    )


def test_set_assignment_sync_ignored_toggles_and_audits(db, fake_connector, integration):
    asset = synced_asset(db, "Laptop")

    set_assignment_sync_ignored(db, asset.id, True, _admin_actor())
    db.refresh(asset)
    assert asset.custom_fields[ASSIGNMENT_SYNC_IGNORED_FLAG] is True
    entries = _audit_updates(db, asset.id)
    assert len(entries) == 1
    assert entries[0].diff == {
        "before": {ASSIGNMENT_SYNC_IGNORED_FLAG: False},
        "after": {ASSIGNMENT_SYNC_IGNORED_FLAG: True},
    }

    set_assignment_sync_ignored(db, asset.id, False, _admin_actor())
    db.refresh(asset)
    # Clearing removes the key outright rather than storing False.
    assert ASSIGNMENT_SYNC_IGNORED_FLAG not in asset.custom_fields
    assert len(_audit_updates(db, asset.id)) == 2


def test_set_assignment_sync_ignored_is_idempotent(db, fake_connector, integration):
    asset = synced_asset(db, "Laptop", {"synced_category_hint": "Laptop"})

    set_assignment_sync_ignored(db, asset.id, False, _admin_actor())  # already off
    assert _audit_updates(db, asset.id) == []

    set_assignment_sync_ignored(db, asset.id, True, _admin_actor())
    set_assignment_sync_ignored(db, asset.id, True, _admin_actor())  # no-op
    assert len(_audit_updates(db, asset.id)) == 1
    db.refresh(asset)
    assert asset.custom_fields["synced_category_hint"] == "Laptop"  # other keys kept


def test_connector_error_marks_run_error_without_raising(db, fake_connector, integration):
    fake_connector.users = [make_user()]
    fake_connector.devices = [make_device()]
    fake_connector.device_error = RuntimeError("boom mid-run")

    run = run_sync(db, integration)  # must not raise

    assert run.status == "error"
    assert run.error_count == 1
    assert "boom mid-run" in run.log
    assert run.finished_at is not None
    assert integration.last_sync_status == "error"


def test_sync_never_rolls_back_a_refined_model(db, fake_connector, integration):
    fake_connector.devices = [make_device(model="MacBook Air")]
    run_sync(db, integration)
    asset = db.scalar(select(Asset).where(Asset.external_id == fake_connector.devices[0].external_id))
    asset.model = "MacBook Air (M1, 2020) (MacBookAir10,1)"
    db.commit()

    run = run_sync(db, integration)
    db.refresh(asset)
    assert run.status == "success"
    assert asset.model == "MacBook Air (M1, 2020) (MacBookAir10,1)"


def test_sync_still_applies_a_genuinely_different_model(db, fake_connector, integration):
    fake_connector.devices = [make_device(model="MacBook Air")]
    run_sync(db, integration)
    asset = db.scalar(select(Asset).where(Asset.external_id == fake_connector.devices[0].external_id))
    asset.model = "MacBook Air (M1, 2020) (MacBookAir10,1)"
    db.commit()

    fake_connector.devices = [make_device(model="MacBook Pro")]
    run_sync(db, integration)
    db.refresh(asset)
    assert asset.model == "MacBook Pro"


# --- Stale ("zombie") run finalization ----------------------------------------------
#
# A process killed between create_run and _execute's epilogue leaves the row
# "running" forever: the integrations UI shows a phantom in-flight sync and
# partials/run_row.html re-polls it every 2s for every viewer, forever.


def stale_run(db, integration, *, started_at=None, log="") -> SyncRun:
    """A run left behind in ``running`` state by a process that died mid-sync."""
    run = SyncRun(
        integration_id=integration.id,
        status="running",
        log=log,
        started_at=started_at or utcnow(),
    )
    db.add(run)
    db.commit()
    return run


def test_finalize_stale_runs_marks_run_and_integration_as_error(db, integration):
    integration.last_sync_at = None
    integration.last_sync_status = None
    run = stale_run(db, integration, log="person ada@example.com created")

    assert finalize_stale_runs(db) == 1

    assert run.status == "error"
    assert run.finished_at is not None
    assert run.error_count == 1
    # Appended, not clobbered: the partial log of the interrupted run survives.
    assert run.log == f"person ada@example.com created\n{INTERRUPTED_LOG_LINE}"
    assert "the app process restarted" in run.log
    assert integration.last_sync_status == "error"
    assert integration.last_sync_at is None  # only finished runs set this

    # No audit rows: this is crash-debris repair, not an actor mutation.
    assert db.scalars(select(AuditLog)).all() == []
    # Idempotent — the swept run is no longer "running".
    assert finalize_stale_runs(db) == 0


def test_finalize_stale_runs_appends_to_empty_log(db, integration):
    run = stale_run(db, integration)

    assert finalize_stale_runs(db) == 1
    assert run.log == INTERRUPTED_LOG_LINE  # no leading blank line


def test_finalize_stale_runs_ignores_finished_runs(db, fake_connector, integration):
    fake_connector.devices = [make_device()]
    success = run_sync(db, integration)
    assert success.status == "success"
    failed = SyncRun(integration_id=integration.id, status="error", log="error: boom")
    db.add(failed)
    db.commit()
    running = stale_run(db, integration)

    assert finalize_stale_runs(db) == 1  # only the running one counts

    assert success.status == "success"
    assert success.error_count == 0
    assert INTERRUPTED_LOG_LINE not in success.log
    assert failed.status == "error"
    assert failed.error_count == 0  # not double-counted
    assert failed.log == "error: boom"
    assert failed.finished_at is None
    assert running.status == "error"


def test_finalize_stale_runs_keeps_newer_integration_status(db, integration):
    # An ancient orphan must not clobber the status of a later successful run.
    now = utcnow()
    integration.last_sync_at = now
    integration.last_sync_status = "success"
    run = stale_run(db, integration, started_at=now - timedelta(hours=2))
    db.expire_all()  # force the SQLite naive-UTC round-trip through the comparison

    assert finalize_stale_runs(db) == 1

    assert run.status == "error"  # the run itself is always finalized
    assert run.error_count == 1
    assert integration.last_sync_status == "success"  # newer success preserved


def test_finalize_stale_runs_downgrades_when_last_sync_is_older(db, integration):
    now = utcnow()
    integration.last_sync_at = now - timedelta(hours=2)
    integration.last_sync_status = "success"
    run = stale_run(db, integration, started_at=now)
    # Expire only the run: started_at reloads naive from SQLite while
    # last_sync_at is still the tz-aware value in the identity map — the mixed
    # comparison the tz fixup exists for (it raises TypeError without it).
    db.expire(run)

    assert finalize_stale_runs(db) == 1
    assert integration.last_sync_status == "error"


# --- Scheduler ---------------------------------------------------------------------


def test_scheduler_runs_due_integrations(db, engine, fake_connector, integration, monkeypatch):
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(scheduler_module, "get_session_factory", lambda: factory)
    monkeypatch.setattr(sync_module, "get_session_factory", lambda: factory)

    # Due runs execute on the module executor (bounded pool); run them inline so
    # the test sees the finished state synchronously.
    class InlineExecutor:
        def submit(self, fn, *args):
            fn(*args)

    monkeypatch.setattr(scheduler_module, "_sync_executor", InlineExecutor())
    fake_connector.devices = [make_device()]

    scheduler_module.check_due_integrations()  # never synced -> due

    run = db.scalar(select(SyncRun).where(SyncRun.integration_id == integration.id))
    assert run is not None
    assert run.status == "success"
    assert run.created_count == 1

    # Freshly synced -> not due; no second run is scheduled.
    scheduler_module.check_due_integrations()
    runs = db.scalars(select(SyncRun).where(SyncRun.integration_id == integration.id)).all()
    assert len(runs) == 1


def test_scheduler_never_starts_in_test_environment():
    assert scheduler_module.start_scheduler() is None
