"""Inline intent fixtures and helpers for unit tests (fixtures only, no mocks of devices).

FIXTURE_INTENT_YAML is a small, self-contained intent tree used only by unit
tests (2 spines, 2 leaves, 2 hosts). Negative tests deep-copy it and break one
rule each. The real intent/ tree is exercised separately in test_repo_intent.py.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from netops360.domain.validation import validate_intent
from netops360.errors import IntentError, Violation
from netops360.inventory.loader import parse_intent

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_INTENT = REPO_ROOT / "intent"

FIXTURE_INTENT_YAML = """
fabric:
  schema_version: 1
  platform:
    switch_kind: sonic-vs
    switch_image: "docker-sonic-vs:fixture"
    host_image: "alpine:fixture"
  management: {network: fixture-mgmt, subnet: 172.30.100.0/24}
  bgp: {import_policy: FIX-IMPORT, export_policy: FIX-EXPORT}
  devices:
    - {name: spine1, role: spine, asn: 65000, loopback: 10.255.0.1/32, mgmt_ipv4: 172.30.100.11}
    - {name: spine2, role: spine, asn: 65000, loopback: 10.255.0.2/32, mgmt_ipv4: 172.30.100.12}
    - {name: leaf1, role: leaf, asn: 65001, loopback: 10.255.0.11/32, mgmt_ipv4: 172.30.100.21}
    - {name: leaf2, role: leaf, asn: 65002, loopback: 10.255.0.12/32, mgmt_ipv4: 172.30.100.22}
    - {name: host1, role: host, mgmt_ipv4: 172.30.100.31, gateway: 192.168.10.1}
    - {name: host2, role: host, mgmt_ipv4: 172.30.100.32, gateway: 192.168.20.1}
  links:
    - {a: {device: spine1, port: Ethernet0}, z: {device: leaf1, port: Ethernet0}, prefix: 10.0.0.0/31}
    - {a: {device: spine1, port: Ethernet4}, z: {device: leaf2, port: Ethernet0}, prefix: 10.0.0.2/31}
    - {a: {device: spine2, port: Ethernet0}, z: {device: leaf1, port: Ethernet4}, prefix: 10.0.0.6/31}
    - {a: {device: spine2, port: Ethernet4}, z: {device: leaf2, port: Ethernet4}, prefix: 10.0.0.8/31}
    - a: {device: leaf1, port: Ethernet8, ip: 192.168.10.1}
      z: {device: host1, port: eth1, ip: 192.168.10.10}
      prefix: 192.168.10.0/24
    - a: {device: leaf2, port: Ethernet8, ip: 192.168.20.1}
      z: {device: host2, port: eth1, ip: 192.168.20.10}
      prefix: 192.168.20.0/24
policies:
  schema_version: 1
  prefix_sets:
    - {name: LOOPBACKS, entries: [{prefix: 10.255.0.0/24, ge: 32, le: 32}]}
    - {name: HOSTS, entries: [{prefix: 192.168.10.0/24}, {prefix: 192.168.20.0/24}]}
    - {name: MGMT, entries: [{prefix: 172.30.100.0/24, le: 32}]}
    - {name: DEFAULT, entries: [{prefix: 0.0.0.0/0}]}
  policies:
    - name: FIX-EXPORT
      direction: export
      rules:
        - {seq: 10, action: deny, match_prefix_set: MGMT}
        - {seq: 20, action: deny, match_prefix_set: DEFAULT}
        - {seq: 30, action: permit, match_prefix_set: LOOPBACKS}
        - {seq: 40, action: permit, match_prefix_set: HOSTS}
    - name: FIX-IMPORT
      direction: import
      rules:
        - {seq: 10, action: deny, match_prefix_set: MGMT}
        - {seq: 20, action: deny, match_prefix_set: DEFAULT}
        - {seq: 30, action: permit, match_prefix_set: LOOPBACKS}
        - {seq: 40, action: permit, match_prefix_set: HOSTS}
telemetry:
  schema_version: 1
  polling: {exporter_port: 9180, scrape_interval_seconds: 15, targets: [spine1, spine2, leaf1, leaf2]}
environments:
  full: {schema_version: 1, name: full, devices: [spine1, spine2, leaf1, leaf2, host1, host2]}
  minimal: {schema_version: 1, name: minimal, devices: [spine1, leaf1, leaf2, host1, host2]}
"""

_FIXTURE_INTENT: dict[str, Any] = yaml.safe_load(FIXTURE_INTENT_YAML)


def fresh_fixture_intent() -> dict[str, Any]:
    """A fresh, mutable copy of the valid fixture intent."""
    return copy.deepcopy(_FIXTURE_INTENT)


def collect_violations(raw: dict[str, Any]) -> list[Violation]:
    """Schema + cross-object violations for a raw intent dict (empty = valid)."""
    try:
        bundle = parse_intent(raw)
    except IntentError as exc:
        return list(exc.violations)
    return validate_intent(bundle)


def codes(raw: dict[str, Any]) -> set[str]:
    return {v.code for v in collect_violations(raw)}


def device(raw: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = next(d for d in raw["fabric"]["devices"] if d["name"] == name)
    return found


def link(raw: dict[str, Any], a: str, z: str) -> dict[str, Any]:
    found: dict[str, Any] = next(
        lk for lk in raw["fabric"]["links"] if lk["a"]["device"] == a and lk["z"]["device"] == z
    )
    return found


def policy(raw: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = next(p for p in raw["policies"]["policies"] if p["name"] == name)
    return found
