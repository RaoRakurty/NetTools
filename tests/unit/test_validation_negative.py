"""One negative test per intent rejection rule (spec: Canonical intent model).

Each test starts from the valid inline fixture intent, breaks exactly one rule
and asserts the expected violation code is reported.
"""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from netops360.domain.derive import BgpSession, derive_sessions, session_symmetry_problems
from netops360.errors import IntentError
from netops360.inventory.loader import load_yaml_text, parse_intent

from intent_fixtures import codes, collect_violations, device, link, policy

pytestmark = [pytest.mark.unit, pytest.mark.offline]

Raw = dict[str, Any]


def test_fixture_intent_is_valid(fixture_raw_intent: Raw) -> None:
    assert collect_violations(fixture_raw_intent) == []


# ------------------------------------------------------------------ duplicates


def test_rejects_duplicate_device_name(fixture_raw_intent: Raw) -> None:
    dup = dict(device(fixture_raw_intent, "leaf2"), name="leaf1", mgmt_ipv4="172.30.100.99")
    fixture_raw_intent["fabric"]["devices"].append(dup)
    assert "DUPLICATE_NAME" in codes(fixture_raw_intent)


def test_rejects_duplicate_policy_name(fixture_raw_intent: Raw) -> None:
    pols = fixture_raw_intent["policies"]["policies"]
    pols.append(dict(pols[0]))
    assert "DUPLICATE_NAME" in codes(fixture_raw_intent)


def test_rejects_duplicate_prefix_set_name(fixture_raw_intent: Raw) -> None:
    sets = fixture_raw_intent["policies"]["prefix_sets"]
    sets.append(dict(sets[0]))
    assert "DUPLICATE_NAME" in codes(fixture_raw_intent)


def test_rejects_duplicate_yaml_keys() -> None:
    with pytest.raises(IntentError) as exc:
        load_yaml_text("a: 1\na: 2\n", "fixture.yml")
    assert exc.value.codes() == {"YAML_ERROR"}


def test_rejects_duplicate_mgmt_ip(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "leaf2")["mgmt_ipv4"] = "172.30.100.21"
    assert "DUPLICATE_IP" in codes(fixture_raw_intent)


def test_rejects_duplicate_loopback_ip(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "leaf2")["loopback"] = "10.255.0.11/32"  # = leaf1 loopback
    assert "DUPLICATE_IP" in codes(fixture_raw_intent)


def test_rejects_data_ip_reused_across_objects(fixture_raw_intent: Raw) -> None:
    # leaf2's loopback reuses leaf1's derived fabric address on spine1-leaf1
    device(fixture_raw_intent, "leaf2")["loopback"] = "10.0.0.1/32"
    assert "DUPLICATE_IP" in codes(fixture_raw_intent)


def test_rejects_duplicate_host_data_ip(fixture_raw_intent: Raw) -> None:
    link(fixture_raw_intent, "leaf1", "host1")["z"]["ip"] = "192.168.10.1"  # = leaf1's IP
    assert "DUPLICATE_IP" in codes(fixture_raw_intent)


# ------------------------------------------------------------------ subnets / prefixes


def test_rejects_two_links_sharing_a_prefix(fixture_raw_intent: Raw) -> None:
    link(fixture_raw_intent, "spine2", "leaf2")["prefix"] = "10.0.0.6/31"
    assert "SUBNET_OVERLAP" in codes(fixture_raw_intent)


def test_rejects_link_overlapping_mgmt(fixture_raw_intent: Raw) -> None:
    link(fixture_raw_intent, "spine2", "leaf2")["prefix"] = "172.30.100.0/31"
    assert "SUBNET_OVERLAP" in codes(fixture_raw_intent)


def test_rejects_link_overlapping_host_subnet(fixture_raw_intent: Raw) -> None:
    link(fixture_raw_intent, "spine2", "leaf2")["prefix"] = "192.168.10.4/31"
    assert "SUBNET_OVERLAP" in codes(fixture_raw_intent)


