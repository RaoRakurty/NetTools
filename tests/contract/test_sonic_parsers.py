"""Parsers against real outputs captured from docker-sonic-vs 202511 build 1290417."""

from __future__ import annotations

import json
from ipaddress import IPv4Interface

import pytest

from netops360.sonic.client import BGP_CFG_DAEMONS, PINNED_IDENTITY
from netops360.sonic.parsers import (
    appl_db_route_key,
    asic_route_prefixes,
    map_clab_to_sonic,
    parse_appl_db_route,
    parse_bgp_summary,
    parse_busybox_ip_o_addr,
    parse_busybox_ip_route,
    parse_frr_route,
    parse_ip_j_addr,
    parse_kernel_route,
    parse_lanemap,
    parse_ping,
    parse_redis_hgetall,
    parse_redis_keys,
    parse_sha256sum,
    parse_sonic_version,
    parse_supervisorctl_status,
)

from contract_fixtures import fixture_text

pytestmark = [pytest.mark.contract, pytest.mark.offline]


def test_sonic_version_is_pinned_identity() -> None:
    v = parse_sonic_version(fixture_text("sonic_version.yml"))
    assert {k: getattr(v, k) for k in PINNED_IDENTITY} == PINNED_IDENTITY
    assert v.sonic_os_version == "13"


def test_supervisorctl_status() -> None:
    svc = parse_supervisorctl_status(fixture_text("supervisorctl_status.leaf1.txt"))
    for name in ("orchagent", "syncd", "zebra", "bgpd", "intfmgrd", "portmgrd"):
        assert svc[name] == "RUNNING"
    assert svc["start.sh"] == "EXITED"
    assert svc["arp_update"] == "STOPPED"


def test_interface_mapping_from_lanemap_and_config_db() -> None:
    cfg = json.loads(fixture_text("config_db.leaf1.json"))
    leaf = map_clab_to_sonic(parse_lanemap(fixture_text("lanemap.leaf1.ini")), cfg)
    assert leaf == {"eth1": "Ethernet0", "eth3": "Ethernet8"}
    # spine lanes are the same hwsku, so the leaf CONFIG_DB PORT table resolves them
    spine = map_clab_to_sonic(parse_lanemap(fixture_text("lanemap.spine1.ini")), cfg)
    assert spine == {"eth1": "Ethernet0", "eth2": "Ethernet4"}


def test_config_db_managed_tables_observed_shape() -> None:
    cfg = json.loads(fixture_text("config_db.leaf1.json"))
    assert cfg["LOOPBACK_INTERFACE"] == {"Loopback0": {}, "Loopback0|10.255.0.11/32": {}}
    assert cfg["INTERFACE"]["Ethernet0|10.0.0.1/31"] == {}
    assert cfg["PORT"]["Ethernet0"]["admin_status"] == "up"
    assert "switch_type" not in cfg["DEVICE_METADATA"]["localhost"]  # normalized by bootstrap


def test_bgp_summary_established() -> None:
    peers = parse_bgp_summary(fixture_text("bgp_summary.spine1.json"))
    assert sorted(peers) == ["10.0.0.1", "10.0.0.3"]
    assert {p.state for p in peers.values()} == {"Established"}
    assert peers["10.0.0.1"].remote_as == 65001
    assert peers["10.0.0.3"].remote_as == 65002
    assert peers["10.0.0.1"].local_as == 65000


def test_bgp_summary_no_instance() -> None:
    assert parse_bgp_summary("% BGP instance not found\n") == {}
    assert parse_bgp_summary("{}\n") == {}


def test_frr_routes() -> None:
    lo = parse_frr_route(fixture_text("frr_route.leaf1.10.255.0.12_32.json"), "10.255.0.12/32")
    assert lo is not None and lo.protocol == "bgp"
    assert lo.next_hops == ("10.0.0.0",) and lo.interfaces == ("Ethernet0",)
    host = parse_frr_route(fixture_text("frr_route.leaf1.192.168.20.0_24.json"), "192.168.20.0/24")
    assert host is not None and host.next_hops == ("10.0.0.0",)
    assert parse_frr_route(fixture_text("frr_route.leaf1.absent.json"), "192.168.99.0/24") is None


