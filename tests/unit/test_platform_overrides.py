"""Per-environment platform overrides (sonic-vm) and gNMI telemetry intent."""

from __future__ import annotations

import json
from typing import Any

import pytest
import yaml

from netops360.domain.derive import build_environment
from netops360.inventory.loader import parse_intent
from netops360.rendering.artifacts import expand_port_paths
from netops360.rendering.generator import render_environment

from intent_fixtures import codes, collect_violations

pytestmark = [pytest.mark.unit, pytest.mark.offline]

Raw = dict[str, Any]
VM_IMAGE = "vrnetlab/sonic_sonic-vs:fixture"


def _with_vm(raw: Raw, *, override: bool = True, gnmi_target: str | None = "leaf2") -> Raw:
    raw["fabric"]["platform"].update(
        switch_vm_image=VM_IMAGE,
        switch_vm_resources={"qemu_smp": 2, "qemu_memory_mb": 4096, "cpu_limit": 1.5},
    )
    raw["environments"]["vmenv"] = {
        "schema_version": 1,
        "name": "vmenv",
        "devices": ["spine1", "spine2", "leaf1", "leaf2", "host1", "host2"],
        "platform_overrides": {"leaf2": "sonic-vm"} if override else {},
    }
    if gnmi_target is not None:
        raw["telemetry"]["gnmi"] = {
            "client_cert_cn": "netops360-collector",
            "targets": {"vmenv": [gnmi_target]},
            "subscriptions": [
                {
                    "name": "port-status",
                    "target": "APPL_DB",
                    "paths": ["PORT_TABLE/{port}"],
                    "mode": "sample",
                    "sample_interval_seconds": 10,
                }
            ],
        }
    return raw


def test_valid_override_and_gnmi_target(fixture_raw_intent: Raw) -> None:
    assert collect_violations(_with_vm(fixture_raw_intent)) == []


def test_gnmi_target_on_sonic_vs_is_rejected(fixture_raw_intent: Raw) -> None:
    raw = _with_vm(fixture_raw_intent, gnmi_target="leaf1")
    assert "GNMI_TARGET_UNSUPPORTED" in codes(raw)


def test_gnmi_target_without_override_is_rejected(fixture_raw_intent: Raw) -> None:
    raw = _with_vm(fixture_raw_intent, override=False)
    assert "GNMI_TARGET_UNSUPPORTED" in codes(raw)


@pytest.mark.parametrize(
    ("target", "code"),
    [("host1", "TELEMETRY_TARGET_INVALID"), ("leaf9", "TELEMETRY_TARGET_UNKNOWN")],
)
def test_gnmi_target_must_be_a_switch_in_inventory(
    fixture_raw_intent: Raw, target: str, code: str
) -> None:
    assert code in codes(_with_vm(fixture_raw_intent, gnmi_target=target))


def test_gnmi_target_env_must_exist_and_select_device(fixture_raw_intent: Raw) -> None:
    raw = _with_vm(fixture_raw_intent)
    raw["telemetry"]["gnmi"]["targets"] = {"nope": ["leaf2"], "minimal": ["spine2"]}
    msgs = [v.message for v in collect_violations(raw) if v.code == "UNKNOWN_REFERENCE"]
    assert any("'nope' is not defined" in m for m in msgs)
    assert any("not selected in environment 'minimal'" in m for m in msgs)


def test_override_only_for_switches_of_the_environment(fixture_raw_intent: Raw) -> None:
    raw = _with_vm(fixture_raw_intent, gnmi_target=None)
    raw["environments"]["vmenv"]["platform_overrides"] = {"host1": "sonic-vm"}
    assert "PLATFORM_OVERRIDE_INVALID" in codes(raw)
    raw["environments"]["minimal"]["platform_overrides"] = {"spine2": "sonic-vm"}
    msgs = [v.message for v in collect_violations(raw) if v.code == "PLATFORM_OVERRIDE_INVALID"]
    assert any("'spine2' is not a device of this environment" in m for m in msgs)


def test_unknown_kind_is_a_schema_error(fixture_raw_intent: Raw) -> None:
    raw = _with_vm(fixture_raw_intent, gnmi_target=None)
    raw["environments"]["vmenv"]["platform_overrides"] = {"leaf2": "cisco-xr"}
    assert any(c.startswith("SCHEMA_") for c in codes(raw))


