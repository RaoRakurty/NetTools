"""Device postchecks, stage gates and rollback checks used by change jobs (reads only)."""

from __future__ import annotations

from typing import Any

from netops360.domain.models import Role
from netops360.lab.generated import GeneratedEnv
from netops360.planning.builder import candidate_timers, expected_hold_ms
from netops360.scenarios.topology import all_host_pairs
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch, managed_view, used_ports
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.validation.live import (
    CheckResult,
    LiveContext,
    bgp_established,
    check_ecmp_asic,
    check_interfaces,
    check_routes,
    check_running_vs_intended,
    check_services,
    ping_pair,
    wait_for,
)


def check_bgp_hold(client: SonicClient, gen: GeneratedEnv) -> CheckResult:
    """Configured hold == intent; negotiated hold == min(both ends' intended hold)."""
    name = client.device
    neighbors = client.bgp_neighbors()
    local_hold = candidate_timers(gen.candidate_frr(name))[1] * 1000
    rows = []
    ok = True
    for p in gen.expectations["bgp"]["devices"][name]["peers"]:
        n = neighbors.get(p["peer_ip"])
        want = expected_hold_ms(gen, name, p["peer_device"])
        good = (
            n is not None
            and n.state == "Established"
            and n.configured_hold_ms == local_hold
            and n.hold_ms == want
        )
        ok &= good
        rows.append(
            {
                "peer_ip": p["peer_ip"],
                "peer_device": p["peer_device"],
                "bgpTimerConfiguredHoldTimeMsecs": n.configured_hold_ms if n else None,
                "bgpTimerHoldTimeMsecs": n.hold_ms if n else None,
                "bgpTimerKeepAliveIntervalMsecs": n.keepalive_ms if n else None,
                "expected_configured_ms": local_hold,
                "expected_negotiated_ms": want,
                "ok": good,
            }
        )
    return CheckResult("bgp-hold-time", name, ok, {"neighbors": rows})


def check_running_vs_backup(
    client: SonicClient, gen: GeneratedEnv, config_db: dict[str, Any], frr_text: str
) -> CheckResult:
    ports = used_ports(gen.candidate_config_db(client.device))
    cfg_ok = managed_view(client.config_db(), ports) == managed_view(config_db, ports)
    delta = compute_delta(parse_frr_config(client.frr_running_config()), parse_frr_config(frr_text))
    return CheckResult(
        "running-vs-backup",
        client.device,
        cfg_ok and not delta,
        {"config_db_managed_equal": cfg_ok, "frr_delta_to_backup": delta},
    )


def device_postcheck(ctx: LiveContext, device: str, *, intended: bool) -> list[CheckResult]:
    gen, c = ctx.gen, ctx.switches[device]
    dev = gen.devices[device]
    out = [
        check_services(c),
        wait_for(ctx, lambda: check_interfaces(c, dev), 60),
        wait_for(ctx, lambda: bgp_established(c, gen.expectations["bgp"]["devices"][device]), 120),
    ]
    if dev.role is Role.LEAF:
        routes = gen.expectations["routes"].get(device, [])
        out.append(wait_for(ctx, lambda: check_routes(c, routes), 60))
        out.append(wait_for(ctx, lambda: check_ecmp_asic(c, routes), 30))
    if intended:
        out.append(check_running_vs_intended(c, gen))
        out.append(wait_for(ctx, lambda: check_bgp_hold(c, gen), 30))
    return out


def stage_gate(ctx: LiveContext) -> list[CheckResult]:
    """Fabric-wide stop gate between stages: BGP everywhere, leaf routes/ECMP, host pings."""
    gen = ctx.gen
    out: list[CheckResult] = []
    for name, c in sorted(ctx.switches.items()):
        exp = gen.expectations["bgp"]["devices"][name]
        out.append(wait_for(ctx, lambda c=c, exp=exp: bgp_established(c, exp), 90))  # type: ignore[misc]
        if gen.devices[name].role is Role.LEAF:
            routes = gen.expectations["routes"].get(name, [])
            out.append(wait_for(ctx, lambda c=c, r=routes: check_routes(c, r), 60))  # type: ignore[misc]
            out.append(wait_for(ctx, lambda c=c, r=routes: check_ecmp_asic(c, r), 30))  # type: ignore[misc]
    for src, dst in all_host_pairs(gen):
        out.append(ping_pair(ctx, src, dst, attempts=3))
    return out


def leaf_redundancy_guard(
    ctx: LiveContext, device: str, peer_device: str
) -> tuple[bool, dict[str, Any]]:
    """Before resetting device<->peer: the leaf end must keep another Established,
    prefix-carrying uplink (never both uplinks of a leaf at once)."""
    gen = ctx.gen
    leaf = device if gen.devices[device].role is Role.LEAF else peer_device
    spine = peer_device if leaf == device else device
    peers = gen.expectations["bgp"]["devices"][leaf]["peers"]
    summary = ctx.switches[leaf].bgp_summary()
    others = []
    for p in peers:
        if p["peer_device"] == spine:
            continue
        s = summary.get(p["peer_ip"])
        others.append(
            {
                "peer_device": p["peer_device"],
                "state": s.state if s else "ABSENT",
                "pfx_rcd": s.pfx_rcd if s else 0,
            }
        )
    ok = any(o["state"] == "Established" and o["pfx_rcd"] > 0 for o in others)
    return ok, {"leaf": leaf, "resetting_uplink_to": spine, "other_uplinks": others}


def pending_drift(client: SonicClient, gen: GeneratedEnv) -> dict[str, Any]:
    """Remaining CONFIG_DB patch / FRR delta to intent (for evidence)."""
    return {
        "config_db_patch": compute_patch(
            client.config_db(), gen.candidate_config_db(client.device)
        ),
        "frr_delta": compute_delta(
            parse_frr_config(client.frr_running_config()),
            parse_frr_config(gen.candidate_frr(client.device)),
        ),
    }
