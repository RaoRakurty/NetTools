"""RFC 6902 patch computation over the managed CONFIG_DB scope."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from netops360.sonic.configdb import compute_patch, escape_pointer_token, managed_view

from contract_fixtures import GENERATED_MINIMAL, fixture_text

pytestmark = [pytest.mark.unit, pytest.mark.offline]


def _running() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(fixture_text("config_db.leaf1.json"))
    return data


def _candidate() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (GENERATED_MINIMAL / "sonic" / "leaf1" / "config_db.base.json").read_text()
    )
    return data


def test_escape() -> None:
    assert escape_pointer_token("Ethernet0|10.0.0.1/31") == "Ethernet0|10.0.0.1~131"
    assert escape_pointer_token("a~b/c") == "a~0b~1c"


@pytest.mark.contract
def test_bootstrapped_running_matches_candidate() -> None:
    assert compute_patch(_running(), _candidate()) == []


def test_fresh_device_patch_creates_tables_and_sets_admin_status() -> None:
    fresh = _running()
    del fresh["INTERFACE"], fresh["LOOPBACK_INTERFACE"]
    for p in ("Ethernet0", "Ethernet8"):
        del fresh["PORT"][p]["admin_status"]
    patch = compute_patch(fresh, _candidate())
    assert patch == [
        {
            "op": "add",
            "path": "/LOOPBACK_INTERFACE",
            "value": {"Loopback0": {}, "Loopback0|10.255.0.11/32": {}},
        },
        {
            "op": "add",
            "path": "/INTERFACE",
            "value": {
                "Ethernet0": {},
                "Ethernet0|10.0.0.1/31": {},
                "Ethernet8": {},
                "Ethernet8|192.168.10.1/24": {},
            },
        },
        {"op": "add", "path": "/PORT/Ethernet0/admin_status", "value": "up"},
        {"op": "add", "path": "/PORT/Ethernet8/admin_status", "value": "up"},
    ]


def test_unmanaged_tables_and_ports_are_never_touched() -> None:
    running = _running()
    running["PORT"]["Ethernet4"]["admin_status"] = "up"  # unused port
    running["DEVICE_METADATA"]["localhost"]["hostname"] = "something-else"
    running["BUFFER_POOL"] = {}
    assert compute_patch(running, _candidate()) == []


def test_extra_and_changed_entries() -> None:
    running = _running()
    running["INTERFACE"]["Ethernet4"] = {}
    running["INTERFACE"]["Ethernet4|10.9.9.9/31"] = {}
    running["PORT"]["Ethernet0"]["admin_status"] = "down"
    assert compute_patch(running, _candidate()) == [
        {"op": "remove", "path": "/INTERFACE/Ethernet4|10.9.9.9~131"},
        {"op": "remove", "path": "/INTERFACE/Ethernet4"},
        {"op": "replace", "path": "/PORT/Ethernet0/admin_status", "value": "up"},
    ]


def test_missing_port_raises() -> None:
    running = _running()
    del running["PORT"]["Ethernet8"]
    with pytest.raises(ValueError, match="Ethernet8"):
        compute_patch(running, _candidate())


def test_managed_view_is_deterministic() -> None:
    a = managed_view(_running(), ["Ethernet0", "Ethernet8"])
    b = managed_view(copy.deepcopy(_running()), ["Ethernet8", "Ethernet0"][::-1])
    assert a == b
    assert set(a) == {"LOOPBACK_INTERFACE", "INTERFACE", "PORT"}
