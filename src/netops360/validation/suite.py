"""The Slice B live validation suite (``netops lab validate`` / ``make validate``)."""

from __future__ import annotations

from collections.abc import Callable

from netops360.domain.models import Role
from netops360.sonic.configdb import managed_view, used_ports
from netops360.validation.live import (
    CheckResult,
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


def run_validation(ctx: LiveContext, *, echo: Echo = print, bypass: bool = True) -> bool:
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
                "pre",
                name,
                "config_db.managed.json",
                managed_view(c.config_db(), used_ports(gen.candidate_config_db(name))),
            )
            rec_.snapshot("pre", name, "frr.running.conf", c.frr_running_config())
        rec(ident)
        rec(check_interface_mapping(c, dev))
        rec(check_services(c))
        rec(wait_for(ctx, lambda c=c, dev=dev: check_interfaces(c, dev), 60))  # type: ignore[misc]
        exp = gen.expectations["bgp"]["devices"][name]
        rec(wait_for(ctx, lambda c=c, exp=exp: bgp_established(c, exp), 120))  # type: ignore[misc]
        if dev.role is Role.LEAF:
            routes = gen.expectations["routes"].get(name, [])
            rec(wait_for(ctx, lambda c=c, routes=routes: check_routes(c, routes), 60))  # type: ignore[misc]
        rec(check_running_vs_intended(c, gen))
        rec(check_saved_vs_running(c))
    for name, h in sorted(ctx.hosts.items()):
        rec(check_host_config(h, gen.devices[name], gen.mgmt_subnet))
    for pair in gen.expectations["host_reachability"]:
        rec(ping_pair(ctx, pair["src"], pair["dst"], attempts=5))
        rec(ping_pair(ctx, pair["dst"], pair["src"], attempts=5))

    if bypass:
        target = bypass_target(ctx)
        if target is None:
            echo("bypass test: no single-uplink leaf in this environment (skipped)")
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
                "post", name, "bgp_summary.json", {ip: vars(p) for ip, p in c.bgp_summary().items()}
            )
            rec_.snapshot("post", name, "frr.running.conf", c.frr_running_config())
    passed = all(r.passed for r in results)
    echo(f"{sum(r.passed for r in results)}/{len(results)} checks passed")
    return passed
