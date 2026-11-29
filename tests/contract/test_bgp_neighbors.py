"""Contract: ``show bgp neighbors json`` (FRR 10.4.1 on sonic-vs 202511 build 1290417)."""

from __future__ import annotations

import pytest

from netops360.sonic.parsers import parse_bgp_neighbors

from contract_fixtures import fixture_text

pytestmark = [pytest.mark.contract, pytest.mark.offline]


def test_parse_real_neighbors_output() -> None:
    n = parse_bgp_neighbors(fixture_text("bgp_neighbors.full.leaf1.json"))
    assert sorted(n) == ["10.0.0.0", "10.0.0.6"]
    a = n["10.0.0.0"]
    assert a.state == "Established" and a.remote_as == 65000
    # captured before ADR-0015 was deployed: FRR "traditional" defaults
    assert a.hold_ms == 180000 and a.configured_hold_ms == 180000
    assert a.keepalive_ms == 60000 and a.connections_established >= 1
    assert a.established_epoch > 0


def test_no_instance_and_garbage() -> None:
    assert parse_bgp_neighbors("% BGP instance not found\n") == {}
    assert parse_bgp_neighbors("{}") == {}
