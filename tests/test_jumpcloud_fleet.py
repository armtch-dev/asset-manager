"""Synthetic, organization-level JumpCloud System Insights reads only."""

import json

import httpx
import pytest

from app.integrations import jumpcloud
from app.integrations.jumpcloud_fleet import MODULE_PATHS, fetch_fleet

ROOT = "/api/v2/systeminsights/"
NOW = "2026-05-01T10:00:00Z"


def row(**values):
    return {"system_id": "a", "collection_time": NOW, **values}


@pytest.fixture
def feed():
    routes, calls = {}, []

    def respond(request):
        assert request.method == "GET"
        assert request.url.path.startswith(ROOT)
        name = request.url.path.removeprefix(ROOT)
        calls.append(name)
        skip = int(request.url.params["skip"])
        reply = routes.get((name, skip), routes.get(name, []) if not skip else [])
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(respond)) as client:
        connector = jumpcloud.JumpCloudConnector(client)
        yield routes, calls, connector, lambda **flags: fetch_fleet(connector, client, flags)


def test_opt_in_only_and_no_per_device_requests(feed):
    routes, calls, _, fetch = feed
    assert fetch() == fetch(fleet_security=False, fleet_hardware="false") == {}
    assert not calls
    routes["battery"] = [row(system_id=str(i), cycle_count=i) for i in range(10)]
    assert len(fetch(fleet_hardware=True)) == 10
    assert "bitlocker_info" not in calls and "disk_encryption" not in calls
    calls.clear()
    assert fetch(fleet_security=True) == {}
    assert {"disk_encryption", "bitlocker_info"} <= set(calls)
    assert "battery" not in calls and "disk_info" not in calls
    calls.clear()
    fetch(fleet_hardware=True, fleet_security=True)
    assert len(calls) == len(set(calls))
    assert {ROOT + name for name in calls} == set.union(*MODULE_PATHS.values())


def test_hardware_latest_real_observations_not_charge_or_identity(feed):
    routes, _, _, fetch = feed
    routes["battery"] = [
        row(max_capacity=4200, designed_capacity=5000, health="Good", cycle_count=0,
            condition="Normal", percent_remaining=4, current_capacity=200, serial_number="private"),
        row(collection_time="2026-05-01T12:00:00+03:00", cycle_count=400),
        row(system_id="b", designed_capacity=0, max_capacity=0, cycle_count=-1),
        row(system_id="c", designed_capacity=200, max_capacity="nan", percent_remaining=70),
    ]
    routes["chassis_info"] = [row(chassis_types="Notebook", manufacturer="Example", model="X1",
                                  serial="private", smbios_tag="private", description="private"),
                              row(system_id="d", chassis_types="Unknown")]
    routes["azure_instance_metadata"] = [row(vm_id="private", vm_size="Standard_D2s_v3",
                                             subscription_id="private", name="private")]
    routes["os_version"] = [row(build="17G65", patch=0, version="10.13.0", platform="darwin",
                                install_date="2025-06-01", extra="private")]
    routes["uptime"] = [row(total_seconds="0")]
    result = fetch(fleet_hardware=True)
    assert "private" not in json.dumps(result, allow_nan=False)
    assert "b" not in result and "d" not in result
    assert "retention_percent" not in result["c"]["battery"]
    assert result["a"] == {
        "battery": {"health": "Good", "condition": "Normal", "cycle_count": 0,
                    "max_capacity": 4200, "designed_capacity": 5000, "retention_percent": 84,
                    "collected_at": NOW},
        "chassis": {"chassis_types": "Notebook", "manufacturer": "Example", "model": "X1",
                    "collected_at": NOW},
        "vm": {"provider": "Azure", "vm_size": "Standard_D2s_v3", "collected_at": NOW},
        "os": {"build": "17G65", "patch": 0, "version": "10.13.0", "platform": "darwin",
               "install_date": "2025-06-01", "collected_at": NOW},
        "uptime": {"total_seconds": 0, "collected_at": NOW},
    }


def test_physical_vs_boot_storage_apfs_and_windows(feed):
    routes, _, _, fetch = feed
    disk = row(id="private", disk_size=str(512 << 30), type="Internal")
    routes["disk_info"] = [disk, disk, row(type="Removable", disk_size=100),
                           row(type="USB", disk_size=100),
                           row(type="SCSI", hardware_model="VMware Virtual disk", disk_size=100)]
    root = row(path="/", device="private", type="apfs", blocks="100", blocks_size="4096",
               blocks_available="0")
    routes["mounts"] = [root, root, {**root, "path": "/System/Volumes/Data", "blocks": 200}]
    routes["logical_drives"] = [row(system_id="b", device_id="D:", boot_partition=1,
                                    size="10000", free_space="400"),
                                row(system_id="b", device_id="C:", boot_partition=0, size="20000")]
    result = fetch(fleet_hardware=True)
    assert result["a"]["storage"] == {"physical_bytes": 512 << 30, "boot_total_bytes": 409600,
                                      "boot_free_bytes": 0, "collected_at": NOW}
    assert result["b"]["storage"] == {"boot_total_bytes": 10000, "boot_free_bytes": 400,
                                      "collected_at": NOW}


@pytest.mark.parametrize("bad", [0, -1, "NaN", "inf", "1.1", True, [], 10**40])
def test_unreliable_storage_never_becomes_a_partial_total(feed, bad):
    routes, _, _, fetch = feed
    routes["disk_info"] = [row(id="disk0", disk_size=2000), row(id="disk1", disk_size=bad)]
    routes["mounts"] = [row(path="/", blocks=bad, blocks_size=4096)]
    routes["logical_drives"] = [row(device_id="C:", boot_partition=0, size="10000")]
    assert fetch(fleet_hardware=True) == {}


