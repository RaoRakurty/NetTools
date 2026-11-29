"""FRR renderer: canonical prefix-lists, first-match route-maps, explicit final deny."""

from __future__ import annotations

from ipaddress import IPv4Network

import pytest

from netops360.domain.derive import build_environment
from netops360.domain.models import PolicyIntent, PrefixEntry
from netops360.errors import GenerationError
from netops360.inventory.loader import load_and_validate
from netops360.rendering.frr import prefix_entry_spec, render_frr_lines
from netops360.rendering.generator import render_environment
from netops360.sonic.frr_config import parse_frr_config

from intent_fixtures import REPO_INTENT

pytestmark = [pytest.mark.unit, pytest.mark.offline]


@pytest.mark.parametrize(
    ("entry", "spec"),
    [
        ({"prefix": "0.0.0.0/0"}, "0.0.0.0/0"),
        ({"prefix": "10.255.0.0/24", "ge": 32, "le": 32}, "10.255.0.0/24 ge 32"),
        ({"prefix": "10.0.0.0/24", "ge": 31, "le": 32}, "10.0.0.0/24 ge 31"),
        ({"prefix": "10.0.0.0/24", "ge": 25, "le": 30}, "10.0.0.0/24 ge 25 le 30"),
        ({"prefix": "172.30.100.0/24", "le": 32}, "172.30.100.0/24 le 32"),
        ({"prefix": "10.0.0.0/24", "ge": 24, "le": 28}, "10.0.0.0/24 le 28"),  # ge == len dropped
        ({"prefix": "10.0.0.0/24", "ge": 24, "le": 24}, "10.0.0.0/24"),
    ],
)
def test_prefix_entry_spec_is_canonical(entry: dict[str, object], spec: str) -> None:
    assert prefix_entry_spec(PrefixEntry.model_validate(entry)) == spec


@pytest.fixture(scope="module")
def minimal_files() -> dict[str, bytes]:
    return render_environment(load_and_validate(REPO_INTENT), "minimal")


def test_frr_conf_rendered_for_every_switch_and_in_manifest(
    minimal_files: dict[str, bytes],
) -> None:
    for dev in ("spine1", "leaf1", "leaf2"):
        assert f"sonic/{dev}/frr.conf" in minimal_files
        assert f'"sonic/{dev}/frr.conf"'.encode() in minimal_files["manifest.json"]
    assert not any(p.startswith("sonic/host") for p in minimal_files)


def test_leaf1_frr_content(minimal_files: dict[str, bytes]) -> None:
    text = minimal_files["sonic/leaf1/frr.conf"].decode()
    lines = text.splitlines()
    assert "router bgp 65001" in lines
    assert " bgp router-id 10.255.0.11" in lines
    assert " neighbor 10.0.0.0 remote-as 65000" in lines
    assert " neighbor 10.0.0.0 description spine1:Ethernet0" in lines
    assert "  network 10.255.0.11/32" in lines and "  network 192.168.10.0/24" in lines
    assert "  neighbor 10.0.0.0 route-map FABRIC-IMPORT in" in lines
    assert "  neighbor 10.0.0.0 route-map FABRIC-EXPORT out" in lines
    assert "  maximum-paths 8" in lines
    assert "ip prefix-list LOOPBACKS seq 10 permit 10.255.0.0/24 ge 32" in lines
    for forbidden in ("allowas-in", "as-override", "ebgp-requires-policy"):
        assert forbidden not in text


def test_spine_originates_only_loopback(minimal_files: dict[str, bytes]) -> None:
    lines = minimal_files["sonic/spine1/frr.conf"].decode().splitlines()
    assert [ln for ln in lines if ln.startswith("  network ")] == ["  network 10.255.0.1/32"]
    assert " neighbor 10.0.0.1 description leaf1:Ethernet0" in lines
    assert " neighbor 10.0.0.3 description leaf2:Ethernet0" in lines


def test_route_maps_are_first_match_with_explicit_final_deny(
    minimal_files: dict[str, bytes],
) -> None:
    cfg = parse_frr_config(minimal_files["sonic/leaf1/frr.conf"].decode())
    export = sorted(
        (s, e.action, e.body) for (n, s), e in cfg.route_maps.items() if n == "FABRIC-EXPORT"
    )
    assert export == [
        (10, "deny", ("match ip address prefix-list MGMT",)),
        (20, "deny", ("match ip address prefix-list DEFAULT_ROUTE",)),
        (30, "deny", ("match ip address prefix-list FABRIC_P2P",)),
        (40, "permit", ("match ip address prefix-list LOOPBACKS",)),
        (50, "permit", ("match ip address prefix-list HOST_SUBNETS",)),
        (65535, "deny", ()),
    ]
    assert cfg.bgp is not None and cfg.bgp.asn == 65001 and not cfg.unsupported


def test_rule_seq_colliding_with_final_entry_is_rejected() -> None:
    bundle = load_and_validate(REPO_INTENT)
    model = build_environment(bundle, "minimal")
    raw = bundle.policies.model_dump(mode="json")
    raw["policies"][0]["rules"][0]["seq"] = 65535
    bad = PolicyIntent.model_validate(raw)
    with pytest.raises(GenerationError, match="collides"):
        render_frr_lines(model.devices["leaf1"], bad)


def test_hosts_have_no_frr_config() -> None:
    bundle = load_and_validate(REPO_INTENT)
    model = build_environment(bundle, "minimal")
    with pytest.raises(GenerationError):
        render_frr_lines(model.devices["host1"], bundle.policies)


def test_networks_sorted_numerically() -> None:
    bundle = load_and_validate(REPO_INTENT)
    lines = render_frr_lines(build_environment(bundle, "minimal").devices["leaf2"], bundle.policies)
    nets = [IPv4Network(ln.split()[1]) for ln in lines if ln.startswith("  network ")]
    assert nets == sorted(nets)