def test_kernel_routes() -> None:
    lo = parse_kernel_route(
        fixture_text("kernel_route.leaf1.10.255.0.12_32.json"), "10.255.0.12/32"
    )
    assert lo is not None and lo.protocol == "bgp" and lo.next_hops == ("10.0.0.0",)
    assert (
        parse_kernel_route(fixture_text("kernel_route.leaf1.absent.json"), "192.168.99.0/24")
        is None
    )


def test_appl_db_route() -> None:
    assert appl_db_route_key("10.255.0.12/32") == "ROUTE_TABLE:10.255.0.12"
    assert appl_db_route_key("192.168.20.0/24") == "ROUTE_TABLE:192.168.20.0/24"
    fields = parse_redis_hgetall(fixture_text("appl_db_route.leaf1.10.255.0.12.txt"))
    r = parse_appl_db_route(fields, "10.255.0.12/32")
    assert r is not None and r.next_hops == ("10.0.0.0",) and r.interfaces == ("Ethernet0",)
    absent = parse_redis_hgetall(fixture_text("appl_db_route.leaf1.absent.txt"))
    assert parse_appl_db_route(absent, "192.168.99.0/24") is None


def test_appl_db_port_table() -> None:
    f = parse_redis_hgetall(fixture_text("appl_db_port_table.leaf1.Ethernet0.txt"))
    assert f["admin_status"] == "up" and f["oper_status"] == "up"
    assert f["lanes"] == "25,26,27,28"


def test_asic_db_route_entries() -> None:
    prefixes = asic_route_prefixes(parse_redis_keys(fixture_text("asic_db_route_keys.leaf1.txt")))
    assert {"10.255.0.12/32", "10.255.0.1/32", "192.168.20.0/24"} <= prefixes


def test_ip_j_addr() -> None:
    addrs = {(a.ifname, a.address) for a in parse_ip_j_addr(fixture_text("ip_j_addr.leaf1.json"))}
    assert ("Ethernet0", IPv4Interface("10.0.0.1/31")) in addrs
    assert ("Ethernet8", IPv4Interface("192.168.10.1/24")) in addrs
    assert ("Loopback0", IPv4Interface("10.255.0.11/32")) in addrs


def test_saved_file_digests() -> None:
    d = parse_sha256sum(fixture_text("sha256sum.leaf1.txt"))
    assert sorted(d) == ["/etc/frr/frr.conf", "/etc/sonic/config_db.json"]


def test_no_bgp_config_daemons_or_gnmi() -> None:
    procs = fixture_text("ps_args.leaf1.txt")
    assert not any(d in procs for d in BGP_CFG_DAEMONS)
    assert "gnmi" not in procs and "telemetry" not in procs
    assert fixture_text("which_gnmi.leaf1.txt").strip() == "rc=1"


def test_alpine_host_outputs() -> None:
    addrs = parse_busybox_ip_o_addr(fixture_text("host_ip_o_4_addr.host1.txt"))
    assert ("eth1", IPv4Interface("192.168.10.10/24")) in addrs
    assert ("eth0", IPv4Interface("172.30.100.31/24")) in addrs
    routes = parse_busybox_ip_route(fixture_text("host_ip_4_route.host1.txt"))
    defaults = [r for r in routes if r.dst == "default"]
    assert [(r.via, r.dev) for r in defaults] == [("192.168.10.1", "eth1")]
    assert [(r.dst, r.via) for r in routes if r.dev == "eth0"] == [("172.30.100.0/24", None)]


def test_ping_summaries() -> None:
    assert parse_ping(fixture_text("host_ping_ok.host1.txt")) == (3, 3)
    assert parse_ping(fixture_text("host_ping_fail.host1.txt")) == (3, 0)