def test_ambiguous_disks_and_invalid_free_space(feed):
    routes, _, _, fetch = feed
    routes["disk_info"] = [row(id=None, disk_size=200), row(id=None, disk_size=200)]
    routes["logical_drives"] = [row(boot_partition=1, size="1000", free_space="1200")]
    assert fetch(fleet_hardware=True)["a"]["storage"] == {"boot_total_bytes": 1000,
                                                          "collected_at": NOW}


@pytest.mark.parametrize("conversion, protection, percent, status", [
    (1, 1, 100, "encrypted"), (1, 0, 100, "unprotected"), (2, 0, 50, "in_progress"),
    (0, 0, 0, "unencrypted"), (1, 1, 5, "conflicting"), (4, 0, 20, "paused"),
])
def test_bitlocker_matches_explicit_boot_drive_not_drive_c(feed, conversion, protection, percent,
                                                          status):
    routes, _, _, fetch = feed
    routes["logical_drives"] = [row(device_id="D:", boot_partition=1)]
    routes["bitlocker_info"] = [row(drive_letter="C:", conversion_status=0),
                                row(drive_letter="d:", conversion_status=conversion,
                                    protection_status=protection, percentage_encrypted=percent,
                                    persistent_volume_id="private", recovery_key="private")]
    assert fetch(fleet_security=True) == {"a": {"encryption": {
        "scope": "system_volume", "status": status, "protected": bool(protection),
        "percentage_encrypted": percent, "collected_at": NOW,
    }}}


def test_encryption_conflicts_unknowns_and_root_evidence(feed):
    routes, _, _, fetch = feed
    routes["mounts"] = [row(path="/", device="/dev/disk1")]
    routes["disk_encryption"] = [row(name="/dev/disk1", encrypted=1, user_uuid="private"),
                                 row(name="/dev/disk2", encrypted=0),
                                 row(system_id="b", encrypted=0, encryption_status="undefined"),
                                 row(system_id="c", encrypted=0, encryption_status="encrypted"),
                                 row(system_id="d", encrypted=1), row(system_id="d", encrypted=0)]
    routes["bitlocker_info"] = [row(system_id="e", conversion_status=9, protection_status=2,
                                    percentage_encrypted=101, device_id="private")]
    result = fetch(fleet_security=True)
    assert "private" not in json.dumps(result)
    assert result["a"]["encryption"] == {"scope": "system_volume", "status": "encrypted",
                                          "collected_at": NOW}
    for sid, status in [("b", "unknown"), ("c", "conflicting"), ("d", "conflicting"),
                        ("e", "unknown")]:
        assert result[sid]["encryption"] == {"scope": "reported_volumes", "status": status,
                                              "collected_at": NOW}


def test_throttle_defers_remaining_reads_and_marks_affected_groups(feed):
    routes, calls, connector, fetch = feed
    routes["bitlocker_info"] = httpx.Response(429, headers={"Retry-After": "600"})
    assert fetch(fleet_security=True) == {}
    assert calls == ["bitlocker_info"]
    assert connector.unavailable == set.union(*(
        MODULE_PATHS[group] for group in ("encryption", "secure_boot", "system_integrity", "windows_security")
    ))


def test_security_flags_and_patches_are_limited_to_known_fields(feed):
    routes, _, _, fetch = feed
    routes["secureboot"] = [row(secure_boot=0)]
    routes["sip_config"] = [row(enabled=1)]
    routes["windows_security_center"] = [row(firewall="on", user_account_control="private")]
    routes["patches"] = [row(hotfix_id="kb12345", installed_by="private"),
                         row(hotfix_id="KB12345"), row(hotfix_id="not a hotfix")]
    facts = fetch(fleet_security=True, fleet_hardware=True)["a"]
    assert facts["secure_boot"]["enabled"] is False
    assert facts["system_integrity"]["enabled"] is True
    assert facts["patches"]["reported_hotfixes"] == 1
    assert facts["windows_security"]["firewall"] == "on"
    assert "private" not in json.dumps(facts)


def test_equal_age_disagreement_and_ambiguous_boot_drive(feed):
    routes, _, _, fetch = feed
    routes["battery"] = [row(cycle_count=10), row(cycle_count=20)]
    routes["logical_drives"] = [row(device_id=drive, boot_partition=1) for drive in ("C:", "D:")]
    routes["bitlocker_info"] = [row(drive_letter="C:", conversion_status=1)]
    assert fetch(fleet_hardware=True, fleet_security=True) == {"a": {"encryption": {
        "scope": "reported_volumes", "status": "encrypted", "collected_at": NOW,
    }}}


def test_partial_page_discarded_other_groups_survive(feed, monkeypatch):
    routes, _, connector, fetch = feed
    monkeypatch.setattr(jumpcloud, "PAGE_SIZE", 1)
    routes["battery"] = [row(cycle_count=300)]
    routes["battery", 1] = httpx.Response(403, text="private")
    routes["disk_encryption"] = [row(encrypted=1)]
    routes["bitlocker_info"] = [row(system_id=None)]
    routes["os_version"] = [row(build="1234", collection_time="invalid")]
    assert fetch(fleet_hardware=True, fleet_security=True) == {"a": {"os": {"build": "1234"}}}
    assert connector.unavailable == {ROOT + "battery", ROOT + "bitlocker_info"}
    assert MODULE_PATHS["encryption"] & connector.unavailable
    assert connector.last_warnings and "private" not in str(connector.last_warnings)
