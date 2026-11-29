"""ASIC_DB ECMP resolution + full-env route views against real docker-sonic-vs captures.

Fixtures (README): leaf1/spine1 of the running netops360-full lab, read-only redis-cli.
"""

from __future__ import annotations

import json

import pytest

from netops360.sonic.client import SonicClient
from netops360.sonic.parsers import (
    AsicRoute,
    asic_route_key_index,
    parse_appl_db_route,
    parse_bgp_summary,
    parse_frr_route,
    parse_kernel_route,
    parse_ping_seqs,
    parse_redis_hgetall,
    parse_redis_keys,
    resolve_asic_route,
)
from netops360.transports.mock import MockTransport
from netops360.validation.live import asic_summary, check_ecmp_asic

from contract_fixtures import REPO_ROOT, fixture_text

pytestmark = [pytest.mark.contract, pytest.mark.offline]

REMOTE = ["10.255.0.12/32", "10.255.0.13/32", "192.168.20.0/24", "192.168.30.0/24"]


def _objects(dev: str) -> dict[str, dict[str, str]]:
    raw: dict[str, str] = json.loads(fixture_text(f"asic_db_hgetall.full.{dev}.json"))
    return {k: parse_redis_hgetall(v) for k, v in raw.items()}


def _resolve(dev: str, prefix: str) -> AsicRoute:
    objs = _objects(dev)
    keys = parse_redis_keys(fixture_text(f"asic_db_route_keys.full.{dev}.txt"))
    index = asic_route_key_index(keys)
    key = index.get(prefix)
    return resolve_asic_route(prefix, objs.get(key) if key else None, objs)


def test_route_key_index_has_every_programmed_prefix() -> None:
    keys = parse_redis_keys(fixture_text("asic_db_route_keys.full.leaf1.txt"))
    index = asic_route_key_index(keys)
    for p in [*REMOTE, "10.255.0.1/32", "10.255.0.2/32", "192.168.10.0/24", "0.0.0.0/0"]:
        assert p in index


@pytest.mark.parametrize("prefix", REMOTE)
def test_leaf1_remote_prefixes_use_two_member_ecmp_group(prefix: str) -> None:
    a = _resolve("leaf1", prefix)
    assert a.kind == "next_hop_group"
    assert a.group_type == "SAI_NEXT_HOP_GROUP_TYPE_DYNAMIC_UNORDERED_ECMP"
    assert a.member_count == 2
    assert a.next_hops == ("10.0.0.0", "10.0.0.6")


def test_all_remote_prefixes_share_one_group() -> None:
    oids = {_resolve("leaf1", p).target_oid for p in REMOTE}
    assert len(oids) == 1


def test_single_path_routes_point_at_next_hop() -> None:
    a = _resolve("leaf1", "10.255.0.1/32")
    assert (a.kind, a.next_hops, a.member_count) == ("next_hop", ("10.0.0.0",), 1)
    b = _resolve("spine1", "192.168.10.0/24")
    assert (b.kind, b.next_hops) == ("next_hop", ("10.0.0.1",))


def test_connected_local_and_absent_routes() -> None:
    assert _resolve("leaf1", "192.168.10.0/24").kind == "other"
    assert _resolve("spine1", "10.255.0.1/32").kind == "other"
    assert _resolve("leaf1", "192.168.99.0/24").kind == "absent"


def _asic_mock(dev: str) -> MockTransport:
    raw: dict[str, str] = json.loads(fixture_text(f"asic_db_hgetall.full.{dev}.json"))
    m = MockTransport(
        dev,
        {
            ("redis-cli", "-n", "1", "KEYS", "ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:*"): (
                0,
                fixture_text(f"asic_db_route_keys.full.{dev}.txt"),
            ),
            ("redis-cli", "-n", "1", "KEYS", "ASIC_STATE:SAI_OBJECT_TYPE_NEXT_HOP*"): (
                0,
                fixture_text(f"asic_db_nexthop_keys.full.{dev}.txt"),
            ),
        },
    )
    for k, v in raw.items():
        m.add(("redis-cli", "-n", "1", "HGETALL", k), (0, v))
    return m


def test_client_walk_and_ecmp_asic_check_against_full_expectations() -> None:
    exp = json.loads(
        (REPO_ROOT / "artifacts/generated/full/validation/expectations.json").read_text()
    )
    r = check_ecmp_asic(SonicClient(_asic_mock("leaf1")), exp["routes"]["leaf1"])
    assert r.passed, r.detail
    assert r.detail["limitation"] == (
        "virtual ASIC: SAI programming only; no hashing/line-rate claims"
    )
    # a degraded expectation (one path) must NOT match the 2-member group
    degraded = [
        {**e, "next_hops": e["next_hops"][:1], "ecmp_paths": 1} for e in exp["routes"]["leaf1"]
    ]
    assert not check_ecmp_asic(SonicClient(_asic_mock("leaf1")), degraded).passed


def test_asic_summary_strings() -> None:
    assert asic_summary(_resolve("leaf1", "192.168.20.0/24")) == "group[2]:10.0.0.0,10.0.0.6"
    assert asic_summary(_resolve("leaf1", "10.255.0.2/32")) == "nh:10.0.0.6"


def test_full_env_ecmp_in_frr_kernel_appl() -> None:
    p = "192.168.20.0/24"
    frr = parse_frr_route(fixture_text("frr_route.full.leaf1.192.168.20.0_24.json"), p)
    kern = parse_kernel_route(fixture_text("kernel_route.full.leaf1.192.168.20.0_24.json"), p)
    appl = parse_appl_db_route(
        parse_redis_hgetall(fixture_text("appl_db_route.full.leaf1.192.168.20.0_24.txt")), p
    )
    for view in (frr, kern, appl):
        assert view is not None and view.next_hops == ("10.0.0.0", "10.0.0.6")
        assert view.interfaces == ("Ethernet0", "Ethernet4")
    assert frr is not None and frr.protocol == "bgp"


def test_full_env_leaf_has_two_established_uplinks() -> None:
    peers = parse_bgp_summary(fixture_text("bgp_summary.full.leaf1.json"))
    assert {ip: p.state for ip, p in peers.items()} == {
        "10.0.0.0": "Established",
        "10.0.0.6": "Established",
    }
    assert {p.remote_as for p in peers.values()} == {65000}


def test_ping_seqs() -> None:
    assert parse_ping_seqs(fixture_text("host_ping_ok.host1.txt")) == {0, 1, 2}
    assert parse_ping_seqs(fixture_text("host_ping_fail.host1.txt")) == frozenset()


def test_route_get_flow_choice() -> None:
    from netops360.sonic.parsers import parse_route_get

    assert parse_route_get(fixture_text("ip_route_get.full.leaf2.txt")) == ("10.0.0.8", "Ethernet4")
