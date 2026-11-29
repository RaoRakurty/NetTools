"""Build an immutable ChangePlan from intent (generated artifacts) and live state.

Reads only. The plan binds: git SHA/dirty, intent and manifest digests, the
target set, a current-state snapshot digest, the per-device diff (+digest),
precheck outcomes (+digest), a risk/blast-radius classification derived from
roles and redundancy, the recovery strategy and the ordered operations
(canary leaf first, then batches; spines one per batch; BGP session resets one
at a time, only where negotiated parameters differ from intent).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from netops360.clock import Clock, iso
from netops360.domain.models import Role
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import git_info
from netops360.lab.generated import GeneratedEnv
from netops360.planning.models import (
    ChangePlan,
    DeviceDiff,
    Operation,
    PrecheckResult,
    RiskLevel,
    Stage,
    diff_digest,
    precheck_digest,
)
from netops360.planning.prechecks import device_prechecks
from netops360.planning.snapshot import combined_digest, snapshot_digests
from netops360.sonic.apply import saved_matches_running
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch
from netops360.sonic.frr_config import compute_delta, parse_frr_config

# `frr defaults traditional` (observed: bgpTimerConfiguredHoldTimeMsecs 180000).
FRR_DEFAULT_TIMERS = (60, 180)
_TIMERS_RE = re.compile(r"^timers bgp (\d+) (\d+)$")


class PlanningError(NetOps360Error):
    """The plan cannot be built (bad targets, unparseable state, ordering violation)."""


def checkpoint_name(plan_id: str) -> str:
    return f"netops360-{plan_id[:12]}"


def candidate_timers(frr_text: str) -> tuple[int, int]:
    cfg = parse_frr_config(frr_text)
    if cfg.bgp is not None:
        for line in cfg.bgp.global_lines:
            if m := _TIMERS_RE.match(line):
                return int(m.group(1)), int(m.group(2))
    return FRR_DEFAULT_TIMERS


def expected_hold_ms(gen: GeneratedEnv, a: str, b: str) -> int:
    """Hold time negotiated in OPEN is the lower of both ends' configured values."""
    return 1000 * min(
        candidate_timers(gen.candidate_frr(a))[1], candidate_timers(gen.candidate_frr(b))[1]
    )


def resolve_targets(gen: GeneratedEnv, target: str | list[str]) -> list[str]:
    switches = [d.name for d in gen.switches()]
    names = (
        switches
        if target in ("all", ["all"])
        else (
            [t.strip() for t in target.split(",") if t.strip()]
            if isinstance(target, str)
            else target
        )
    )
    bad = sorted(set(names) - set(switches))
    if bad or not names:
        raise PlanningError(f"invalid targets {bad or names}; switches are {switches} or 'all'")
    return sorted(set(names))


def fabric_uplinks(gen: GeneratedEnv, device: str) -> list[str]:
    return [i.peer_device for i in gen.devices[device].interfaces if i.link_kind == "fabric"]


# --------------------------------------------------------------------------- ordering


def order_stages(
    gen: GeneratedEnv,
    devices: list[str],
    leaf_batch_size: int,
    exercising: set[str] | None = None,
) -> list[Stage]:
    """Canary (first leaf, else first spine), then leaf batches, then one spine per batch.

    ``exercising``: devices whose operations exercise the actual change (config writes
    or session resets); the canary is chosen among them first, so a persist-only
    device never stands in as the canary for a real change.
    """
    ex = exercising if exercising is not None else set(devices)

    def canary_first(names: list[str]) -> list[str]:
        return sorted(names, key=lambda d: (d not in ex, d))

    leaves = canary_first([d for d in devices if gen.devices[d].role is Role.LEAF])
    spines = canary_first([d for d in devices if gen.devices[d].role is Role.SPINE])
    if not leaves and not spines:
        return []
    stages: list[Stage] = []
    if leaves:
        stages.append(Stage(name="canary", devices=[leaves[0]]))
        rest = sorted(leaves[1:])
    else:
        stages.append(Stage(name="canary", devices=[spines[0]]))
        rest, spines = [], sorted(spines[1:])
    groups = [rest[i : i + leaf_batch_size] for i in range(0, len(rest), leaf_batch_size)]
    groups += [[s] for s in spines]
    stages += [Stage(name=f"batch-{n}", devices=g) for n, g in enumerate(groups, start=1)]
    check_stages(gen, stages)
    return stages


