"""Build an immutable remediation ChangePlan for one diagnosed incident (reads only).

The plan has the same bindings as a change plan (ADR-0012: git/intent/manifest
digests, target, state snapshot digest, diff + digest, precheck digest, expiry) plus
a ``remediation`` block (incident id, action, cause, bounded parameters) that is
part of the digest. Operations::

    backup -> [checkpoint (GCU actions)] -> ONE bounded action -> postcheck
           -> [persist, only if the drift had been saved too] -> stage-gate

so it runs through the unchanged executor: fenced lock, revalidation (STALE on any
change), postconditions, rollback/RECOVERY_REQUIRED semantics, evidence.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from netops360.clock import Clock, iso
from netops360.evidence.bundle import git_info
from netops360.incidents.diagnosis import Diagnosis
from netops360.lab.generated import GeneratedEnv
from netops360.planning.builder import PlanningError, checkpoint_name, recovery_strategy
from netops360.planning.models import (
    ChangePlan,
    DeviceDiff,
    Operation,
    PrecheckResult,
    Stage,
    diff_digest,
    precheck_digest,
)
from netops360.planning.snapshot import combined_digest, snapshot_digests
from netops360.remediation.actions import ActionSpec, check_allowed
from netops360.remediation.prechecks import remediation_prechecks
from netops360.sonic.apply import saved_matches_running
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch
from netops360.sonic.frr_config import compute_delta, parse_frr_config

PrecheckFn = Callable[..., tuple[list[PrecheckResult], dict[str, Any]]]


def build_remediation_plan(
    gen: GeneratedEnv,
    switches: dict[str, SonicClient],
    diagnosis: Diagnosis,
    *,
    incident_id: str,
    diagnosis_id: int,
    creator: str,
    clock: Clock,
    expiry_s: int,
    recovery_holds: dict[str, str] | None = None,
    repo: Path | None = None,
    git: Callable[[Path], dict[str, Any]] = git_info,
    prechecks_fn: PrecheckFn = remediation_prechecks,
    precheck_details: dict[str, Any] | None = None,
    auto: bool = False,
) -> ChangePlan:
    spec: ActionSpec = check_allowed(diagnosis.cause, diagnosis.action, diagnosis.refusal)
    target = diagnosis.target_device
    if target is None or target not in switches:
        raise PlanningError(f"remediation target {target!r} is not a switch of {gen.env}")
    plan_id = uuid.uuid4().hex
    now = clock.now()
    digests, states = snapshot_digests(gen, switches, [target])
    st = states[target]
    patch = compute_patch(st.config_db, gen.candidate_config_db(target))
    delta = compute_delta(
        parse_frr_config(st.frr_text), parse_frr_config(gen.candidate_frr(target))
    )
    params = dict(diagnosis.params)
    # The plan writes exactly what was diagnosed; anything else differing is refused.
    if spec.name == "restore-port-admin-state":
        if patch != params.get("patch") or delta:
            raise PlanningError(
                f"{target}: drift changed since diagnosis (patch {patch}, frr {delta}); re-diagnose"
            )
        diff = DeviceDiff(config_db_patch=patch, frr_delta=[])
    elif spec.name == "reapply-owned-frr":
        if delta != params.get("frr_delta") or patch:
            raise PlanningError(f"{target}: drift changed since diagnosis; re-diagnose")
        diff = DeviceDiff(config_db_patch=[], frr_delta=delta)
    else:
        if patch or delta:
            raise PlanningError(f"{target}: configuration drift present; not a protocol failure")
        diff = DeviceDiff(config_db_patch=[], frr_delta=[])
    cfg_saved, frr_saved = saved_matches_running(switches[target])
    remediation = {
        "incident_id": incident_id,
        "diagnosis_id": diagnosis_id,
        "action": spec.name,
        "cause": str(diagnosis.cause),
        "target_device": target,
        "params": params,
        "preconditions": list(spec.preconditions),
        "postconditions": list(spec.postconditions),
        "auto": auto,
    }
    results, details = prechecks_fn(
        gen,
        switches[target],
        frr_text=st.frr_text,
        recovery_holds=recovery_holds or {},
        remediation=remediation,
    )
    if precheck_details is not None:
        precheck_details[target] = details
    stage = "remediation"
    ops: list[Operation] = []

    def add(kind: Any, disruptive: bool = False, **detail: Any) -> None:
        ops.append(
            Operation(
                seq=len(ops) + 1,
                stage=stage,
                device="" if kind == "stage-gate" else target,
                kind=kind,
                disruptive=disruptive,
                detail=detail,
            )
        )

    add("backup", path=f"backups/{plan_id}/{target}")
    persist_needed = False
    if spec.name == "restore-port-admin-state":
        add("checkpoint", name=checkpoint_name(plan_id))
        add("gcu-apply", ops=len(patch), action=spec.name, ports=params.get("ports"))
        # drift saved too (saved == running while drifted) -> save the restored state
        persist_needed = cfg_saved
    elif spec.name == "reapply-owned-frr":
        add("frr-apply", lines=len(delta), action=spec.name)
        persist_needed = frr_saved
    else:
        peer_ip = str(params["peer_ip"])
        add(
            "bgp-session-recover",
            True,
            peer_ip=peer_ip,
            peer_device=params["peer_device"],
            command=["vtysh", "-c", f"clear bgp ipv4 unicast {peer_ip}"],
            action=spec.name,
            reason=diagnosis.summary,
        )
    add("postcheck")
    if persist_needed:
        add("persist", reason="the drift was persisted to the saved config as well")
    add("stage-gate", checks=["bgp-all", "routes-ecmp-leaves", "host-pings"])
    blast: dict[str, Any] = {
        "devices": [target],
        "action": spec.name,
        "scope": spec.blast_radius,
        "link": params.get("link"),
        "ports": params.get("ports"),
        "peer_device": params.get("peer_device"),
        "max_concurrent_actions": 1,
        "traffic": spec.blast_radius,
    }
    git_meta = git(repo or Path.cwd())
    rec = recovery_strategy(plan_id)
    rec["remediation"] = (
        "a failed postcondition rolls back (GCU checkpoint / FRR compensating delta) or "
        "goes RECOVERY_REQUIRED; the incident is ESCALATED; nothing is retried"
    )
    plan = ChangePlan(
        plan_id=plan_id,
        created_at=iso(now),
        creator=creator,
        environment=gen.env,
        git_sha=str(git_meta.get("revision", "unknown")),
        git_dirty=git_meta.get("dirty"),
        intent_sha256=gen.intent_sha256,
        generated_manifest_sha256=gen.manifest_sha256,
        targets=[target],
        current_state_snapshot_digest=combined_digest(digests),
        device_snapshot_digests=digests,
        diff={target: diff},
        diff_digest=diff_digest({target: diff}),
        prechecks=results,
        precheck_result_digest=precheck_digest(results),
        risk=spec.risk,
        blast_radius=blast,
        approval_requirement="single-approver",
        expires_at=iso(now + timedelta(seconds=expiry_s)),
        recovery_strategy=rec,
        stages=[Stage(name=stage, devices=[target])],
        operations=ops,
        remediation=remediation,
    )
    return plan.sealed()
