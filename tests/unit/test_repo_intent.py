"""The committed intent/ tree: validity and spec-mandated derived values."""

from __future__ import annotations

import json
import re
from ipaddress import IPv4Address

import pytest
import yaml

from netops360.domain.derive import build_environment, build_expectations
from netops360.domain.models import IntentBundle, Role
from netops360.inventory.loader import load_and_validate
from netops360.rendering.generator import render_environment

from intent_fixtures import REPO_INTENT

pytestmark = [pytest.mark.unit, pytest.mark.offline]


@pytest.fixture(scope="module")
def bundle() -> IntentBundle:
    return load_and_validate(REPO_INTENT)


def test_repo_intent_has_both_environments(bundle: IntentBundle) -> None:
    assert sorted(bundle.environments) == ["full", "full-gnmi", "minimal"]


def test_full_gnmi_env_runs_leaf3_as_sonic_vm(bundle: IntentBundle) -> None:
    files = render_environment(bundle, "full-gnmi")
    nodes = yaml.safe_load(files["containerlab/topology.clab.yml"])["topology"]["nodes"]
    assert nodes["leaf3"]["kind"] == "sonic-vm"
    assert nodes["leaf3"]["image"] == "vrnetlab/sonic_sonic-vs:202511-1290417"
    assert nodes["leaf3"]["cpu"] == 1.5
    assert {n for n, v in nodes.items() if v["kind"] == "sonic-vs"} == {
        "spine1",
        "spine2",
        "leaf1",
        "leaf2",
    }
    full = render_environment(bundle, "full")
    # same links and addressing as `full`; only leaf3's node definition differs
    exp, exp_full = (json.loads(f["validation/expectations.json"]) for f in (files, full))
    assert {**exp, "environment": "full"} == exp_full
    gnmic = yaml.safe_load(files["telemetry/gnmic.yml"])
    assert set(gnmic["targets"]) == {"leaf3--port-status", "leaf3--port-counters"}
    assert gnmi_targets_of(bundle) == {"full-gnmi": ["leaf3"]}


def gnmi_targets_of(bundle: IntentBundle) -> dict[str, list[str]]:
    assert bundle.telemetry.gnmi is not None
    return {k: list(v) for k, v in bundle.telemetry.gnmi.targets.items()}


def test_spec_addressing(bundle: IntentBundle) -> None:
    devs = {d.name: d for d in bundle.fabric.devices}
    assert {n: d.asn for n, d in devs.items() if d.role.is_switch} == {
        "spine1": 65000,
        "spine2": 65000,
        "leaf1": 65001,
        "leaf2": 65002,
        "leaf3": 65003,
    }
    assert str(devs["leaf3"].loopback) == "10.255.0.13/32"
    assert str(devs["spine2"].mgmt_ipv4) == "172.30.100.12"
    full = build_environment(bundle, "full")
    links = {lk.name: (str(lk.prefix), str(lk.a_ip), str(lk.z_ip)) for lk in full.links}
    assert links["spine2-leaf3"] == ("10.0.0.10/31", "10.0.0.10", "10.0.0.11")
    assert links["spine1-leaf2"] == ("10.0.0.2/31", "10.0.0.2", "10.0.0.3")
    assert links["leaf3-host3"] == ("192.168.30.0/24", "192.168.30.1", "192.168.30.10")


@pytest.mark.parametrize(("env", "sessions", "ecmp"), [("minimal", 4, 1), ("full", 12, 2)])
def test_expectations(bundle: IntentBundle, env: str, sessions: int, ecmp: int) -> None:
    exp = build_expectations(build_environment(bundle, env))
    bgp = exp["bgp"]
    assert isinstance(bgp, dict)
    assert bgp["total_device_side_sessions"] == sessions
    routes = exp["routes"]
    assert isinstance(routes, dict)
    leaf1 = {r["prefix"]: r for r in routes["leaf1"]}
    assert leaf1["10.255.0.12/32"]["ecmp_paths"] == ecmp
    assert leaf1["192.168.20.0/24"]["ecmp_paths"] == ecmp
    assert "192.168.10.0/24" not in leaf1  # own prefix is connected, not learned
    assert not any(p.startswith("172.30.100.") for p in leaf1)
    assert not any(p.startswith("10.0.0.") for p in leaf1)  # fabric /31s not advertised


