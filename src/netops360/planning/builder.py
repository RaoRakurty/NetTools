"""Build an immutable ChangePlan from intent (generated artifacts) and live state.

Reads only. The plan binds: git SHA/dirty, intent and manifest digests, the
target set, a current-state snapshot digest, the per-device diff (+digest),
precheck outcomes (+digest), a risk/blast-radius classification derived from
roles and redundancy, the recovery strategy and the ordered operations
(canary leaf first, then batches; spines one per batch; BGP session resets one
at a time, placed in the stage where the negotiated hold actually changes).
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
from netops360.deployment.sessions import clear_argv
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
from netops360.sonic.parsers import BgpNeighbor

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
    """Negotiated hold once BOTH ends run intent: the lower of their intended values.

    Not the expectation mid-rollout or for a partial rollout: there the peer may still
    run another value (see ``place_session_resets`` and ``checks.check_bgp_hold``)."""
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
#
# Hold time is negotiated in OPEN as min(local configured, peer configured) and only
# changes when the session re-establishes (ADR-0015 + addendum). The planner therefore
# simulates, per session, the configured holds of both ends across the stage order
# (initial = live configured values read at plan time; after an end's stage = its
# intended value) and places a reset in exactly the stages where the negotiated value
# would change, issued from the end changed in that stage. After every stage the
# invariant "negotiated == min(both ends' current configured hold)" then holds, which
# is what the postcheck verifies against the peer's live configured value.
#
# Timer decrease (both ends): the first end changed lowers the min -> reset in that
# (leaf) stage. Timer increase: the min only rises once the later end is changed ->
# reset in that (spine) stage, issued from the spine toward the leaf.


def intended_hold_ms(gen: GeneratedEnv, device: str) -> int:
    return 1000 * candidate_timers(gen.candidate_frr(device))[1]


def address_seen_from(gen: GeneratedEnv, device: str, peer_device: str) -> str:
    """``device``'s BGP address as ``peer_device`` sees it (its neighbor key there)."""
    for p in gen.expectations["bgp"]["devices"][peer_device]["peers"]:
        if p["peer_device"] == device:
            return str(p["peer_ip"])
    raise PlanningError(f"{peer_device} has no BGP peer entry for {device}")


@dataclass(frozen=True)
class SessionView:
    """Live view of one BGP session (both ends), read at plan time."""

    a: str
    b: str
    ip_on_a: str  # b's address as a sees it (a's neighbor key)
    ip_on_b: str  # a's address as b sees it
    configured_a_ms: int
    configured_b_ms: int
    negotiated_ms: int | None  # None: not Established on either end (unknown)

    def other(self, end: str) -> str:
        return self.b if end == self.a else self.a

    def ip_from(self, end: str) -> str:
        return self.ip_on_a if end == self.a else self.ip_on_b


@dataclass(frozen=True)
class SessionReset:
    device: str  # where the reset is issued (the end changed in this stage)
    peer_device: str
    peer_ip: str  # peer's address as seen from `device`
    observed_hold_ms: int  # negotiated before this reset (0: unknown / not Established)
    expected_hold_ms: int  # negotiated after this reset
    stage: str = ""
    local_configured_ms: int = 0
    peer_configured_ms: int = 0


def session_views(
    gen: GeneratedEnv, targets: list[str], switches: dict[str, SonicClient]
) -> list[SessionView]:
    """Every session with at least one targeted end, read live from BOTH ends.

    Fails closed (PlanningError) when an end cannot be read: the reset schedule and the
    postcheck expectation depend on the peer's live configured hold.
    """
    cache: dict[str, dict[str, BgpNeighbor]] = {}

    def neighbors(dev: str) -> dict[str, BgpNeighbor]:
        if dev not in cache:
            try:
                cache[dev] = switches[dev].bgp_neighbors()
            except (KeyError, NetOps360Error) as exc:
                raise PlanningError(
                    f"cannot read BGP neighbors of {dev} (needed for the hold-time "
                    f"schedule of its sessions): {exc}"
                ) from None
        return cache[dev]

    running_hold: dict[str, int] = {}

    def configured(dev: str, peer_ip: str) -> int:
        n = neighbors(dev).get(peer_ip)
        if n is not None and n.configured_hold_ms > 0:
            return n.configured_hold_ms
        if dev not in running_hold:  # session absent: fall back to the running config
            try:
                running_hold[dev] = 1000 * candidate_timers(switches[dev].frr_running_config())[1]
            except (NetOps360Error, ValueError) as exc:
                raise PlanningError(f"cannot read FRR running config of {dev}: {exc}") from None
        return running_hold[dev]

    out: list[SessionView] = []
    seen: set[frozenset[str]] = set()
    for name in sorted(targets):
        for p in gen.expectations["bgp"]["devices"][name]["peers"]:
            peer = str(p["peer_device"])
            pair = frozenset((name, peer))
            if pair in seen:
                continue
            seen.add(pair)
            a, b = sorted((name, peer))
            ip_on_a = address_seen_from(gen, b, a)
            ip_on_b = address_seen_from(gen, a, b)
            na, nb = neighbors(a).get(ip_on_a), neighbors(b).get(ip_on_b)
            negotiated = next(
                (n.hold_ms for n in (na, nb) if n is not None and n.state == "Established"),
                None,
            )
            out.append(
                SessionView(
                    a=a,
                    b=b,
                    ip_on_a=ip_on_a,
                    ip_on_b=ip_on_b,
                    configured_a_ms=configured(a, ip_on_a),
                    configured_b_ms=configured(b, ip_on_b),
                    negotiated_ms=negotiated,
                )
            )
    return out


