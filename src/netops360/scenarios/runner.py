"""Run one scenario into an evidence recorder (used by ``scenario run`` and ``lab validate``)."""

from __future__ import annotations

from typing import Any

from netops360.errors import NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.generated import GeneratedEnv
from netops360.lab.session import make_clients
from netops360.scenarios.fabric import SCENARIO_LIMITATIONS, implementation
from netops360.scenarios.framework import Echo, ScenarioOutcome, ScenarioRun, execute
from netops360.scenarios.spec import ScenarioSpec
from netops360.sonic.client import SonicClient
from netops360.validation.live import ROUTE_VIEWS, LiveContext, observe_view


def state_snapshot(switches: dict[str, SonicClient], gen: GeneratedEnv) -> dict[str, Any]:
    """Read-only: BGP peer states (all switches) + every expected route in all four views."""
    out: dict[str, Any] = {}
    for name, c in sorted(switches.items()):
        row: dict[str, Any] = {"bgp": {ip: p.state for ip, p in c.bgp_summary().items()}}
        prefixes = [r["prefix"] for r in gen.expectations["routes"].get(name, [])]
        if prefixes:
            row["routes"] = {v: observe_view(c, v, prefixes) for v in ROUTE_VIEWS}
        out[name] = row
    return out


def run_scenario(
    spec: ScenarioSpec,
    params: dict[str, str],
    gen: GeneratedEnv,
    rec: EvidenceRecorder,
    how: str,
    *,
    echo: Echo = print,
) -> ScenarioOutcome:
    """Execute ``spec`` with recorded clients (commands -> evidence) and unrecorded
    observer clients (high-rate pollers; their transitions are recorded instead)."""
    rec.set("authorization", how)
    for text in SCENARIO_LIMITATIONS:
        rec.limitation(text)
    switches, hosts = make_clients(gen, rec)
    obs_switches, obs_hosts = make_clients(gen, None)
    run = ScenarioRun(
        spec,
        params,
        LiveContext(gen, switches, hosts, rec),
        LiveContext(gen, obs_switches, obs_hosts),
        echo=echo,
    )
    rec.snapshot("pre", spec.name, "state.json", state_snapshot(obs_switches, gen))
    try:
        return execute(implementation(spec.implementation), run)
    finally:
        rec.snapshot("measurements", spec.name, "measurements.json", run.measurements)
        try:
            rec.snapshot("post", spec.name, "state.json", state_snapshot(obs_switches, gen))
        except NetOps360Error as exc:
            rec.limitation(f"post snapshot failed: {exc}")