@pytest.mark.parametrize("bad", ["10.0.0.1/31", "10.0.0.0", "10.0.0.0/33", "not-a-prefix"])
def test_rejects_invalid_prefix_syntax_or_host_bits(fixture_raw_intent: Raw, bad: str) -> None:
    link(fixture_raw_intent, "spine1", "leaf1")["prefix"] = bad
    assert "INVALID_PREFIX" in codes(fixture_raw_intent)


def test_rejects_fabric_link_that_is_not_slash31(fixture_raw_intent: Raw) -> None:
    link(fixture_raw_intent, "spine1", "leaf1")["prefix"] = "10.0.0.12/30"
    assert "INVALID_PREFIX" in codes(fixture_raw_intent)


def test_rejects_wrong_explicit_fabric_ip(fixture_raw_intent: Raw) -> None:
    lk = link(fixture_raw_intent, "spine1", "leaf1")
    lk["a"]["ip"] = "10.0.0.1"  # spine must get the even address
    assert "INVALID_ADDRESS" in codes(fixture_raw_intent)


def test_rejects_prefix_entry_with_bad_length_range(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["policies"]["prefix_sets"][0]["entries"][0]["ge"] = 16
    assert "INVALID_PREFIX" in codes(fixture_raw_intent)


# ------------------------------------------------------------------ ASNs


@pytest.mark.parametrize("asn", [0, 23456, 4294967296, 65535, -1])
def test_rejects_invalid_asn(fixture_raw_intent: Raw, asn: int) -> None:
    device(fixture_raw_intent, "leaf1")["asn"] = asn
    assert "INVALID_ASN" in codes(fixture_raw_intent)


def test_rejects_asn_given_as_string(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "leaf1")["asn"] = "65001"
    assert any(c.startswith("SCHEMA_") for c in codes(fixture_raw_intent))


def test_rejects_leaf_asn_collision(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "leaf2")["asn"] = 65001
    assert "ASN_COLLISION" in codes(fixture_raw_intent)


def test_rejects_leaf_using_spine_asn(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "leaf2")["asn"] = 65000
    assert "ASN_COLLISION" in codes(fixture_raw_intent)


def test_rejects_unequal_spine_asns(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "spine2")["asn"] = 65100
    assert "SPINE_ASN_MISMATCH" in codes(fixture_raw_intent)


# ------------------------------------------------------------------ topology


def test_rejects_leaf_missing_a_spine_link(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["fabric"]["links"].remove(link(fixture_raw_intent, "spine2", "leaf2"))
    assert "TOPOLOGY_MISSING_LINK" in codes(fixture_raw_intent)


def test_rejects_duplicate_link_between_same_pair(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["fabric"]["links"].append(
        {
            "a": {"device": "spine1", "port": "Ethernet12"},
            "z": {"device": "leaf1", "port": "Ethernet12"},
            "prefix": "10.0.0.20/31",
        }
    )
    assert "DUPLICATE_LINK" in codes(fixture_raw_intent)


def test_rejects_leaf_without_host(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["fabric"]["links"].remove(link(fixture_raw_intent, "leaf2", "host2"))
    assert "TOPOLOGY_HOST_LINKS" in codes(fixture_raw_intent)


def test_rejects_leaf_with_two_hosts(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["fabric"]["devices"].append(
        {"name": "host9", "role": "host", "mgmt_ipv4": "172.30.100.39", "gateway": "192.168.90.1"}
    )
    fixture_raw_intent["fabric"]["links"].append(
        {
            "a": {"device": "leaf1", "port": "Ethernet12", "ip": "192.168.90.1"},
            "z": {"device": "host9", "port": "eth1", "ip": "192.168.90.10"},
            "prefix": "192.168.90.0/24",
        }
    )
    fixture_raw_intent["policies"]["prefix_sets"][1]["entries"].append(
        {"prefix": "192.168.90.0/24"}
    )
    fixture_raw_intent["environments"]["full"]["devices"].append("host9")
    assert codes(fixture_raw_intent) == {"TOPOLOGY_HOST_LINKS"}


def test_rejects_host_selected_without_its_leaf(fixture_raw_intent: Raw) -> None:
    env = fixture_raw_intent["environments"]["minimal"]
    env["devices"] = ["spine1", "leaf1", "host1", "host2"]
    assert "TOPOLOGY_HOST_LINKS" in codes(fixture_raw_intent)


def test_rejects_environment_without_spine(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["environments"]["minimal"]["devices"] = ["leaf1", "host1"]
    assert "TOPOLOGY_INCOMPLETE" in codes(fixture_raw_intent)


@pytest.mark.parametrize(
    ("a", "z"),
    [("spine1", "spine2"), ("leaf1", "leaf2"), ("spine1", "host1"), ("leaf1", "spine1")],
)
def test_rejects_role_violations(fixture_raw_intent: Raw, a: str, z: str) -> None:
    fixture_raw_intent["fabric"]["links"].append(
        {
            "a": {"device": a, "port": "Ethernet40"},
            "z": {"device": z, "port": "eth5" if z.startswith("host") else "Ethernet40"},
            "prefix": "10.0.0.40/31",
        }
    )
    assert "ROLE_VIOLATION" in codes(fixture_raw_intent)


def test_rejects_host_link_declared_host_first(fixture_raw_intent: Raw) -> None:
    lk = link(fixture_raw_intent, "leaf1", "host1")
    lk["a"], lk["z"] = lk["z"], lk["a"]
    assert "ROLE_VIOLATION" in codes(fixture_raw_intent)


# ------------------------------------------------------------------ ports


@pytest.mark.parametrize("bad_port", ["Ethernet3", "Ethernet04", "eth1", "Ethernet-4", "Eth0"])
def test_rejects_impossible_switch_port(fixture_raw_intent: Raw, bad_port: str) -> None:
    link(fixture_raw_intent, "spine1", "leaf1")["a"]["port"] = bad_port
    assert "INVALID_PORT" in codes(fixture_raw_intent)


@pytest.mark.parametrize("bad_port", ["eth0", "Ethernet0", "ens3"])
def test_rejects_impossible_host_port(fixture_raw_intent: Raw, bad_port: str) -> None:
    link(fixture_raw_intent, "leaf1", "host1")["z"]["port"] = bad_port
    assert "INVALID_PORT" in codes(fixture_raw_intent)


def test_rejects_duplicate_port_on_device(fixture_raw_intent: Raw) -> None:
    link(fixture_raw_intent, "spine1", "leaf2")["a"]["port"] = "Ethernet0"
    assert "DUPLICATE_PORT" in codes(fixture_raw_intent)


# ------------------------------------------------------------------ policies


def test_rejects_mgmt_subnet_permitted_by_export(fixture_raw_intent: Raw) -> None:
    pol = policy(fixture_raw_intent, "FIX-EXPORT")
    pol["rules"].append({"seq": 5, "action": "permit", "match_prefix_set": "MGMT"})
    assert "MGMT_PREFIX_PERMITTED" in codes(fixture_raw_intent)


def test_rejects_export_policy_with_permit_default(fixture_raw_intent: Raw) -> None:
    pol = policy(fixture_raw_intent, "FIX-EXPORT")
    pol["rules"] = [r for r in pol["rules"] if r["match_prefix_set"] != "MGMT"]
    pol["default_action"] = "permit"
    assert "MGMT_PREFIX_PERMITTED" in codes(fixture_raw_intent)


def test_rejects_broad_permit_covering_mgmt(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["policies"]["prefix_sets"].append(
        {"name": "EVERYTHING", "entries": [{"prefix": "0.0.0.0/0", "le": 32}]}
    )
    policy(fixture_raw_intent, "FIX-EXPORT")["rules"].insert(
        0, {"seq": 1, "action": "permit", "match_prefix_set": "EVERYTHING"}
    )
    found = codes(fixture_raw_intent)
    assert {"MGMT_PREFIX_PERMITTED", "DEFAULT_ROUTE_PERMITTED"} <= found


def test_rejects_policy_reference_to_unknown_prefix_set(fixture_raw_intent: Raw) -> None:
    policy(fixture_raw_intent, "FIX-IMPORT")["rules"][0]["match_prefix_set"] = "NOPE"
    assert "UNKNOWN_REFERENCE" in codes(fixture_raw_intent)


def test_rejects_bgp_reference_to_unknown_policy(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["fabric"]["bgp"]["export_policy"] = "MISSING-POLICY"
    assert "UNKNOWN_REFERENCE" in codes(fixture_raw_intent)


def test_rejects_policy_direction_mismatch(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["fabric"]["bgp"]["export_policy"] = "FIX-IMPORT"
    assert "POLICY_DIRECTION_MISMATCH" in codes(fixture_raw_intent)


def test_rejects_export_policy_dropping_intended_prefix(fixture_raw_intent: Raw) -> None:
    pol = policy(fixture_raw_intent, "FIX-EXPORT")
    pol["rules"] = [r for r in pol["rules"] if r["match_prefix_set"] != "HOSTS"]
    assert "INTENDED_PREFIX_DENIED" in codes(fixture_raw_intent)


@pytest.mark.parametrize("knob", ["allowas_in", "as_override", "allowas-in"])
def test_rejects_forbidden_bgp_knobs(fixture_raw_intent: Raw, knob: str) -> None:
    fixture_raw_intent["fabric"]["bgp"][knob] = True
    assert "FORBIDDEN_BGP_KNOB" in codes(fixture_raw_intent)


def test_rejects_forbidden_knob_nested_in_policy(fixture_raw_intent: Raw) -> None:
    policy(fixture_raw_intent, "FIX-IMPORT")["allowas_in"] = 1
    assert "FORBIDDEN_BGP_KNOB" in codes(fixture_raw_intent)


# ------------------------------------------------------------------ BGP neighbors


def _fixture_sessions(raw: Raw) -> list[BgpSession]:
    bundle = parse_intent(raw)
    devices = {d.name: d for d in bundle.fabric.devices}
    return derive_sessions(devices, bundle.fabric.links, "FIX-IMPORT", "FIX-EXPORT")


def test_derived_sessions_are_symmetric(fixture_raw_intent: Raw) -> None:
    sessions = _fixture_sessions(fixture_raw_intent)
    assert len(sessions) == 8
    assert session_symmetry_problems(sessions) == []


def test_detects_bgp_neighbor_asn_mismatch(fixture_raw_intent: Raw) -> None:
    sessions = _fixture_sessions(fixture_raw_intent)
    sessions[0] = sessions[0].model_copy(update={"peer_asn": 65099})
    problems = session_symmetry_problems(sessions)
    assert problems and "ASN mismatch" in problems[0][1]


def test_detects_bgp_neighbor_missing_reverse(fixture_raw_intent: Raw) -> None:
    sessions = _fixture_sessions(fixture_raw_intent)
    dropped = sessions.pop()
    problems = session_symmetry_problems(sessions)
    assert any(s.peer_device == dropped.local_device for s, _ in problems)


def test_detects_bgp_neighbor_wrong_peer_ip(fixture_raw_intent: Raw) -> None:
    sessions = _fixture_sessions(fixture_raw_intent)
    sessions[0] = sessions[0].model_copy(update={"peer_ip": sessions[2].peer_ip})
    assert session_symmetry_problems(sessions)


def test_detects_ibgp_session(fixture_raw_intent: Raw) -> None:
    sessions = _fixture_sessions(fixture_raw_intent)
    s = sessions[0]
    sessions[0] = s.model_copy(update={"peer_asn": s.local_asn})
    assert any("eBGP" in reason for _, reason in session_symmetry_problems(sessions))


# ------------------------------------------------------------------ hosts


def test_rejects_host_gateway_mismatch(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "host1")["gateway"] = "192.168.10.254"
    assert "GATEWAY_MISMATCH" in codes(fixture_raw_intent)


def test_rejects_host_address_outside_link_prefix(fixture_raw_intent: Raw) -> None:
    link(fixture_raw_intent, "leaf1", "host1")["z"]["ip"] = "192.168.11.10"
    assert "INVALID_ADDRESS" in codes(fixture_raw_intent)


def test_rejects_host_without_gateway(fixture_raw_intent: Raw) -> None:
    del device(fixture_raw_intent, "host1")["gateway"]
    assert "ROLE_FIELD_MISMATCH" in codes(fixture_raw_intent)


# ------------------------------------------------------------------ references / telemetry


def test_rejects_link_to_unknown_device(fixture_raw_intent: Raw) -> None:
    link(fixture_raw_intent, "spine2", "leaf2")["z"]["device"] = "leaf7"
    assert "UNKNOWN_REFERENCE" in codes(fixture_raw_intent)


def test_rejects_environment_with_unknown_device(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["environments"]["minimal"]["devices"].append("leaf9")
    assert "UNKNOWN_REFERENCE" in codes(fixture_raw_intent)


def test_rejects_environment_name_mismatch(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["environments"]["minimal"]["name"] = "small"
    assert "ENVIRONMENT_NAME_MISMATCH" in codes(fixture_raw_intent)


def test_rejects_telemetry_target_not_in_inventory(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["telemetry"]["polling"]["targets"].append("leaf9")
    assert "TELEMETRY_TARGET_UNKNOWN" in codes(fixture_raw_intent)


def test_rejects_telemetry_target_that_is_a_host(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["telemetry"]["polling"]["targets"].append("host1")
    assert "TELEMETRY_TARGET_INVALID" in codes(fixture_raw_intent)


def test_rejects_switch_missing_from_telemetry_targets(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["telemetry"]["polling"]["targets"].remove("leaf2")
    assert "TELEMETRY_TARGET_MISSING" in codes(fixture_raw_intent)


# ------------------------------------------------------------------ schema hygiene


def test_rejects_unknown_field(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "leaf1")["colour"] = "blue"
    assert "SCHEMA_EXTRA_FORBIDDEN" in codes(fixture_raw_intent)


def test_rejects_latest_image_tag(fixture_raw_intent: Raw) -> None:
    fixture_raw_intent["fabric"]["platform"]["switch_image"] = "docker-sonic-vs:latest"
    assert "INVALID_IMAGE" in codes(fixture_raw_intent)


def test_collects_every_violation_not_just_the_first(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "leaf2")["mgmt_ipv4"] = "172.30.100.21"
    device(fixture_raw_intent, "host1")["gateway"] = "192.168.10.254"
    fixture_raw_intent["telemetry"]["polling"]["targets"].append("leaf9")
    link(fixture_raw_intent, "spine1", "leaf2")["a"]["port"] = "Ethernet0"
    assert {
        "DUPLICATE_IP",
        "GATEWAY_MISMATCH",
        "TELEMETRY_TARGET_UNKNOWN",
        "DUPLICATE_PORT",
    } <= codes(fixture_raw_intent)


def test_collects_multiple_schema_errors_across_files(fixture_raw_intent: Raw) -> None:
    device(fixture_raw_intent, "leaf1")["asn"] = 0
    fixture_raw_intent["telemetry"]["polling"]["exporter_port"] = 70000
    with pytest.raises(IntentError) as exc:
        parse_intent(fixture_raw_intent)
    locations = " ".join(v.location for v in exc.value.violations)
    assert "fabric.yml" in locations and "telemetry.yml" in locations


def test_fixture_yaml_roundtrip_is_stable(fixture_raw_intent: Raw) -> None:
    text = yaml.safe_dump(fixture_raw_intent)
    assert load_yaml_text(text, "fixture") == fixture_raw_intent