def check_stages(gen: GeneratedEnv, stages: list[Stage]) -> None:
    """Redundancy invariants: canary is one device; a stage never holds two spines, never
    mixes a leaf with a spine (the two ends of one uplink), and every device appears once."""
    seen: set[str] = set()
    if stages and len(stages[0].devices) != 1:
        raise PlanningError("canary stage must contain exactly one device")
    for st in stages:
        roles = [gen.devices[d].role for d in st.devices]
        if roles.count(Role.SPINE) > 1:
            raise PlanningError(f"{st.name}: more than one spine in a stage")
        if Role.SPINE in roles and Role.LEAF in roles:
            raise PlanningError(f"{st.name}: mixes leaves and spines")
        dup = seen & set(st.devices)
        if dup:
            raise PlanningError(f"{st.name}: devices {sorted(dup)} already scheduled")
        seen |= set(st.devices)


# --------------------------------------------------------------------------- session resets


@dataclass(frozen=True)
class SessionReset:
    device: str  # where the reset is issued
    peer_device: str
    peer_ip: str
    observed_hold_ms: int
    expected_hold_ms: int


def plan_session_resets(
    gen: GeneratedEnv, targets: list[str], switches: dict[str, SonicClient]
) -> list[SessionReset]:
    """Sessions whose negotiated hold time differs from what intent yields after the change.

    Each session is reset from exactly one end: the leaf when it is a target, else the
    targeted spine. Negotiated values are read from the issuing end (both ends report
    the same negotiated hold).
    """
    out: list[SessionReset] = []
    seen: set[frozenset[str]] = set()
    for name in sorted(targets):
        peers = gen.expectations["bgp"]["devices"][name]["peers"]
        neighbors = switches[name].bgp_neighbors()
        for p in peers:
            pair = frozenset((name, p["peer_device"]))
            if pair in seen:
                continue
            leaf_end = name if gen.devices[name].role is Role.LEAF else p["peer_device"]
            issuer = leaf_end if leaf_end in targets else name
            if issuer != name:
                continue
            seen.add(pair)
            n = neighbors.get(p["peer_ip"])
            want = expected_hold_ms(gen, name, p["peer_device"])
            have = n.hold_ms if n is not None else 0
            if have != want:
                out.append(SessionReset(name, p["peer_device"], p["peer_ip"], have, want))
    return out


# --------------------------------------------------------------------------- risk


def classify(
    gen: GeneratedEnv, devices: list[str], resets: list[SessionReset]
) -> tuple[RiskLevel, dict[str, Any]]:
    redundancy = {
        d: {"role": gen.devices[d].role.value, "fabric_uplinks": len(fabric_uplinks(gen, d))}
        for d in devices
    }
    single_homed = [
        r
        for r in resets
        if len(
            fabric_uplinks(
                gen, r.device if gen.devices[r.device].role is Role.LEAF else r.peer_device
            )
        )
        < 2
    ]
    blast: dict[str, Any] = {
        "devices": devices,
        "session_resets": [
            {"device": r.device, "peer_device": r.peer_device, "peer_ip": r.peer_ip} for r in resets
        ],
        "max_concurrent_session_resets": 1 if resets else 0,
        "redundancy": redundancy,
    }
    if not devices:
        blast["traffic"] = "none: no operations"
        return "none", blast
    if single_homed:
        blast["traffic"] = (
            "HOST OUTAGE: resetting the only uplink of a single-homed leaf drops its hosts "
            "until the session re-establishes"
        )
        return "high", blast
    spines = [d for d in devices if gen.devices[d].role is Role.SPINE]
    if resets or spines:
        blast["traffic"] = (
            "each session reset withdraws one of a dual-homed leaf's two paths; traffic "
            "shifts to the other spine (ECMP) and returns when the session re-establishes; "
            "no host loses all paths (one reset at a time, never both spines)"
        )
        return "medium", blast
    blast["traffic"] = "configuration only; no session resets"
    return "low", blast


# --------------------------------------------------------------------------- builder


def recovery_strategy(plan_id: str) -> dict[str, Any]:
    return {
        "backup": "backups/<plan_id>/<device>/ before the first write (CONFIG_DB, startup "
        "config, FRR running/saved config, version, BGP state, digests)",
        "config_db": f"GCU 'config rollback {checkpoint_name(plan_id)}' (checkpoint per plan)",
        "frr": "compensating vtysh delta from current owned constructs back to the backup",
        "sessions": "sessions reset during apply are reset again, one at a time",
        "validation": "rollback succeeds only after config, services, BGP, routes/ECMP and "
        "host reachability validate",
        "on_failure": "RECOVERY_REQUIRED: device locks held; no automatic retry; operator "
        "recovers (redeploy node + re-apply intent) and resolves",
        "never": "config reload is not a rollback; no Redis writes",
    }


