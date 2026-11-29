"""Live Slice B gate checks against the running lab.

Skipped explicitly (never mocked) when the lab is not running or Docker is not
reachable. Run with ``make validate`` (or ``uv run pytest -m requires_lab``)
from a shell whose user is in the docker and clab_admins groups.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from netops360.errors import NetOps360Error
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.lifecycle import Lab, clab_runner
from netops360.lab.session import make_clients
from netops360.validation.live import (
    LiveContext,
    bgp_established,
    bypass_negative_test,
    check_host_config,
    check_identity,
    check_interface_mapping,
    check_interfaces,
    check_routes,
    check_running_vs_intended,
    check_saved_vs_running,
    check_services,
    ping_pair,
)
from netops360.validation.suite import bypass_target

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.integration, pytest.mark.requires_lab, pytest.mark.e2e]

ENV = os.environ.get("NETOPS360_LAB_ENV", "minimal")


@pytest.fixture(scope="module")
def ctx() -> Iterator[LiveContext]:
    try:
        gen: GeneratedEnv = load_generated(
            REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", ENV
        )
        _, missing = Lab(Path(REPO_ROOT), ENV, clab_runner).running_devices(sorted(gen.devices))
    except NetOps360Error as exc:
        pytest.skip(f"lab {ENV} unavailable: {exc}")
    if missing:
        pytest.skip(f"lab netops360-{ENV} not running (missing: {', '.join(missing)})")
    switches, hosts = make_clients(gen, None)
    yield LiveContext(gen, switches, hosts)


def test_real_community_sonic_on_every_switch(ctx: LiveContext) -> None:
    for c in ctx.switches.values():
        r = check_identity(c)
        assert r.passed, r.detail


def test_interface_mapping_observed(ctx: LiveContext) -> None:
    for name, c in ctx.switches.items():
        r = check_interface_mapping(c, ctx.gen.devices[name])
        assert r.passed, r.detail


def test_services_and_interfaces(ctx: LiveContext) -> None:
    for name, c in ctx.switches.items():
        for r in (check_services(c), check_interfaces(c, ctx.gen.devices[name])):
            assert r.passed, (name, r.detail)


def test_bgp_sessions_established(ctx: LiveContext) -> None:
    views = 0
    for name, c in ctx.switches.items():
        r = bgp_established(c, ctx.gen.expectations["bgp"]["devices"][name])
        assert r.passed, (name, r.detail)
        views += len(r.detail["peers"])
    assert views == ctx.gen.expectations["bgp"]["total_device_side_sessions"]


def test_routes_in_frr_kernel_appl_asic(ctx: LiveContext) -> None:
    for leaf, routes in ctx.gen.expectations["routes"].items():
        r = check_routes(ctx.switches[leaf], routes)
        assert r.passed, (leaf, r.detail)


def test_hosts_use_fabric_not_mgmt(ctx: LiveContext) -> None:
    for name, h in ctx.hosts.items():
        r = check_host_config(h, ctx.gen.devices[name], ctx.gen.mgmt_subnet)
        assert r.passed, (name, r.detail)


def test_host_to_host_ping(ctx: LiveContext) -> None:
    for pair in ctx.gen.expectations["host_reachability"]:
        r = ping_pair(ctx, pair["src"], pair["dst"], attempts=3)
        assert r.passed, r.detail


def test_running_equals_intended_and_saved(ctx: LiveContext) -> None:
    for name, c in ctx.switches.items():
        for r in (check_running_vs_intended(c, ctx.gen), check_saved_vs_running(c)):
            assert r.passed, (name, r.detail)


@pytest.mark.failure
@pytest.mark.slow
def test_management_bypass_negative(ctx: LiveContext) -> None:
    target = bypass_target(ctx)
    if target is None:
        pytest.skip("no single-uplink leaf in this environment")
    neg, pos = bypass_negative_test(ctx, *target)
    assert neg.passed, neg.detail
    assert pos.passed, pos.detail
    leaf = ctx.switches[target[0]]
    assert check_running_vs_intended(leaf, ctx.gen).passed
