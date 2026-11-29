"""SYNTHETIC INTENT GENERATOR -- FOR PERF/SCALE TESTS ONLY.

Builds a valid NetOps360 intent tree for an N-switch leaf-spine fabric (plus one
host per leaf) programmatically, so validation, derivation and rendering can be
timed at 5 / 50 / 500 switches. Nothing here is deployed: these fabrics exist only
as data. Addressing plan (no overlaps by construction, every rule in
``domain/validation.py`` satisfied):

* spines: 2 (N <= 10), 4 (N <= 100), else 8; leaves = N - spines; hosts = leaves
* management: 172.30.96.0/20, devices from .10 upward (room for ~4000 devices)
* loopbacks: 10.255.0.0/16, one /32 per switch
* fabric links: every leaf to every spine, /31s carved from 10.0.0.0/16
* host links: 10.200.0.0/14, one /24 per leaf (leaf .1, host .10)
* ASNs: spines 65000, leaves 65001.. (unique per leaf, all private 2-byte)
"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv4Network
from typing import Any

MGMT = IPv4Network("172.30.96.0/20")
LOOPBACKS = IPv4Network("10.255.0.0/16")
FABRIC = IPv4Network("10.0.0.0/16")
HOSTS = IPv4Network("10.200.0.0/14")
ENV = "scale"


def spine_count(switches: int) -> int:
    if switches <= 10:
        return 2
    if switches <= 100:
        return 4
    return 8


def synthetic_intent(switches: int) -> dict[str, Any]:
    """Raw intent dict (same shape as ``read_raw_intent``) for ``switches`` switches."""
    spines = spine_count(switches)
    leaves = switches - spines
    if leaves < 1:
        raise ValueError(f"{switches} switches leave no room for a leaf")
    if leaves > 500:
        raise ValueError("the synthetic ASN plan supports at most 500 leaves")
    mgmt_base = int(MGMT.network_address) + 10
    devices: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    k = 0  # running device index for mgmt and loopback addresses

    def mgmt(i: int) -> str:
        return str(IPv4Address(mgmt_base + i))

    for s in range(spines):
        devices.append(
            {
                "name": f"spine{s + 1}",
                "role": "spine",
                "asn": 65000,
                "loopback": f"{IPv4Address(int(LOOPBACKS.network_address) + k + 1)}/32",
                "mgmt_ipv4": mgmt(k),
            }
        )
        k += 1
    for j in range(leaves):
        devices.append(
            {
                "name": f"leaf{j + 1}",
                "role": "leaf",
                "asn": 65001 + j,
                "loopback": f"{IPv4Address(int(LOOPBACKS.network_address) + k + 1)}/32",
                "mgmt_ipv4": mgmt(k),
            }
        )
        k += 1
    for j in range(leaves):
        net = IPv4Network((int(HOSTS.network_address) + 256 * j, 24))
        devices.append(
            {
                "name": f"host{j + 1}",
                "role": "host",
                "mgmt_ipv4": mgmt(k),
                "gateway": str(net.network_address + 1),
            }
        )
        k += 1
    for s in range(spines):
        for j in range(leaves):
            base = int(FABRIC.network_address) + 2 * (s * leaves + j)
            links.append(
                {
                    "a": {"device": f"spine{s + 1}", "port": f"Ethernet{4 * j}"},
                    "z": {"device": f"leaf{j + 1}", "port": f"Ethernet{4 * s}"},
                    "prefix": f"{IPv4Address(base)}/31",
                }
            )
    for j in range(leaves):
        net = IPv4Network((int(HOSTS.network_address) + 256 * j, 24))
        links.append(
            {
                "a": {
                    "device": f"leaf{j + 1}",
                    "port": f"Ethernet{4 * spines}",
                    "ip": str(net.network_address + 1),
                },
                "z": {
                    "device": f"host{j + 1}",
                    "port": "eth1",
                    "ip": str(net.network_address + 10),
                },
                "prefix": str(net),
            }
        )
    switch_names = [d["name"] for d in devices if d["role"] != "host"]
    rules = [
        {"seq": 10, "action": "deny", "match_prefix_set": "MGMT"},
        {"seq": 20, "action": "deny", "match_prefix_set": "DEFAULT_ROUTE"},
        {"seq": 30, "action": "deny", "match_prefix_set": "FABRIC_P2P"},
        {"seq": 40, "action": "permit", "match_prefix_set": "LOOPBACKS"},
        {"seq": 50, "action": "permit", "match_prefix_set": "HOST_SUBNETS"},
    ]
    return {
        "fabric": {
            "schema_version": 1,
            "platform": {
                "switch_kind": "sonic-vs",
                "switch_image": "docker-sonic-vs:202511",
                "host_kind": "linux",
                "host_image": "alpine:3.22",
            },
            "management": {"network": "netops360-perf-mgmt", "subnet": str(MGMT)},
            "bgp": {
                "address_family": "ipv4_unicast",
                "import_policy": "FABRIC-IMPORT",
                "export_policy": "FABRIC-EXPORT",
                "timers": {"keepalive_seconds": 3, "hold_seconds": 9},
            },
            "devices": devices,
            "links": links,
        },
        "policies": {
            "schema_version": 1,
            "prefix_sets": [
                {"name": "LOOPBACKS", "entries": [{"prefix": str(LOOPBACKS), "ge": 32, "le": 32}]},
                {"name": "HOST_SUBNETS", "entries": [{"prefix": str(HOSTS), "ge": 24, "le": 24}]},
                {"name": "FABRIC_P2P", "entries": [{"prefix": str(FABRIC), "ge": 31, "le": 32}]},
                {"name": "MGMT", "entries": [{"prefix": str(MGMT), "le": 32}]},
                {"name": "DEFAULT_ROUTE", "entries": [{"prefix": "0.0.0.0/0"}]},
            ],
            "policies": [
                {
                    "name": "FABRIC-EXPORT",
                    "direction": "export",
                    "default_action": "deny",
                    "rules": rules,
                },
                {
                    "name": "FABRIC-IMPORT",
                    "direction": "import",
                    "default_action": "deny",
                    "rules": rules,
                },
            ],
        },
        "telemetry": {
            "schema_version": 1,
            "polling": {
                "exporter_listen": "172.31.250.1",
                "exporter_port": 9180,
                "scrape_interval_seconds": 15,
                "targets": switch_names,
            },
        },
        "environments": {
            ENV: {
                "schema_version": 1,
                "name": ENV,
                "description": f"synthetic {switches}-switch fabric (perf tests only)",
                "devices": [d["name"] for d in devices],
            }
        },
    }


def shape(switches: int) -> dict[str, int]:
    spines = spine_count(switches)
    leaves = switches - spines
    return {
        "switches": switches,
        "spines": spines,
        "leaves": leaves,
        "hosts": leaves,
        "fabric_links": spines * leaves,
        "bgp_sessions": spines * leaves,
    }
