"""The live validation suite (``netops lab validate`` / ``make validate``)."""

from __future__ import annotations

from collections.abc import Callable

from netops360.domain.models import Role
from netops360.sonic.configdb import managed_view, used_ports
from netops360.validation.live import (
    CheckResult,
    LiveContext,
    bgp_established,
    bypass_negative_test,
    check_ecmp_asic,
    check_host_config,
    check_identity,
    check_interface_mapping,
    check_interfaces,
    check_routes,
    check_running_vs_intended,
    check_saved_vs_running,
    check_services,
    ping_pair,
    wait_for,
)

Echo = Callable[[str], None]


def _show(echo: Echo, r: CheckResult) -> None:
    echo(f"[{'PASS' if r.passed else 'FAIL'}] {r.name:<32} {r.device}")


def bypass_target(ctx: LiveContext) -> tuple[str, str, str] | None:
    """(leaf, src_host, dst_host) for the first reachability pair whose source leaf
    has exactly one uplink; None if no such pair exists (e.g. full env)."""
    for pair in ctx.gen.expectations["host_reachability"]:
        src = ctx.gen.devices[pair["src"]]
        leaf = next(i.peer_device for i in src.interfaces if i.link_kind == "host")
        uplinks = [i for i in ctx.gen.devices[leaf].interfaces if i.link_kind == "fabric"]
        if len(uplinks) == 1:
            return leaf, pair["src"], pair["dst"]
    return None


def isolation_target(ctx: LiveContext) -> str:
    """Leaf behind the source host of the first reachability pair (full env bypass test)."""
    src = ctx.gen.devices[ctx.gen.expectations["host_reachability"][0]["src"]]
    return next(i.peer_device for i in src.interfaces if i.link_kind == "host")


def run_validation(
    ctx: LiveContext,
    *,
    echo: Echo = print,
    bypass: bool = True,
    isolation: Callable[[str], bool] | None = None,
    intended_scope: set[str] | None = None,
    extra: Callable[[str], list[CheckResult]] | None = None,
    snapshot_phases: tuple[str, str] = ("pre", "post"),
) -> bool:
    """Run every live check. ``bypass`` runs the management-bypass negative test: the
    single-uplink shut (minimal env) or, where every leaf is dual-homed (full env), the
    ``fabric-isolation`` scenario via ``isolation(leaf)`` -- only when the caller was
    authorized for faults (``--with-faults``); otherwise it is reported as NOT RUN.

    ``intended_scope``: switches whose running state must equal intent (default: all).
    Change jobs pass their targets (or none after a rollback); ``extra(device)`` adds
    per-switch checks (e.g. running-vs-backup, negotiated BGP hold time)."""
    gen = ctx.gen
    results: list[CheckResult] = []

    def rec(r: CheckResult) -> None:
        ctx.record(r)
        _show(echo, r)
        results.append(r)

    rec_ = ctx.recorder
    for name, c in sorted(ctx.switches.items()):
        dev = gen.devices[name]
        ident = check_identity(c)
        if rec_ is not None:
            rec_.meta["sonic_build"][name] = ident.detail
            rec_.snapshot(
                snapshot_phases[0],
                name,
                "config_db.managed.json",
                managed_view(c.config_db(), used_ports(gen.candidate_config_db(name))),
            )
            rec_.snapshot(snapshot_phases[0], name, "frr.running.conf", c.frr_running_config())
        rec(ident)
        rec(check_interface_mapping(c, dev))
        rec(check_services(c))
        rec(wait_for(ctx, lambda c=c, dev=dev: check_interfaces(c, dev), 60))  # type: ignore[misc]
        exp = gen.expectations["bgp"]["devices"][name]
        rec(wait_for(ctx, lambda c=c, exp=exp: bgp_established(c, exp), 120))  # type: ignore[misc]
        if dev.role is Role.LEAF:
            routes = gen.expectations["routes"].get(name, [])
            rec(wait_for(ctx, lambda c=c, routes=routes: check_routes(c, routes), 60))  # type: ignore[misc]
            rec(wait_for(ctx, lambda c=c, routes=routes: check_ecmp_asic(c, routes), 30))  # type: ignore[misc]
        if intended_scope is None or name in intended_scope:
            rec(check_running_vs_intended(c, gen))
        rec(check_saved_vs_running(c))
        for r in extra(name) if extra is not None else []:
            rec(r)
    for name, h in sorted(ctx.hosts.items()):
        rec(check_host_config(h, gen.devices[name], gen.mgmt_subnet))
    for pair in gen.expectations["host_reachability"]:  # every ordered pair (both directions)
        rec(ping_pair(ctx, pair["src"], pair["dst"], attempts=5))
        rec(ping_pair(ctx, pair["dst"], pair["src"], attempts=5))

    if bypass:
        target = bypass_target(ctx)
        if target is None and isolation is not None:
            iso_leaf = isolation_target(ctx)
            echo(f"bypass test: fabric-isolation scenario on {iso_leaf} (disruptive, restoring)")
            ok = isolation(iso_leaf)
            rec(
                CheckResult(
                    "bypass-fabric-isolation", iso_leaf, ok, {"scenario": "fabric-isolation"}
                )
            )
        elif target is None:
            msg = (
                "bypass test NOT RUN: every leaf is dual-homed, so it needs the disruptive "
                "fabric-isolation scenario; re-run with --with-faults"
            )
            echo(msg)
            if rec_ is not None:
                rec_.limitation(msg)
        else:
            for r in bypass_negative_test(ctx, *target):
                rec(r)
            # the test touched CONFIG_DB; prove it is back to intent and saved state
            leaf = ctx.switches[target[0]]
            rec(check_running_vs_intended(leaf, gen))
            rec(check_saved_vs_running(leaf))

    if rec_ is not None:
        for name, c in sorted(ctx.switches.items()):
            rec_.snapshot(
                snapshot_phases[1],
                name,
                "bgp_summary.json",
                {ip: vars(p) for ip, p in c.bgp_summary().items()},
            )
            rec_.snapshot(snapshot_phases[1], name, "frr.running.conf", c.frr_running_config())
    passed = all(r.passed for r in results)
    echo(f"{sum(r.passed for r in results)}/{len(results)} checks passed")
    return passed