def test_reachability_pairs(bundle: IntentBundle) -> None:
    full = build_expectations(build_environment(bundle, "full"))["host_reachability"]
    minimal = build_expectations(build_environment(bundle, "minimal"))["host_reachability"]
    assert isinstance(full, list) and isinstance(minimal, list)
    assert len(full) == 3
    assert minimal == [
        {"src": "host1", "src_ip": "192.168.10.10", "dst": "host2", "dst_ip": "192.168.20.10"}
    ]


def test_containerlab_topology(bundle: IntentBundle) -> None:
    files = render_environment(bundle, "minimal")
    text = files["containerlab/topology.clab.yml"].decode()
    assert text.startswith("# GENERATED")
    topo = yaml.safe_load(text)
    assert topo["name"] == "netops360-minimal"
    assert topo["mgmt"] == {"network": "netops360-mgmt", "ipv4-subnet": "172.30.100.0/24"}
    nodes = topo["topology"]["nodes"]
    assert set(nodes) == {"spine1", "leaf1", "leaf2", "host1", "host2"}
    assert nodes["spine1"]["kind"] == "sonic-vs"
    assert nodes["spine1"]["image"] == "docker-sonic-vs:202511"
    assert nodes["host1"]["kind"] == "linux"
    assert nodes["leaf2"]["mgmt-ipv4"] == "172.30.100.22"
    assert "ip route replace default via 192.168.10.1 dev eth1" in nodes["host1"]["exec"]
    endpoints = sorted(tuple(lk["endpoints"]) for lk in topo["topology"]["links"])
    assert endpoints == [
        ("leaf1:eth3", "host1:eth1"),
        ("leaf2:eth3", "host2:eth1"),
        ("spine1:eth1", "leaf1:eth1"),
        ("spine1:eth2", "leaf2:eth1"),
    ]


def test_config_db_candidate_has_no_bgp_tables(bundle: IntentBundle) -> None:
    files = render_environment(bundle, "full")
    for path, data in files.items():
        if path.endswith("config_db.base.json"):
            cfg = json.loads(data)
            assert set(cfg) == {"DEVICE_METADATA", "LOOPBACK_INTERFACE", "INTERFACE", "PORT"}
    leaf1 = json.loads(files["sonic/leaf1/config_db.base.json"])
    assert leaf1["DEVICE_METADATA"]["localhost"] == {"hostname": "leaf1", "bgp_asn": "65001"}
    assert "Ethernet4|10.0.0.7/31" in leaf1["INTERFACE"]
    assert "Loopback0|10.255.0.11/32" in leaf1["LOOPBACK_INTERFACE"]
    assert b"BGP_NEIGHBOR" in files["sonic/README.txt"]


def test_device_model_and_inventory(bundle: IntentBundle) -> None:
    files = render_environment(bundle, "full")
    spine1 = json.loads(files["model/spine1.json"])
    assert len(spine1["bgp_sessions"]) == 3
    assert {s["peer_device"] for s in spine1["bgp_sessions"]} == {"leaf1", "leaf2", "leaf3"}
    inv = yaml.safe_load(files["ansible/inventory.yml"])
    children = inv["all"]["children"]
    assert set(children) == {"spines", "leaves", "hosts"}
    assert children["leaves"]["hosts"]["leaf3"]["ansible_host"] == "172.30.100.23"
    targets = json.loads(files["telemetry/prometheus_targets.json"])
    assert len(targets) == 5 and all(t["labels"]["role"] != "host" for t in targets)


def test_no_timestamps_or_secrets_in_output(bundle: IntentBundle) -> None:
    stamp = re.compile(rb"\b20\d\d-\d\d-\d\d[T ]\d\d:\d\d")
    for env in ("minimal", "full"):
        for path, data in render_environment(bundle, env).items():
            assert not stamp.search(data), path
            assert b"password" not in data.lower(), path


def test_hosts_have_leaf_gateway(bundle: IntentBundle) -> None:
    model = build_environment(bundle, "full")
    for host in model.by_role(Role.HOST):
        data = next(i for i in host.interfaces if i.link_kind == "host")
        leaf = model.devices[data.peer_device]
        leaf_ip = next(i.address.ip for i in leaf.interfaces if i.link == data.link)
        assert host.gateway == leaf_ip
        assert isinstance(leaf_ip, IPv4Address)
