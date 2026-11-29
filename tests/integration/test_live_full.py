"""Live Slice C gate checks against the running FULL lab (netops360-full, or the
full-topology variant named by NETOPS360_LAB_ENV, e.g. full-gnmi).

Skipped explicitly (never mocked) when that lab is not running. The two fault
scenarios are additionally DISRUPTIVE: they only run when faults are
authorized with ``NETOPS360_ALLOW_FAULTS=1`` and are never run in CI.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from lab_env import full_topology_env
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder, verify_bundle
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.lifecycle import Lab, clab_runner
from netops360.lab.session import make_clients, new_recorder
from netops360.scenarios.framework import ALLOW_ENV
from netops360.scenarios.runner import run_scenario
from netops360.scenarios.spec import load_spec
from netops360.scenarios.topology import all_host_pairs
from netops360.validation.live import (
    LiveContext,
    bgp_established,
    check_ecmp_asic,
    check_routes,
    ping_pair,
)

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.integration, pytest.mark.requires_lab, pytest.mark.e2e]

ENV = full_topology_env()  # full or a full-topology variant (e.g. full-gnmi)
faults = pytest.mark.skipif(
    os.environ.get(ALLOW_ENV) != "1",
    reason=f"disruptive fault scenario: set {ALLOW_ENV}=1 to authorize (never in CI)",
)


@pytest.fixture(scope="module")
def gen() -> GeneratedEnv:
    try:
        g = load_generated(REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", ENV)
        _, missing = Lab(Path(REPO_ROOT), ENV, clab_runner).running_devices(sorted(g.devices))
    except NetOps360Error as exc:
        pytest.skip(f"lab {ENV} unavailable: {exc}")
    if missing:
        pytest.skip(f"lab netops360-{ENV} not running (missing: {', '.join(missing)})")
    return g


@pytest.fixture(scope="module")
def ctx(gen: GeneratedEnv) -> Iterator[LiveContext]:
    switches, hosts = make_clients(gen, None)
    yield LiveContext(gen, switches, hosts)


def test_topology_is_two_spines_three_leaves_three_hosts(gen: GeneratedEnv) -> None:
    roles = sorted(d.role.value for d in gen.devices.values())
    assert roles == ["host"] * 3 + ["leaf"] * 3 + ["spine"] * 2


def test_twelve_device_side_bgp_views_established(ctx: LiveContext) -> None:
    views = 0
    for name, c in ctx.switches.items():
        r = bgp_established(c, ctx.gen.expectations["bgp"]["devices"][name])
        assert r.passed, (name, r.detail)
        views += len(r.detail["peers"])
    assert views == 12 == ctx.gen.expectations["bgp"]["total_device_side_sessions"]


def test_all_ordered_host_pairs_reachable(ctx: LiveContext) -> None:
    pairs = all_host_pairs(ctx.gen)
    assert len(pairs) == 6
    for src, dst in pairs:
        r = ping_pair(ctx, src, dst, attempts=3)
        assert r.passed, r.detail


def test_ecmp_in_frr_kernel_appl_db(ctx: LiveContext) -> None:
    ecmp = 0
    for leaf, routes in ctx.gen.expectations["routes"].items():
        r = check_routes(ctx.switches[leaf], routes)
        assert r.passed, (leaf, r.detail)
        ecmp += sum(1 for row in r.detail["routes"] if len(row["expected_next_hops"]) == 2)
    assert ecmp == 12  # 4 remote-leaf prefixes x 3 leaves


def test_ecmp_in_asic_db(ctx: LiveContext) -> None:
    for leaf, routes in ctx.gen.expectations["routes"].items():
        r = check_ecmp_asic(ctx.switches[leaf], routes)
        assert r.passed, (leaf, r.detail)
        groups = [row for row in r.detail["routes"] if row["kind"] == "next_hop_group"]
        assert len(groups) == 4 and {g["member_count"] for g in groups} == {2}


def _scenario(gen: GeneratedEnv, name: str, params: dict[str, str]) -> None:
    """Live runs always leave an evidence bundle (artifacts/evidence/, like the CLI)."""
    spec = load_spec(REPO_ROOT / "scenarios" / f"{name}.yml")
    rec: EvidenceRecorder = new_recorder(
        gen, REPO_ROOT / "artifacts" / "evidence", f"pytest-scenario-{name}"
    )
    outcome = run_scenario(spec, params, gen, rec, f"env {ALLOW_ENV}=1 (pytest)")
    bundle = rec.finalize(outcome.status)
    assert verify_bundle(bundle) == []
    failed = [(r.name, r.device, r.detail) for r in outcome.results if not r.passed]
    assert outcome.passed, failed


@faults
@pytest.mark.change
@pytest.mark.failure
@pytest.mark.slow
def test_uplink_failure_preserves_connectivity(gen: GeneratedEnv) -> None:
    _scenario(gen, "uplink-failure", {"leaf": "leaf2", "spine": "spine1"})


@faults
@pytest.mark.change
@pytest.mark.failure
@pytest.mark.slow
def test_fabric_isolation_bypass_negative(gen: GeneratedEnv) -> None:
    _scenario(gen, "fabric-isolation", {"leaf": "leaf2"})
