"""Single-node redeploy: the supported recovery for one dead or suspect SONiC switch.

``docker restart`` kills a sonic-vs node (ADR-0008), so a node is recovered by
recreating its container. Containerlab 0.83 cannot do that with ``--node-filter``
on a deployed lab (rejected), so this uses a single-node reconcile (see
``lifecycle.Lab.plan_redeploy_node``), then bootstraps only that node and runs the
non-disruptive full validation suite.

Sequence (fail closed before any mutation):

1. preconditions: switch node of this environment (hosts refused) on a supported
   platform, every *other* node running, no device lock or recovery hold on the
   node, host not busy (sonic-vm: plus the VM precheck);
2. reconcile preview (``--dry-run``): must recreate exactly that node;
3. apply the reconcile (the only disruptive step);
4. bootstrap only that node (readiness gate, GCU + FRR, persist, verify);
5. full read-only validation of the environment.

sonic-vm nodes (ADR-0008 addendum) add phases, because the recreated VM has a new
SSH host key, no project key and plaintext gNMI:

3a. forget only that node's pinned host key (project known_hosts);
3b. wait for the booting VM's sshd and install the project key with the 0600
    credentials file (``netops ssh bootstrap --wait-s``), proving key-only auth and
    passwordless sudo;
4.  bootstrap only that node (as above);
4a. re-install gNMI mutual TLS (reuse the server cert when still valid for the
    node's name/IP, else issue it like ``netops pki server``), verify, persist;
5.  full read-only validation.

Failure semantics (everything after step 3 started; the node's state is unknown):

* reconcile failed / container not running: RECOVERY_REQUIRED (exit 5);
* sonic-vm host-key forget raised, or SSH rekey failed (the VM never answered SSH
  within the wait, password/key auth or the host-key check failed, or no
  passwordless sudo): RECOVERY_REQUIRED (exit 5). The node was recreated but cannot
  be managed at all, no later phase can run, and the cause needs an operator
  (console, ``docker logs``); re-running ``redeploy-node`` once it is understood is
  the recovery;
* bootstrap failed: returns False (exit 1), validation skipped (unchanged);
* sonic-vm gNMI TLS failed: returns False (exit 1), validation skipped. The node is
  reachable and bootstrapped, but gNMI may still serve plaintext: re-run
  ``make gnmi-tls``. Its writes are not retried here;
* validation failed: returns False (exit 1).

Waiting for sshd is a read-only poll that retries connection-level errors only; no
write is retried.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from netops360.errors import LabError, NetOps360Error, RecoveryRequiredError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.generated import GeneratedEnv
from netops360.lab.lifecycle import Lab, check_host_resources, read_host_resources

Echo = Callable[[str], None]
# (device -> human description) of unexpired locks / recovery holds on devices.
HeldLocks = Callable[[], Mapping[str, str]]
Bootstrap = Callable[[str, EvidenceRecorder], bool]
Validate = Callable[[EvidenceRecorder], bool]
NodePhase = Callable[[str, EvidenceRecorder], bool]

SONIC_VS = "sonic-vs"
SONIC_VM = "sonic-vm"
SUPPORTED_PLATFORMS = (SONIC_VS, SONIC_VM)
_PHASE_ERRORS = (NetOps360Error, OSError, ValueError)


class RedeployUsageError(LabError):
    """The request itself is invalid (unknown node, host node): CLI exit 2."""


@dataclass(frozen=True)
class VmHooks:
    """The extra phases of a sonic-vm redeploy (used only when the target is sonic-vm).

    ``precheck`` runs with the other preconditions, before anything changes, and
    raises LabError to refuse (e.g. missing credentials file or lab CA).
    ``forget_host_key`` returns whether a pinned entry was removed (informational:
    no entry is fine; a stale entry left behind makes ``ssh_rekey`` fail closed on
    the changed key). ``ssh_rekey`` and ``gnmi_tls`` return success. ``gnmi_tls``
    is None when the node is not a gNMI target of the environment (recorded as
    skipped).
    """

    precheck: Callable[[str], None]
    forget_host_key: NodePhase
    ssh_rekey: NodePhase
    gnmi_tls: NodePhase | None = None


@dataclass(frozen=True)
class RedeployHooks:
    bootstrap: Bootstrap
    validate: Validate
    held_locks: HeldLocks
    host_check: Callable[[], None] = lambda: check_host_resources(read_host_resources())
    monotonic: Callable[[], float] = time.monotonic
    vm: VmHooks | None = None  # required for a sonic-vm target, ignored for sonic-vs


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


def target_platform(gen: GeneratedEnv, node: str) -> str:
    """The node's effective platform kind; anything unsupported fails closed."""
    platform = gen.devices[node].platform_kind
    if platform not in SUPPORTED_PLATFORMS:
        raise LabError(f"{node}: single-node redeploy does not support platform {platform!r}")
    return platform


def _vm_hooks(node: str, platform: str, hooks: RedeployHooks) -> VmHooks | None:
    if platform != SONIC_VM:
        return None
    if hooks.vm is None:
        raise LabError(
            f"{node} is sonic-vm: redeploy needs the sonic-vm phases (host-key forget, "
            "SSH rekey, gNMI TLS) and none were configured"
        )
    return hooks.vm


def preconditions(lab: Lab, gen: GeneratedEnv, node: str, hooks: RedeployHooks) -> None:
    """Every check that must pass before anything is touched (LabError = exit 4)."""
    check_target(gen, node)
    vm = _vm_hooks(node, target_platform(gen, node), hooks)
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
    if vm is not None:
        vm.precheck(node)


@dataclass(frozen=True)
class PreparedRedeploy:
    node: str
    generation: str
    plan: dict[str, Any]
    platform: str = SONIC_VS