def build_plan(
    gen: GeneratedEnv,
    switches: dict[str, SonicClient],
    targets: list[str],
    creator: str,
    *,
    clock: Clock,
    expiry_s: int,
    leaf_batch_size: int,
    recovery_holds: dict[str, str] | None = None,
    repo: Path | None = None,
    git: Callable[[Path], dict[str, Any]] = git_info,
    precheck_details: dict[str, Any] | None = None,
    prechecks_fn: Callable[..., tuple[list[PrecheckResult], dict[str, Any]]] = device_prechecks,
) -> ChangePlan:
    plan_id = uuid.uuid4().hex
    now = clock.now()
    holds = recovery_holds or {}
    digests, states = snapshot_digests(gen, switches, targets)
    diff: dict[str, DeviceDiff] = {}
    prechecks: list[PrecheckResult] = []
    for name in targets:
        dstate = states[name]
        try:
            patch = compute_patch(dstate.config_db, gen.candidate_config_db(name))
            delta = compute_delta(
                parse_frr_config(dstate.frr_text), parse_frr_config(gen.candidate_frr(name))
            )
        except ValueError as exc:
            raise PlanningError(f"{name}: cannot compute diff: {exc}") from None
        cfg_saved, frr_saved = saved_matches_running(switches[name])
        unsaved = [k for k, ok in (("config_db", cfg_saved), ("frr", frr_saved)) if not ok]
        diff[name] = DeviceDiff(config_db_patch=patch, frr_delta=delta, unsaved=unsaved)
        results, details = prechecks_fn(
            gen, switches[name], frr_text=dstate.frr_text, recovery_holds=holds
        )
        prechecks += results
        if precheck_details is not None:
            precheck_details[name] = details
    resets = plan_session_resets(gen, targets, switches)
    by_device: dict[str, list[SessionReset]] = {}
    for r in resets:
        by_device.setdefault(r.device, []).append(r)
    with_ops = sorted({d for d, df in diff.items() if not df.empty} | set(by_device))
    exercising = {d for d, df in diff.items() if df.writes_config} | set(by_device)
    stages = order_stages(gen, with_ops, leaf_batch_size, exercising)
    ops: list[Operation] = []
    cp = checkpoint_name(plan_id)

    def add(stage: str, device: str, kind: Any, disruptive: bool = False, **detail: Any) -> None:
        ops.append(
            Operation(
                seq=len(ops) + 1,
                stage=stage,
                device=device,
                kind=kind,
                disruptive=disruptive,
                detail=detail,
            )
        )

    for st in stages:
        for dev in st.devices:
            df = diff[dev]
            add(st.name, dev, "backup", path=f"backups/{plan_id}/{dev}")
            if df.writes_config or by_device.get(dev):
                add(st.name, dev, "checkpoint", name=cp)
            if df.config_db_patch:
                add(st.name, dev, "gcu-apply", ops=len(df.config_db_patch))
            if df.frr_delta:
                add(st.name, dev, "frr-apply", lines=len(df.frr_delta))
            for r in sorted(by_device.get(dev, []), key=lambda x: x.peer_device):
                add(
                    st.name,
                    dev,
                    "bgp-session-reset",
                    True,
                    peer_ip=r.peer_ip,
                    peer_device=r.peer_device,
                    command=["vtysh", "-c", f"clear bgp ipv4 unicast {r.peer_ip}"],
                    reason=f"negotiated hold {r.observed_hold_ms} ms != intended "
                    f"{r.expected_hold_ms} ms (hold time is negotiated in OPEN)",
                )
            add(st.name, dev, "postcheck")
            add(st.name, dev, "persist")
        add(st.name, "", "stage-gate", checks=["bgp-all", "routes-ecmp-leaves", "host-pings"])

    risk, blast = classify(gen, with_ops, resets)
    blast["unchanged_targets"] = sorted(set(targets) - set(with_ops))
    git_meta = git(repo or Path.cwd())
    plan = ChangePlan(
        plan_id=plan_id,
        created_at=iso(now),
        creator=creator,
        environment=gen.env,
        git_sha=str(git_meta.get("revision", "unknown")),
        git_dirty=git_meta.get("dirty"),
        intent_sha256=gen.intent_sha256,
        generated_manifest_sha256=gen.manifest_sha256,
        targets=sorted(targets),
        current_state_snapshot_digest=combined_digest(digests),
        device_snapshot_digests=digests,
        diff=diff,
        diff_digest=diff_digest(diff),
        prechecks=prechecks,
        precheck_result_digest=precheck_digest(prechecks),
        risk=risk,
        blast_radius=blast,
        approval_requirement="none" if not ops else "single-approver",
        expires_at=iso(now + timedelta(seconds=expiry_s)),
        recovery_strategy=recovery_strategy(plan_id),
        stages=stages,
        operations=ops,
    )
    return plan.sealed()
