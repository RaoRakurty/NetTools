"""Live check logic exercised offline on captured real outputs (MockTransport)."""

from __future__ import annotations

from ipaddress import IPv4Network

import pytest

from netops360.domain.derive import build_environment, build_expectations
from netops360.inventory.loader import load_and_validate
from netops360.lab.host_client import HostClient
from netops360.sonic.client import SonicClient
from netops360.transports.mock import MockTransport
from netops360.validation.live import bgp_established, check_host_config, check_routes

from contract_fixtures import fixture_text
from intent_fixtures import REPO_INTENT

pytestmark = [pytest.mark.unit, pytest.mark.contract, pytest.mark.offline]

MODEL = build_environment(load_and_validate(REPO_INTENT), "minimal")
EXP = build_expectations(MODEL)
SUMMARY = ("vtysh", "-c", "show bgp ipv4 unicast summary json")


def test_bgp_established_against_expectations() -> None:
    m = MockTransport("spine1", {SUMMARY: (0, fixture_text("bgp_summary.spine1.json"))})
    r = bgp_established(SonicClient(m), EXP["bgp"]["devices"]["spine1"])  # type: ignore[index]
    assert r.passed, r.detail
    m2 = MockTransport("spine1", {SUMMARY: (0, "{}")})
    r2 = bgp_established(SonicClient(m2), EXP["bgp"]["devices"]["spine1"])  # type: ignore[index]
    assert not r2.passed and {p["state"] for p in r2.detail["peers"]} == {"ABSENT"}


def test_host_config_check() -> None:
    m = MockTransport(
        "host1",
        {
            ("ip", "-o", "-4", "addr"): (0, fixture_text("host_ip_o_4_addr.host1.txt")),
            ("ip", "-4", "route"): (0, fixture_text("host_ip_4_route.host1.txt")),
        },
    )
    r = check_host_config(HostClient(m), MODEL.devices["host1"], IPv4Network("172.30.100.0/24"))
    assert r.passed, r.detail
    leaky = fixture_text("host_ip_4_route.host1.txt") + "default via 172.30.100.1 dev eth0\n"
    m.add(("ip", "-4", "route"), (0, leaky))
    r2 = check_host_config(HostClient(m), MODEL.devices["host1"], IPv4Network("172.30.100.0/24"))
    assert not r2.passed and not r2.detail["eth0_only_connected_mgmt"]


def test_route_check_single_prefix() -> None:
    p = "10.255.0.12/32"
    m = MockTransport(
        "leaf1",
        {
            ("vtysh", "-c", f"show ip route {p} json"): (
                0,
                fixture_text("frr_route.leaf1.10.255.0.12_32.json"),
            ),
            ("ip", "-j", "route", "show", p): (
                0,
                fixture_text("kernel_route.leaf1.10.255.0.12_32.json"),
            ),
            ("redis-cli", "-n", "0", "HGETALL", "ROUTE_TABLE:10.255.0.12"): (
                0,
                fixture_text("appl_db_route.leaf1.10.255.0.12.txt"),
            ),
            ("redis-cli", "-n", "1", "KEYS", "ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:*"): (
                0,
                fixture_text("asic_db_route_keys.leaf1.txt"),
            ),
        },
    )
    expected = [r for r in EXP["routes"]["leaf1"] if r["prefix"] == p]  # type: ignore[index]
    r = check_routes(SonicClient(m), expected)
    assert r.passed, r.detail
    wrong = [{**expected[0], "next_hops": ["10.0.0.6"]}]
    assert not check_routes(SonicClient(m), wrong).passed
