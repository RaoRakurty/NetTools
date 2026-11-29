"""FRR owned-construct parser/differ, using running configs captured from the real image."""

from __future__ import annotations

import pytest

from netops360.sonic.frr_config import (
    FrrParseError,
    compute_delta,
    owned_equal,
    parse_frr_config,
)

from contract_fixtures import GENERATED_MINIMAL, fixture_text

pytestmark = [pytest.mark.unit, pytest.mark.contract, pytest.mark.offline]


def _candidate(dev: str) -> str:
    return (GENERATED_MINIMAL / "sonic" / dev / "frr.conf").read_text()


@pytest.mark.parametrize("dev", ["leaf1", "spine1"])
def test_captured_running_equals_generated_candidate(dev: str) -> None:
    running = parse_frr_config(fixture_text(f"frr_running_config.{dev}.txt"))
    assert compute_delta(running, parse_frr_config(_candidate(dev))) == []
    assert running.bgp is not None and not running.unsupported


def test_non_owned_lines_are_ignored() -> None:
    running = parse_frr_config(fixture_text("frr_running_config.leaf1.txt"))
    flat = repr(running)
    for not_owned in ("hostname", "fpm address", "nht resolve-via-default", "frr version"):
        assert not_owned not in flat


def test_empty_running_gets_full_candidate_in_order() -> None:
    bare = (
        "Building configuration...\n\nCurrent configuration:\n!\nfrr version 10.4.1\n"
        "frr defaults traditional\nhostname leaf1\n!\nip nht resolve-via-default\n!\nend\n"
    )
    delta = compute_delta(parse_frr_config(bare), parse_frr_config(_candidate("leaf1")))
    first_rm = next(i for i, ln in enumerate(delta) if ln.startswith("route-map "))
    bgp = delta.index("router bgp 65001")
    assert all(ln.startswith("ip prefix-list ") for ln in delta[:first_rm])
    assert first_rm < bgp and delta[-1] == "exit"
    # applying the delta text to the bare config must yield the candidate
    assert owned_equal(parse_frr_config("\n".join(delta)), parse_frr_config(_candidate("leaf1")))


def test_extra_constructs_are_removed_after_bgp() -> None:
    running_text = fixture_text("frr_running_config.leaf1.txt").replace(
        "!\nroute-map FABRIC-EXPORT deny 10\n",
        "ip prefix-list T1 seq 10 permit 10.9.0.0/16 le 24\n!\n"
        "route-map OLD permit 10\n match ip address prefix-list T1\nexit\n!\n"
        "route-map FABRIC-EXPORT deny 10\n",
        1,
    )
    delta = compute_delta(parse_frr_config(running_text), parse_frr_config(_candidate("leaf1")))
    assert delta == [
        "no route-map OLD permit 10",
        "no ip prefix-list T1 seq 10 permit 10.9.0.0/16 le 24",
    ]


def test_changed_route_map_body_is_replaced() -> None:
    running_text = fixture_text("frr_running_config.leaf1.txt").replace(
        "route-map FABRIC-IMPORT permit 40\n match ip address prefix-list LOOPBACKS\n",
        "route-map FABRIC-IMPORT permit 40\n match ip address prefix-list MGMT\n",
    )
    delta = compute_delta(parse_frr_config(running_text), parse_frr_config(_candidate("leaf1")))
    assert delta == [
        "no route-map FABRIC-IMPORT permit 40",
        "route-map FABRIC-IMPORT permit 40",
        " match ip address prefix-list LOOPBACKS",
        "exit",
    ]


def test_changed_prefix_list_entry_is_replaced() -> None:
    running_text = fixture_text("frr_running_config.leaf1.txt").replace(
        "LOOPBACKS seq 10 permit 10.255.0.0/24 ge 32", "LOOPBACKS seq 10 permit 10.255.0.0/16 ge 32"
    )
    delta = compute_delta(parse_frr_config(running_text), parse_frr_config(_candidate("leaf1")))
    assert delta == [
        "no ip prefix-list LOOPBACKS seq 10 permit 10.255.0.0/16 ge 32",
        "ip prefix-list LOOPBACKS seq 10 permit 10.255.0.0/24 ge 32",
    ]


def test_stray_neighbor_removed_and_af_lines_restored() -> None:
    running_text = (
        fixture_text("frr_running_config.leaf1.txt")
        .replace(
            " neighbor 10.0.0.0 description spine1:Ethernet0\n",
            " neighbor 10.0.0.0 description spine1:Ethernet0\n neighbor 10.0.0.9 remote-as 65009\n",
        )
        .replace("  maximum-paths 8\n", "")
        .replace("  network 192.168.10.0/24\n", "  network 192.168.77.0/24\n")
    )
    delta = compute_delta(parse_frr_config(running_text), parse_frr_config(_candidate("leaf1")))
    assert delta == [
        "router bgp 65001",
        " no neighbor 10.0.0.9",
        " address-family ipv4 unicast",
        "  no network 192.168.77.0/24",
        "  network 192.168.10.0/24",
        "  maximum-paths 8",
        " exit-address-family",
        "exit",
    ]


def test_neighbor_remote_as_change_resets_neighbor() -> None:
    running_text = fixture_text("frr_running_config.leaf1.txt").replace(
        "neighbor 10.0.0.0 remote-as 65000", "neighbor 10.0.0.0 remote-as 65099"
    )
    delta = compute_delta(parse_frr_config(running_text), parse_frr_config(_candidate("leaf1")))
    assert delta == [
        "router bgp 65001",
        " no neighbor 10.0.0.0",
        " neighbor 10.0.0.0 remote-as 65000",
        " neighbor 10.0.0.0 description spine1:Ethernet0",
        " address-family ipv4 unicast",
        "  neighbor 10.0.0.0 route-map FABRIC-IMPORT in",
        "  neighbor 10.0.0.0 route-map FABRIC-EXPORT out",
        " exit-address-family",
        "exit",
    ]


def test_asn_change_replaces_instance() -> None:
    running_text = fixture_text("frr_running_config.leaf1.txt").replace(
        "router bgp 65001", "router bgp 65555"
    )
    delta = compute_delta(parse_frr_config(running_text), parse_frr_config(_candidate("leaf1")))
    assert delta[0] == "no router bgp 65555"
    assert delta[1] == "router bgp 65001"


def test_unmodelled_owned_construct_fails_closed() -> None:
    running_text = fixture_text("frr_running_config.leaf1.txt") + "router bgp 65001 vrf red\nexit\n"
    running = parse_frr_config(running_text)
    assert running.unsupported
    with pytest.raises(FrrParseError):
        compute_delta(running, parse_frr_config(_candidate("leaf1")))