def prepare(lab: Lab, gen: GeneratedEnv, node: str, hooks: RedeployHooks) -> PreparedRedeploy:
    """Preconditions + reconcile preview. Nothing in the lab changes; raises LabError
    (RedeployUsageError for a bad request) when the redeploy must be refused."""
    preconditions(lab, gen, node, hooks)
    generation = uuid.uuid4().hex[:12]
    plan = lab.plan_redeploy_node(gen, node, generation)
    return PreparedRedeploy(node, generation, plan, target_platform(gen, node))


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _vm_access(
    node: str, vm: VmHooks, rec: EvidenceRecorder, hooks: RedeployHooks, *, t0: float, echo: Echo
) -> float:
    """Forget the old host key, then wait for SSH and install the project key.
    Returns the phase duration; RecoveryRequiredError if the node is not manageable."""
    t1 = hooks.monotonic()
    try:
        removed = vm.forget_host_key(node, rec)
    except _PHASE_ERRORS as exc:
        rec.result("vm-host-key-forget", False, node, error=_error_text(exc))
        raise RecoveryRequiredError(
            f"{node}: recreated, but its old SSH host key could not be dropped: {exc}"
        ) from exc
    rec.result("vm-host-key-forget", True, node, removed=removed)
    echo(f"{node}: {'dropped the' if removed else 'no'} pinned SSH host key; waiting for SSH")
    error: str | None = None
    try:
        ok = vm.ssh_rekey(node, rec)
    except _PHASE_ERRORS as exc:
        ok, error = False, _error_text(exc)
    now = hooks.monotonic()
    detail: dict[str, Any] = {"error": error} if error else {}
    rec.result(
        "vm-ssh-rekey", ok, node, seconds=round(now - t1, 1),
        seconds_since_recreate_start=round(now - t0, 1), **detail,
    )  # fmt: skip
    echo(f"{node}: SSH key bootstrap {'ok' if ok else 'FAILED'} ({now - t1:.1f}s)")
    if not ok:
        raise RecoveryRequiredError(
            f"{node}: recreated, but the sonic-vm is not manageable over SSH (key bootstrap "
            f"failed{': ' + error if error else ''}); inspect it (console, docker logs) "
            "before re-running redeploy-node"
        )
    return now - t1


def _vm_gnmi_tls(
    node: str, vm: VmHooks, rec: EvidenceRecorder, hooks: RedeployHooks, *, t0: float, echo: Echo
) -> tuple[bool, float]:
    """Re-install gNMI mutual TLS. Returns (ok, phase duration); never raises for a
    device error (the node is manageable, so this is a plain failure, exit 1)."""
    if vm.gnmi_tls is None:
        rec.result("vm-gnmi-tls", True, node, skipped="not a gNMI target of this environment")
        echo(f"{node}: not a gNMI target; gNMI TLS skipped")
        return True, 0.0
    t1 = hooks.monotonic()
    error: str | None = None
    try:
        ok = vm.gnmi_tls(node, rec)
    except _PHASE_ERRORS as exc:
        ok, error = False, _error_text(exc)
    now = hooks.monotonic()
    detail: dict[str, Any] = {"error": error} if error else {}
    rec.result(
        "vm-gnmi-tls", ok, node, seconds=round(now - t1, 1),
        seconds_since_recreate_start=round(now - t0, 1), **detail,
    )  # fmt: skip
    outcome = "ok" if ok else "FAILED (gNMI may still serve plaintext; re-run make gnmi-tls)"
    echo(f"{node}: gNMI mutual TLS {outcome} ({now - t1:.1f}s)")
    return ok, now - t1


def execute(
    lab: Lab,
    prepared: PreparedRedeploy,
    rec: EvidenceRecorder,
    hooks: RedeployHooks,
    *,
    authorized_by: str,
    echo: Echo = print,
) -> bool:
    """Apply the previewed reconcile, (sonic-vm: rekey SSH,) bootstrap the node,
    (sonic-vm: re-install gNMI TLS,) validate. Returns the overall outcome;
    RecoveryRequiredError per the module docstring's failure semantics."""
    node = prepared.node
    vm = _vm_hooks(node, prepared.platform, hooks)  # refuse before the reconcile
    rec.set(
        "redeploy_node",
        {"node": node, "authorized_by": authorized_by, "platform": prepared.platform},
    )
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
    timings: dict[str, Any] = {"recreate_s": round(t_recreated, 1)}

    if vm is not None:
        timings["ssh_rekey_s"] = round(_vm_access(node, vm, rec, hooks, t0=t0, echo=echo), 1)

    boot_ok = hooks.bootstrap(node, rec)
    t_boot = hooks.monotonic() - t0
    rec.result("node-bootstrap", boot_ok, node, seconds_since_recreate_start=round(t_boot, 1))
    echo(f"{node}: bootstrap {'ok' if boot_ok else 'FAILED'} ({t_boot:.1f}s since start)")
    if not boot_ok:
        return False
    timings["recreate_plus_bootstrap_s"] = round(t_boot, 1)

    if vm is not None:
        tls_ok, t_tls = _vm_gnmi_tls(node, vm, rec, hooks, t0=t0, echo=echo)
        timings["gnmi_tls_s"] = round(t_tls, 1)
        if not tls_ok:
            rec.set("redeploy_timings", timings)
            return False

    val_ok = hooks.validate(rec)
    timings["total_s"] = round(hooks.monotonic() - t0, 1)
    rec.set("redeploy_timings", timings)
    echo(f"{node}: validation {'passed' if val_ok else 'FAILED'}; timings {timings}")
    return val_ok
