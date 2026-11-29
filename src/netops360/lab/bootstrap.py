"""Bootstrap a freshly deployed environment to intent.

Per switch: readiness gate -> identity -> (sonic-vm: single BGP writer) ->
capabilities (fail closed) -> start bgpd -> GCU normalization (only if the image
needs it: detected, not assumed) -> CONFIG_DB patch (GCU) -> FRR apply (vtysh),
then persist on every switch, then verify (second diff empty, BGP Established,
hosts configured).
"""

from __future__ import annotations

import time
from collections.abc import Callable

from netops360.errors import CapabilityError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.generated import GeneratedEnv
from netops360.lab.host_client import HostClient
from netops360.sonic.apply import (
    apply_config_db,
    apply_frr,
    ensure_single_bgp_writer,
    normalize_switch_type,
    persist,
    start_bgpd,
)
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import managed_view, used_ports
from netops360.validation.live import (
    LiveContext,
    bgp_established,
    check_host_config,
    check_running_vs_intended,
    wait_for,
)

Echo = Callable[[str], None]


def _snapshot(rec: EvidenceRecorder, phase: str, gen: GeneratedEnv, c: SonicClient) -> None:
    cand = gen.candidate_config_db(c.device)
    rec.snapshot(
        phase, c.device, "config_db.managed.json", managed_view(c.config_db(), used_ports(cand))
    )
    rec.snapshot(phase, c.device, "frr.running.conf", c.frr_running_config())
    rec.snapshot(phase, c.device, "services.json", c.services())


def run_bootstrap(
    gen: GeneratedEnv,
    switches: dict[str, SonicClient],
    hosts: dict[str, HostClient],
    rec: EvidenceRecorder,
    *,
    echo: Echo = print,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    # Readiness gate first (safe reads, polled): a freshly deployed node has no
    # redis/CONFIG_DB for its first ~30 s, so nothing else can be read before it.
    for name, c in sorted(switches.items()):
        ready = c.wait_ready(used_ports(gen.candidate_config_db(name)))
        rec.result("readiness-gate", True, name, **ready)
        echo(f"{name}: ready {ready}")

    caps_all = {}
    pre_done: set[str] = set()
    for name, c in sorted(switches.items()):
        v = c.verify_identity()
        rec.meta["sonic_build"][name] = v.as_dict()
        if c.is_vm:
            # The full image ships bgpcfgd: hand BGP to netops360 before the owner check.
            _snapshot(rec, "pre", gen, c)
            pre_done.add(name)
            outcome = ensure_single_bgp_writer(
                c, gen.candidate_config_db(name), rec.run_id, sleep=sleep
            )
            rec.step(outcome.as_dict())
            warn = f" WARN {outcome.warnings}" if outcome.warnings else ""
            echo(f"{name}: {outcome.step}: {outcome.status}{warn} {outcome.detail.get('patch')}")
        caps = c.discover()
        caps_all[name] = caps.as_dict()
        if caps.bgp_config_daemons:
            raise CapabilityError(f"{name}: {caps.bgp_config_daemons} present; BGP owner conflict")
        if not caps.gcu_available:
            raise CapabilityError(f"{name}: Generic Config Updater not available")
        echo(
            f"{name}: SONiC {v.branch} build {v.build_number} ({v.commit_id}) asic={v.asic_type} "
            f"platform={caps.platform} routing_mode={caps.routing_config_mode}; "
            f"bgp owner={caps.bgp_owner}; gcu={caps.gcu_available}; gnmi={caps.gnmi_present}"
        )
    rec.set("capabilities", caps_all)

    for name, c in sorted(switches.items()):
        cand = gen.candidate_config_db(name)
        if name not in pre_done:
            _snapshot(rec, "pre", gen, c)
        for outcome in (
            start_bgpd(c, sleep=sleep),
            normalize_switch_type(c, rec.run_id),
            apply_config_db(c, cand, rec.run_id),
            apply_frr(c, gen.candidate_frr(name), rec.run_id),
        ):
            rec.step(outcome.as_dict())
            warn = f" WARN {outcome.warnings}" if outcome.warnings else ""
            echo(f"{name}: {outcome.step}: {outcome.status}{warn}")

    for name, c in sorted(switches.items()):
        outcome = persist(c)
        rec.step(outcome.as_dict())
        echo(f"{name}: persist: {outcome.status} digests={outcome.detail['saved_digests']}")

    ctx = LiveContext(gen, switches, hosts, rec, sleep=sleep)
    ok = True
    for name, c in sorted(switches.items()):
        r = ctx.record(check_running_vs_intended(c, gen))
        echo(f"{name}: second-run diff empty (idempotent): {r.passed}")
        ok &= r.passed
    for name, c in sorted(switches.items()):
        exp = gen.expectations["bgp"]["devices"][name]
        r = ctx.record(wait_for(ctx, lambda c=c, exp=exp: bgp_established(c, exp), 180))  # type: ignore[misc]
        echo(f"{name}: BGP established: {r.passed} {r.detail.get('peers', r.detail)}")
        ok &= r.passed
    for name, h in sorted(hosts.items()):
        r = ctx.record(check_host_config(h, gen.devices[name], gen.mgmt_subnet))
        echo(f"{name}: host data interface ok: {r.passed}")
        ok &= r.passed
    for _, c in sorted(switches.items()):
        _snapshot(rec, "post", gen, c)
    return ok
