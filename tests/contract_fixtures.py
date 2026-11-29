"""Paths to captured real outputs (see tests/fixtures/contract/*/README.md)."""

from __future__ import annotations

from pathlib import Path

SONIC_VS_202511 = Path(__file__).parent / "fixtures" / "contract" / "sonic-vs-202511-1290417"
REPO_ROOT = Path(__file__).resolve().parent.parent
GENERATED_MINIMAL = REPO_ROOT / "artifacts" / "generated" / "minimal"


def fixture_text(name: str) -> str:
    return (SONIC_VS_202511 / name).read_text()


# The FRR running-config captures were taken before ADR-0015 added fabric BGP
# timers to intent. To compare a capture with today's candidate, drop the one
# line that intent change introduced; the timers delta itself is covered in
# tests/unit/test_bgp_timers.py.
ADR0015_TIMERS_LINE = " timers bgp 3 9\n"


def candidate_frr_as_of_capture(dev: str) -> str:
    text = (GENERATED_MINIMAL / "sonic" / dev / "frr.conf").read_text()
    assert ADR0015_TIMERS_LINE in text, "intent timers changed; update the capture-era shim"
    return text.replace(ADR0015_TIMERS_LINE, "")
