"""Single-node redeploy: the supported recovery for one dead or suspect sonic-vs node.

``docker restart`` kills a sonic-vs node (ADR-0008), so a node is recovered by
recreating its container. Containerlab 0.83 cannot do that with ``--node-filter``
on a deployed lab (rejected), so this uses a single-node reconcile (see
``lifecycle.Lab.plan_redeploy_node``), then bootstraps only that node and runs the
non-disruptive full validation suite.

Sequence (fail closed before any mutation):

1. preconditions: switch node of this environment (hosts refused), every *other*
   node running, no device lock or recovery hold on the node, host not busy;
2. reconcile preview (``--dry-run``): must recreate exactly that node;
3. apply the reconcile (the only disruptive step);
4. bootstrap only that node (readiness gate, GCU + FRR, persist, verify);
5. full read-only validation of the environment.

A failure after step 3 started means the node's state is unknown: RECOVERY_REQUIRED.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from netops360.errors import LabError, RecoveryRequiredError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.generated import GeneratedEnv
from netops360.lab.lifecycle import Lab, check_host_resources, read_host_resources

Echo = Callable[[str], None]
# (device -> human description) of unexpired locks / recovery holds on devices.
HeldLocks = Callable[[], Mapping[str, str]]
Bootstrap = Callable[[str, EvidenceRecorder], bool]
Validate = Callable[[EvidenceRecorder], bool]


class RedeployUsageError(LabError):
    """The request itself is invalid (unknown node, host node): CLI exit 2."""


@dataclass(frozen=True)
class RedeployHooks:
    bootstrap: Bootstrap
    validate: Validate
    held_locks: HeldLocks
    host_check: Callable[[], None] = lambda: check_host_resources(read_host_resources())
    monotonic: Callable[[], float] = time.monotonic


def check_target(gen: GeneratedEnv, node: str) -> None:
    if node not in gen.devices:
        raise RedeployUsageError(
            f"unknown node {node!r} in env {gen.env} (nodes: {', '.join(sorted(gen.devices))})"
        )
    if not gen.devices[node].role.is_switch:
        raise RedeployUsageError(
            f"{node} is a host: single-node redeploy is supported for SONiC switches only "
            "(a host's links and exec addressing are owned by its leaf); redeploy the lab instead"
        )


def preconditions(lab: Lab, gen: GeneratedEnv, node: str, hooks: RedeployHooks) -> None:
    """Every check that must pass before anything is touched (LabError = exit 4)."""
    check_target(gen, node)
    _, missing = lab.running_devices(sorted(gen.devices))
    others = [d for d in missing if d != node]
    if others:
        raise LabError(
            f"lab {lab.name}: other nodes not running ({', '.join(others)}); "
            "single-node redeploy needs the rest of the lab healthy -- redeploy the lab"
        )
    held = hooks.held_locks()
    if node in held:
        raise LabError(
            f"{node} is locked ({held[node]}); a change job owns it -- resolve that first"
        )
    hooks.host_check()


@dataclass(frozen=True)
class PreparedRedeploy:
    node: str
    generation: str
    plan: dict[str, Any]


def prepare(lab: Lab, gen: GeneratedEnv, node: str, hooks: RedeployHooks) -> PreparedRedeploy:
    """Preconditions + reconcile preview. Nothing in the lab changes; raises LabError
    (RedeployUsageError for a bad request) when the redeploy must be refused."""
    preconditions(lab, gen, node, hooks)
    generation = uuid.uuid4().hex[:12]
    plan = lab.plan_redeploy_node(gen, node, generation)
    return PreparedRedeploy(node, generation, plan)


def execute(
    lab: Lab,
    prepared: PreparedRedeploy,
    rec: EvidenceRecorder,
    hooks: RedeployHooks,
    *,
    authorized_by: str,
    echo: Echo = print,
) -> bool:
    """Apply the previewed reconcile, bootstrap the node, validate. Returns the
    validation outcome; RecoveryRequiredError if the reconcile failed part-way."""
    node = prepared.node
    rec.set("redeploy_node", {"node": node, "authorized_by": authorized_by})
    rec.result(
        "clab-reconcile-plan", True, node, plan=prepared.plan, generation=prepared.generation
    )
    echo(f"{node}: containerlab reconcile plan ok: recreate [{node}] only")

    t0 = hooks.monotonic()
    try:
        lab.apply_reconcile()
    except LabError as exc:
        raise RecoveryRequiredError(
            f"{node}: containerlab reconcile failed after it may have removed the node: {exc}"
        ) from exc
    t_recreated = hooks.monotonic() - t0
    running, _ = lab.running_devices([node])
    if node not in running:
        raise RecoveryRequiredError(f"{node}: container not running after reconcile")
    rec.result("node-recreated", True, node, seconds=round(t_recreated, 1))
    echo(f"{node}: container recreated in {t_recreated:.1f}s; bootstrapping {node} only")

    boot_ok = hooks.bootstrap(node, rec)
    t_boot = hooks.monotonic() - t0
    rec.result("node-bootstrap", boot_ok, node, seconds_since_recreate_start=round(t_boot, 1))
    echo(f"{node}: bootstrap {'ok' if boot_ok else 'FAILED'} ({t_boot:.1f}s since start)")
    if not boot_ok:
        return False
    val_ok = hooks.validate(rec)
    t_total = hooks.monotonic() - t0
    timings: dict[str, Any] = {
        "recreate_s": round(t_recreated, 1),
        "recreate_plus_bootstrap_s": round(t_boot, 1),
        "total_s": round(t_total, 1),
    }
    rec.set("redeploy_timings", timings)
    echo(f"{node}: validation {'passed' if val_ok else 'FAILED'}; timings {timings}")
    return val_ok