def stale_reset_issuers(
    gen: GeneratedEnv, targets: list[str], views: list[SessionView], changed: set[str]
) -> set[str]:
    """Targets that need a reset-only stage: a session whose negotiated hold already
    differs from min(both configured) while neither end changes configuration. Issued
    from the leaf end when it is a target, else from the targeted end."""
    out: set[str] = set()
    for v in views:
        if v.a in changed or v.b in changed:
            continue  # the timeline places the reset in that end's stage
        if v.negotiated_ms == min(v.configured_a_ms, v.configured_b_ms):
            continue
        ends = [e for e in (v.a, v.b) if e in targets]
        leaves = [e for e in ends if gen.devices[e].role is Role.LEAF]
        out.add((leaves or ends)[0])
    return out


def place_session_resets(
    gen: GeneratedEnv, targets: list[str], views: list[SessionView], stages: list[Stage]
) -> list[SessionReset]:
    """Timeline per session across ``stages``: reset where the negotiated value changes."""
    stage_of = {d: (i, st.name) for i, st in enumerate(stages) for d in st.devices}
    out: list[SessionReset] = []
    for v in views:
        cfg = {v.a: v.configured_a_ms, v.b: v.configured_b_ms}
        negotiated = v.negotiated_ms
        ends = sorted((e for e in (v.a, v.b) if e in stage_of), key=lambda e: stage_of[e][0])
        if len(ends) == 2 and stage_of[ends[0]][0] == stage_of[ends[1]][0]:
            raise PlanningError(f"both ends of session {v.a}<->{v.b} in one stage")
        for end in ends:
            if end in targets:
                cfg[end] = intended_hold_ms(gen, end)
            new = min(cfg.values())
            if new == negotiated:
                continue
            peer = v.other(end)
            out.append(
                SessionReset(
                    device=end,
                    peer_device=peer,
                    peer_ip=v.ip_from(end),
                    observed_hold_ms=negotiated or 0,
                    expected_hold_ms=new,
                    stage=stage_of[end][1],
                    local_configured_ms=cfg[end],
                    peer_configured_ms=cfg[peer],
                )
            )
            negotiated = new
    return sorted(out, key=lambda r: (stage_of[r.device][0], r.device, r.peer_device))


def plan_session_resets(
    gen: GeneratedEnv,
    targets: list[str],
    switches: dict[str, SonicClient],
    stages: list[Stage],
) -> list[SessionReset]:
    """Resets for a given stage order (reads both ends of every targeted session)."""
    return place_session_resets(gen, targets, session_views(gen, targets, switches), stages)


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
        "sessions": "sessions reset during apply are reset again, one at a time, from the "
        "end that reset them; each must then negotiate min(both ends' configured hold)",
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
    views = session_views(gen, targets, switches)
    changed = {d for d, df in diff.items() if not df.empty}
    reset_only = stale_reset_issuers(gen, targets, views, changed)
    with_ops = sorted(changed | reset_only)
    exercising = {d for d, df in diff.items() if df.writes_config} | reset_only
    stages = order_stages(gen, with_ops, leaf_batch_size, exercising)
    resets = place_session_resets(gen, targets, views, stages)
    if {r.device for r in resets} - exercising:
        # A device that only resets sessions also exercises the change: let the canary
        # choice see it, then re-place the resets on the final stage order.
        exercising |= {r.device for r in resets}
        stages = order_stages(gen, with_ops, leaf_batch_size, exercising)
        resets = place_session_resets(gen, targets, views, stages)
    by_device: dict[str, list[SessionReset]] = {}
    for r in resets:
        by_device.setdefault(r.device, []).append(r)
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
                    command=clear_argv(r.peer_ip),
                    negotiated_hold_before_ms=r.observed_hold_ms,
                    negotiated_hold_after_ms=r.expected_hold_ms,
                    reason=f"negotiated hold {r.observed_hold_ms} ms -> {r.expected_hold_ms} ms: "
                    f"once {dev} is configured, min({dev} {r.local_configured_ms} ms, "
                    f"{r.peer_device} {r.peer_configured_ms} ms) differs from the negotiated "
                    "value (hold time is negotiated in OPEN; it changes only when the "
                    "session re-establishes)",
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