def test_sonic_vm_needs_vm_image(fixture_raw_intent: Raw) -> None:
    raw = _with_vm(fixture_raw_intent, gnmi_target=None)
    del raw["fabric"]["platform"]["switch_vm_image"]
    assert "PLATFORM_IMAGE_MISSING" in codes(raw)


def test_gnmi_subscription_rules(fixture_raw_intent: Raw) -> None:
    raw = _with_vm(fixture_raw_intent)
    sub = raw["telemetry"]["gnmi"]["subscriptions"][0]
    sub["mode"] = "on_change"  # with an interval -> schema error
    assert any(c.startswith("SCHEMA_") for c in codes(raw))
    sub.pop("sample_interval_seconds")
    assert collect_violations(raw) == []
    sub["paths"] = ["PORT_TABLE/{host}"]
    assert any(c.startswith("SCHEMA_") for c in codes(raw))


def test_rendering_sonic_vm_node_and_unchanged_links(fixture_raw_intent: Raw) -> None:
    bundle = parse_intent(_with_vm(fixture_raw_intent))
    files = render_environment(bundle, "vmenv")
    topo = yaml.safe_load(files["containerlab/topology.clab.yml"])
    nodes = topo["topology"]["nodes"]
    assert nodes["leaf2"] == {
        "kind": "sonic-vm",
        "image": VM_IMAGE,
        "cpu": 1.5,
        "env": {"QEMU_SMP": "2", "QEMU_MEMORY": "4096"},
        "mgmt-ipv4": "172.30.100.22",
    }
    assert nodes["leaf1"]["kind"] == "sonic-vs"
    eps = {tuple(lk["endpoints"]) for lk in topo["topology"]["links"]}
    assert ("spine1:eth2", "leaf2:eth1") in eps and ("leaf2:eth3", "host2:eth1") in eps
    assert b"sonic-vm nodes: leaf2" in files["containerlab/topology.clab.yml"]
    inv = yaml.safe_load(files["ansible/inventory.yml"])
    leaves = inv["all"]["children"]["leaves"]["hosts"]
    assert leaves["leaf2"]["netops360_platform"] == "sonic-vm"
    assert "netops360_platform" not in leaves["leaf1"]
    assert json.loads(files["model/leaf2.json"])["platform_kind"] == "sonic-vm"
    assert "platform_kind" not in json.loads(files["model/leaf1.json"])
    assert b"split-unified" in files["sonic/README.txt"]
    gnmic = yaml.safe_load(files["telemetry/gnmic.yml"])
    # one connection per subscription (sonic-gnmi serves one stream per connection)
    assert set(gnmic["targets"]) == {f"leaf2--{s}" for s in gnmic["subscriptions"]}
    for t in gnmic["targets"].values():
        assert t["address"] == "172.30.100.22:8080" and len(t["subscriptions"]) == 1
    assert gnmic["outputs"]["prometheus"]["event-processors"][0] == "source-device"
    assert gnmic["subscriptions"]["port-status"]["paths"] == [
        "PORT_TABLE/Ethernet0",
        "PORT_TABLE/Ethernet4",
        "PORT_TABLE/Ethernet8",
    ]
    assert gnmic["outputs"]["prometheus"]["expiration"] == "60s"
    assert "PRIVATE KEY" not in json.dumps(gnmic)  # file paths only, never contents


def test_environments_without_overrides_render_no_vm_artifacts(fixture_raw_intent: Raw) -> None:
    bundle = parse_intent(_with_vm(fixture_raw_intent))
    files = render_environment(bundle, "full")
    assert "telemetry/gnmic.yml" not in files
    assert b"sonic-vm" not in files["containerlab/topology.clab.yml"]
    model = build_environment(bundle, "full")
    assert {d.platform_kind for d in model.devices.values() if d.role.is_switch} == {"sonic-vs"}


def test_expand_port_paths() -> None:
    assert expand_port_paths(["A/{port}", "B/x"], ["Ethernet0", "Ethernet4"]) == [
        "A/Ethernet0",
        "A/Ethernet4",
        "B/x",
    ]
