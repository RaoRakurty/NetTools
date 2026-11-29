"""Port-name mapping and prefix-policy evaluation helpers."""

from __future__ import annotations

from ipaddress import IPv4Network

import pytest

from netops360.domain.models import Policy, PolicyRule, PrefixEntry, PrefixSet
from netops360.domain.policy import (
    entry_covers_space,
    entry_matches,
    entry_may_match_within,
    evaluate,
    may_permit_within,
)
from netops360.domain.ports import (
    clab_iface_to_sonic_port,
    sonic_port_index,
    sonic_port_to_clab_iface,
    validate_host_port,
)
from netops360.errors import PortNameError

pytestmark = [pytest.mark.unit, pytest.mark.offline]


@pytest.mark.parametrize(
    ("sonic", "clab"),
    [("Ethernet0", "eth1"), ("Ethernet4", "eth2"), ("Ethernet8", "eth3"), ("Ethernet124", "eth32")],
)
def test_sonic_to_clab_mapping(sonic: str, clab: str) -> None:
    assert sonic_port_to_clab_iface(sonic) == clab
    assert clab_iface_to_sonic_port(clab) == sonic


@pytest.mark.parametrize(
    "bad", ["Ethernet1", "Ethernet2", "Ethernet06", "ethernet0", "Ethernet", ""]
)
def test_rejects_non_multiple_of_four_or_malformed(bad: str) -> None:
    with pytest.raises(PortNameError):
        sonic_port_index(bad)


def test_eth0_is_management_not_a_data_port() -> None:
    with pytest.raises(PortNameError):
        clab_iface_to_sonic_port("eth0")
    with pytest.raises(PortNameError):
        validate_host_port("eth0")
    assert validate_host_port("eth1") == "eth1"


def _entry(prefix: str, ge: int | None = None, le: int | None = None) -> PrefixEntry:
    return PrefixEntry(prefix=IPv4Network(prefix), ge=ge, le=le)


def test_prefix_entry_semantics() -> None:
    exact = _entry("192.168.10.0/24")
    assert entry_matches(exact, IPv4Network("192.168.10.0/24"))
    assert not entry_matches(exact, IPv4Network("192.168.10.0/25"))
    loops = _entry("10.255.0.0/24", ge=32, le=32)
    assert entry_matches(loops, IPv4Network("10.255.0.11/32"))
    assert not entry_matches(loops, IPv4Network("10.255.0.0/24"))
    only_le = _entry("172.30.100.0/24", le=32)
    assert only_le.length_range == (24, 32)
    assert _entry("10.0.0.0/8", ge=16).length_range == (16, 32)


def test_space_helpers() -> None:
    mgmt = IPv4Network("172.30.100.0/24")
    assert entry_covers_space(_entry("172.30.100.0/24", le=32), mgmt)
    assert not entry_covers_space(_entry("172.30.100.0/24"), mgmt)
    assert entry_may_match_within(_entry("0.0.0.0/0", le=32), mgmt)
    assert not entry_may_match_within(_entry("0.0.0.0/0", le=16), mgmt)
    assert entry_may_match_within(_entry("172.30.100.128/25"), mgmt)
    assert not entry_may_match_within(_entry("10.0.0.0/8", le=32), mgmt)


def test_first_match_evaluation_and_leak_detection() -> None:
    sets = {
        "MGMT": PrefixSet(name="MGMT", entries=[_entry("172.30.100.0/24", le=32)]),
        "ALL": PrefixSet(name="ALL", entries=[_entry("0.0.0.0/0", le=32)]),
    }
    safe = Policy(
        name="SAFE",
        direction="export",
        rules=[
            PolicyRule(seq=10, action="deny", match_prefix_set="MGMT"),
            PolicyRule(seq=20, action="permit", match_prefix_set="ALL"),
        ],
    )
    assert evaluate(safe, sets, IPv4Network("172.30.100.11/32")) == "deny"
    assert evaluate(safe, sets, IPv4Network("10.0.0.0/31")) == "permit"
    assert not may_permit_within(safe, sets, IPv4Network("172.30.100.0/24"))
    # Same rules, wrong order: the broad permit now leaks mgmt.
    leaky = safe.model_copy(
        update={"rules": [PolicyRule(seq=5, action="permit", match_prefix_set="ALL"), *safe.rules]}
    )
    assert may_permit_within(leaky, sets, IPv4Network("172.30.100.0/24"))
