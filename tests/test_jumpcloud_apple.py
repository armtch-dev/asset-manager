"""Synthetic v1 systems and v2 Apple MDM lists; no additional provider requests."""

import httpx
import pytest

from app.integrations.jumpcloud import APPLE_MDMS_PATH, JumpCloudConnector


@pytest.fixture
def apple():
    systems = [{"_id": "s", "serialNumber": "SERIAL"}]
    enrollments = [{"id": "config"}]
    devices = {"config": []}
    requests = []

    def respond(request):
        path = request.url.path
        assert request.method == "GET"
        if path == "/api/systems":
            return httpx.Response(200, json={"results": systems, "totalCount": len(systems)})
        if path.startswith(APPLE_MDMS_PATH):
            requests.append(path)
            rows = enrollments if path == APPLE_MDMS_PATH else devices[path.split("/")[-2]]
            if isinstance(rows, httpx.Response):
                return rows
            return httpx.Response(200, json=rows)
        assert path.startswith("/api/v2/systeminsights/") or path.endswith("/associations")
        return httpx.Response(200, json=[])

    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(respond)) as client:
        yield JumpCloudConnector(client), systems, enrollments, devices, requests


def test_projection_and_expiry_are_per_run_and_strictly_opt_in(apple):
    connector, _, configs, devices, requests = apple
    configs[0].update(apnsCertExpiry="2028-02-01T00:00:00Z", depAccessTokenExpiry="private")
    configs.append({"id": "other", "apnsCertExpiry": "2028-02-01T01:00:00+02:00",
                    "depAccessTokenExpiry": "2029-01-01T00:00:00Z", "name": "private"})
    devices["other"] = []
    devices["config"] = [{
        "id": "private-id", "udid": "private-udid", "serialNumber": "SERIAL",
        "enrolled": True, "depRegistered": False, "mdmOsFamily": "iOS",
        "createdAt": "2026-01-01T00:00:00Z", "hasActivationLockBypassCodes": True,
        "deviceInformation": {
            "deviceCapacity": 256, "availableDeviceCapacity": 0, "modelNumber": "MTV23LL/A",
            "osBuildVersion": "22F76", "isSupervised": False, "isAppleSilicon": True,
            "phoneNumber": "private", "imei": "private", "deviceName": "private",
        },
        "securityInfo": {
            "enrolledViaDep": False, "isUserEnrollment": True, "userApprovedEnrollment": False,
            "filevaultEnabled": True, "passcodeCompliant": False, "recoveryLockEnabled": True,
        },
    }]
    expected = {
        "enrolled": True, "dep_registered": False, "mdm_os_family": "iOS",
        "created_at": "2026-01-01T00:00:00+00:00", "capacity_gb": 256, "available_capacity_gb": 0,
        "model_number": "MTV23LL/A", "os_build": "22F76", "supervised": False,
        "apple_silicon": True, "enrolled_via_dep": False, "user_enrollment": True,
        "user_approved_enrollment": False,
    }
    for enabled, security in [(True, True), (True, 1), (True, False), ("true", True), (False, True)]:
        requests.clear()
        device, = connector.fetch_devices({"fleet_apple": enabled, "fleet_security": security})
        assert device.storage_gb == 256
        assert requests == [APPLE_MDMS_PATH, f"{APPLE_MDMS_PATH}/config/devices",
                            f"{APPLE_MDMS_PATH}/other/devices"]
        assert "private" not in str(device.raw)
        if enabled is True:
            extra = {"passcode_compliant": False, "filevault_enabled": True} if security is True else {}
            assert connector.apple_facts == {"s": expected | extra}
            assert connector.apple_expiry == {"apns_cert_expiry": "2028-01-31T23:00:00+00:00",
                                              "dep_access_token_expiry": "2029-01-01T00:00:00+00:00"}
        else:
            assert connector.apple_facts == connector.apple_expiry == {}


@pytest.mark.parametrize("reference", ["id", "udid"])
def test_internal_device_reference_never_matches_a_serial(apple, reference):
    connector, systems, _, devices, _ = apple
    systems[:] = [{"_id": "s", "mdm": {"internal": {"deviceId": "match"}}}]
    devices["config"] = [{"serialNumber": "match", "modelFamily": "wrong"},
                         {reference: "match", "modelFamily": "right"}]
    device, = connector.fetch_devices({})
    assert device.model == "right"


def test_id_udid_collision_and_stale_reference_are_rejected(apple):
    connector, systems, _, devices, _ = apple
    systems[0]["mdm"] = {"internal": {"deviceId": "ref"}}
    devices["config"] = [
        {"id": "ref", "modelFamily": "wrong", "enrolled": True},
        {"udid": "ref", "modelFamily": "also wrong", "enrolled": True},
    ]
    device, = connector.fetch_devices({})
    assert device.model is None
    devices["config"] = [
        {"serialNumber": "SERIAL", "id": "ref", "modelFamily": "old", "enrolled": False},
        {"serialNumber": "SERIAL", "id": "new", "modelFamily": "new", "enrolled": True},
    ]
    device, = connector.fetch_devices({})
    assert device.model is None


@pytest.mark.parametrize("other", [
    {"serialNumber": " serial "}, {"id": "private"}, {"udid": "private"},
])
def test_ambiguous_or_contradictory_evidence_skips_enrichment(apple, other):
    connector, systems, _, devices, _ = apple
    systems[0]["mdm"] = {"internal": {"deviceId": "private"}}
    devices["config"] = [{"serialNumber": "SERIAL", "modelFamily": "wrong", "enrolled": True},
                         {**other, "modelFamily": "also wrong", "enrolled": True}]
    device, = connector.fetch_devices({"fleet_apple": True})
    assert device.model is None and not connector.apple_facts
    warnings = str(connector.pop_warnings())
    assert "ambiguous" in warnings and "private" not in warnings and "SERIAL" not in warnings


def test_only_confirmed_current_enrollment_wins_across_configs(apple):
    connector, systems, configs, devices, _ = apple
    configs.append({"id": "new"})
    devices["config"] = [{"serialNumber": "SERIAL", "enrolled": False, "modelFamily": "old"}]
    devices["new"] = [{"serialNumber": "serial", "enrolled": True, "modelFamily": "current"}]
    device, = connector.fetch_devices({"fleet_apple": True})
    assert device.model == "current"
    assert connector.apple_facts == {"s": {"enrolled": True}}
    systems.append({"_id": "duplicate", "serialNumber": "SERIAL"})
    assert all(d.model is None for d in connector.fetch_devices({"fleet_apple": True}))
    assert not connector.apple_facts
    devices["new"] = httpx.Response(404)
    systems.pop()
    device, = connector.fetch_devices({"fleet_apple": True})
    assert device.model is None and not connector.apple_facts


@pytest.mark.parametrize("capacity", ["128 GB", True, -1, 2**38, None])
def test_unknown_units_and_malformed_facts_are_not_projected(apple, capacity):
    connector, _, _, devices, _ = apple
    devices["config"] = [{"serialNumber": "SERIAL", "enrolled": False, "depRegistered": 1,
                          "createdAt": {}, "securityInfo": ["private"],
                          "deviceInformation": {"deviceCapacity": capacity, "osBuildVersion": {},
                                                "availableDeviceCapacity": capacity}}]
    device, = connector.fetch_devices({"fleet_apple": True, "fleet_security": True})
    assert device.storage_gb is None
    assert connector.apple_facts == {"s": {"enrolled": False}}
