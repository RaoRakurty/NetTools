"""BGP timers: schema validation, derivation, FRR rendering, differ (ADR-0015)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from netops360.domain.models import BgpTimers
from netops360.sonic.frr_config import compute_delta, parse_frr_config

pytestmark = [pytest.mark.unit, pytest.mark.offline]


@pytest.mark.parametrize(
    ("keepalive", "hold"),
    [(3, 9), (1, 3), (60, 180), (10, 30)],
)
def test_valid_timers(keepalive: int, hold: int) -> None:
    t = BgpTimers(keepalive_seconds=keepalive, hold_seconds=hold)
    assert t.hold_seconds == hold


@pytest.mark.parametrize(
    ("keepalive", "hold", "why"),
    [
        (3, 0, "disables failure detection"),
        (1, 2, ">= 3"),
        (5, 9, "3 x keepalive"),
        (0, 9, "greater than or equal to 1"),
    ],
)
def test_invalid_timers_rejected(keepalive: int, hold: int, why: str) -> None:
    with pytest.raises(ValidationError, match=why):
        BgpTimers(keepalive_seconds=keepalive, hold_seconds=hold)


def test_repo_intent_renders_timers_for_every_switch() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for env in ("minimal", "full"):
        for conf in sorted((root / "artifacts/generated" / env / "sonic").glob("*/frr.conf")):
            text = conf.read_text()
            assert " timers bgp 3 9\n" in text, conf


# Running config as FRR 10.4.1 on the pinned image prints it (observed 2026-11-29:
# "router bgp 65001 / timers bgp 3 9 / neighbor ..."), minus/plus the timers line.
_RUNNING_NO_TIMERS = """router bgp 65001
 bgp router-id 10.255.0.11
 neighbor 10.0.0.0 remote-as 65000
 !
 address-family ipv4 unicast
  network 10.255.0.11/32
  maximum-paths 8
 exit-address-family
exit
"""
_RUNNING_WITH_TIMERS = _RUNNING_NO_TIMERS.replace(
    " bgp router-id 10.255.0.11\n", " bgp router-id 10.255.0.11\n timers bgp 3 9\n"
)


def test_differ_adds_timers_line_only() -> None:
    delta = compute_delta(
        parse_frr_config(_RUNNING_NO_TIMERS), parse_frr_config(_RUNNING_WITH_TIMERS)
    )
    assert delta == ["router bgp 65001", " timers bgp 3 9", "exit"]


def test_differ_noop_when_timers_present() -> None:
    cfg = parse_frr_config(_RUNNING_WITH_TIMERS)
    assert compute_delta(cfg, parse_frr_config(_RUNNING_WITH_TIMERS)) == []


def test_differ_removes_timers_when_intent_drops_them() -> None:
    delta = compute_delta(
        parse_frr_config(_RUNNING_WITH_TIMERS), parse_frr_config(_RUNNING_NO_TIMERS)
    )
    assert " no timers bgp 3 9" in delta
