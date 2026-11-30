"""Change-job executor: revalidate -> fenced canary/batch apply -> validate -> evidence.

Runs only inside the worker (``netops worker run``). Lifecycle per ADR-0008/0011/0012::

    APPROVED -> ACQUIRING_LOCKS (sorted, fenced) -> PRECHECKING (revalidate plan
    bindings + prechecks; any mismatch -> STALE, nothing written) -> RUNNING
    (stage by stage, op by op; cancel/lease checked between ops; every write
    fenced) -> VALIDATING (full non-disruptive suite + before/after change
    comparison) -> SUCCEEDED

    failed postcheck / stage gate / validation / cancel-after-write
        -> ROLLBACK_REQUIRED -> ROLLING_BACK (reverse order: GCU rollback to the
           plan checkpoint, FRR compensating delta, session re-resets, persist)
        -> validation -> ROLLED_BACK
    unmet write postcondition / uncertain write / failed rollback
        -> RECOVERY_REQUIRED (device locks held; exit 5; never retried)

Per-device diff binding (ADR-0012 addendum): before a device's first write the delta
is recomputed from live state and must equal the approved ``plan.diff[device]``
(canonical JSON); the GCU/FRR apply steps re-check it atomically with the write. A
mismatch writes nothing to that device: STALE when no device has been changed yet,
else rollback of the devices already changed (the RUNNING -> STALE edge is guarded
"no write has started").

Unexpected exceptions (ADR-0011 addendum): anything that is not a NetOps360Error
after a write began -> RECOVERY_REQUIRED (locks held); before any write -> FAILED
(locks released). Locks are never released while the job is in a non-terminal state.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from netops360.config import Settings
from netops360.deployment import checks
from netops360.deployment.backup import Backup, BackupError, prune_backups, take_backup
from netops360.deployment.faults import Faults, authorize_faults, parse_faults
from netops360.deployment.fencing import FencedTransport
from netops360.deployment.sessions import SessionResetRefusedError, reset_session
from netops360.errors import (
    AuthorizationError,
    NetOps360Error,
    RecoveryRequiredError,
    TransportError,
)
from netops360.evidence.bundle import EvidenceRecorder, git_info, manifest_digest
from netops360.jobs.states import TERMINAL, JobState
from netops360.jobs.store import Job, JobStore, LeaseLostError, LockLostError, LockUnavailableError
from netops360.lab.generated import GeneratedEnv
from netops360.lab.host_client import HostClient
from netops360.planning.models import ChangePlan, Operation, precheck_digest
from netops360.planning.prechecks import device_prechecks
from netops360.planning.snapshot import combined_digest, snapshot_digests
from netops360.remediation.prechecks import remediation_prechecks
from netops360.remediation.session import recover_session
from netops360.sonic import apply as sonic_apply
from netops360.sonic.apply import DiffMismatchError, StepOutcome, canonical
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch, used_ports
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    RecordingTransport,
    Transport,
    TransportCapabilities,
    TransportIdentity,
)
from netops360.validation.change import compare, fabric_snapshot
from netops360.validation.live import CheckResult, LiveContext, wait_for
from netops360.validation.suite import run_validation

Echo = Callable[[str], None]
TransportFactory = Callable[[GeneratedEnv, str], Transport]
GenLoader = Callable[[str], GeneratedEnv]

WRITE_KINDS = frozenset(
    {"checkpoint", "gcu-apply", "frr-apply", "bgp-session-reset", "bgp-session-recover", "persist"}
)
# Writes that change the device's running/saved configuration or its sessions
# (a GCU checkpoint alone only adds a checkpoint file).
CONFIG_WRITE_KINDS = WRITE_KINDS - {"checkpoint"}
TransitionHook = Callable[[JobStore, str, JobState], None]
StaleGuard = Callable[[JobStore, ChangePlan], list[str]]


class NeedRollback(NetOps360Error):
    """Something failed after writes started; roll back the touched devices."""


class StaleError(NetOps360Error):
    pass


class _DropFrrWrites:
    """Fault hook: silently drops ``vtysh -f`` (simulates a write that never landed)."""

    def __init__(self, inner: Transport) -> None:
        self._inner = inner
        self.dropped: list[tuple[str, ...]] = []

    @property
    def identity(self) -> TransportIdentity:
        return self._inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._inner.capabilities

    def run(
        self, argv: Any, *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        args = tuple(str(a) for a in argv)
        if args[:2] == ("vtysh", "-f"):
            self.dropped.append(args)
            return CommandResult(args, 0, "", "", 0.0)
        return self._inner.run(argv, stdin=stdin, timeout=timeout)


@dataclass(frozen=True)
class ExecHooks:
    """Live check implementations used by the executor (overridable in offline tests)."""

    prechecks: Callable[..., tuple[list[Any], dict[str, Any]]] = device_prechecks
    device_postcheck: Callable[..., list[CheckResult]] = checks.device_postcheck
    stage_gate: Callable[[LiveContext], list[CheckResult]] = checks.stage_gate
    fabric_snapshot: Callable[..., dict[str, Any]] = fabric_snapshot
    suite: Callable[..., bool] = run_validation
    leaf_guard: Callable[..., tuple[bool, dict[str, Any]]] = checks.leaf_redundancy_guard
    # Slice G: prechecks for remediation plans (expect the diagnosed fault, nothing else)
    remediation_prechecks: Callable[..., tuple[list[Any], dict[str, Any]]] = remediation_prechecks
    # Called after every job transition (the worker wires incident bookkeeping here);
    # failures are recorded as limitations and never affect the job.
    on_transition: TransitionHook | None = None
    # Extra STALE reasons checked during revalidation (e.g. a maintenance window).
    stale_guard: StaleGuard | None = None


@dataclass
class DeviceProgress:
    backup: Backup | None = None
    checkpoint: str | None = None
    resets: list[str] = field(default_factory=list)  # peer IPs reset during apply
    complete: bool = False
    config_written: bool = False  # a CONFIG_WRITE_KINDS write was started
    diff_verified: bool = False  # live delta == approved plan.diff[device]


class ChangeExecutor:
    def __init__(
        self,
        store: JobStore,
        settings: Settings,
        job: Job,
        *,
        worker_id: str,
        gen_loader: GenLoader,
        transport_factory: TransportFactory,
        echo: Echo = print,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        lease_lost: threading.Event | None = None,
        git: Callable[[Path], dict[str, Any]] = git_info,
        hooks: ExecHooks | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.job = job
        self.worker_id = worker_id
        self.gen_loader = gen_loader
        self.tf = transport_factory
        self.echo = echo
        self.sleep = sleep
        self.monotonic = monotonic
        self.lease_lost = lease_lost or threading.Event()
        self.git = git
        self.hooks = hooks or ExecHooks()
        self.plan: ChangePlan = store.get_plan(str(job.plan_id))
        self.gen: GeneratedEnv
        self.switches: dict[str, SonicClient] = {}
        self.tokens: dict[str, int] = {}
        self.progress: dict[str, DeviceProgress] = {}
        self.touched: list[str] = []  # devices where a write started, in order
        self.fenced: dict[str, FencedTransport] = {}
        self.faults: Faults = parse_faults(list(job.options.get("faults", [])))
        self.state = job.state
        self.result: dict[str, Any] = {
            "plan_id": self.plan.plan_id,
            "plan_digest": self.plan.digest,
        }
        self.rec = EvidenceRecorder(
            settings.evidence,
            environment=self.plan.environment,
            operation="remediation-execute" if self.plan.is_remediation else "change-execute",
            repo=settings.repo,
            clock=store.clock.now,
            run_id=job.job_id,
            git=git,
        )

    # ------------------------------------------------------------------ helpers

    def say(self, msg: str) -> None:
        self.echo(f"[job {self.job.job_id[:8]}] {msg}")

    def move(self, dst: JobState, reason: str = "") -> None:
        self.store.transition(
            self.job.job_id, dst, self.worker_id, reason, lease_owner=self.worker_id
        )
        self.rec.step(
            {
                "device": "",
                "step": "transition",
                "status": f"{self.state}->{dst}",
                "detail": {"reason": reason},
            }
        )
        self.say(f"{self.state} -> {dst} {reason}")
        self.state = dst
        if self.hooks.on_transition is not None:
            try:
                self.hooks.on_transition(self.store, self.job.job_id, dst)
            except Exception as exc:  # bookkeeping must never break a job
                self.rec.limitation(f"transition hook failed: {type(exc).__name__}: {exc}")

    def check_lease(self) -> None:
        if self.lease_lost.is_set():
            raise LeaseLostError("heartbeat lost the job lease")
        self.store.assert_lease(self.job.job_id, self.worker_id)

    def cancel_requested(self) -> bool:
        return self.store.get_job(self.job.job_id).cancel_requested

    def step(self, outcome: StepOutcome) -> None:
        d = outcome.as_dict()
        self.rec.step(d)
        self.add_step(
            outcome.step,
            outcome.status,
            outcome.device,
            detail=outcome.detail,
            warnings=outcome.warnings,
        )
        warn = f" WARN {outcome.warnings}" if outcome.warnings else ""
        self.say(f"{outcome.device}: {outcome.step}: {outcome.status}{warn}")

    def add_step(self, step: str, status: str, device: str = "", **detail: Any) -> None:
        self.store.add_step(
            self.job.job_id, step, status, device, lease_owner=self.worker_id, **detail
        )

    def write_phase(self, phase: str, step: str) -> None:
        self.store.set_write_phase(self.job.job_id, phase, step, lease_owner=self.worker_id)

    def record_checks(self, results: list[CheckResult]) -> bool:
        ok = True
        for r in results:
            self.rec.result(r.name, r.passed, r.device, **r.detail)
            ok &= r.passed
            if not r.passed:
                self.say(f"FAIL {r.name} {r.device}")
        return ok

    def fence(self, device: str) -> Callable[[], None]:
        def check() -> None:
            self.check_lease()
            token = self.tokens.get(device)
            if token is None:
                raise LockLostError(f"no lock held on {device}")
            self.store.check_fence(device, self.job.job_id, token)

        return check

    def build_clients(
        self, gen: GeneratedEnv
    ) -> tuple[dict[str, SonicClient], dict[str, HostClient]]:
        switches: dict[str, SonicClient] = {}
        # Tag evidence with the environment's switch platforms (e.g. "sonic-vm+sonic-vs").
        self.rec.meta["platform"] = "+".join(sorted({d.platform_kind for d in gen.switches()}))
        for d in gen.switches():
            inner = RecordingTransport(self.tf(gen, d.name), self.rec.record_command)
            ft = FencedTransport(inner, self.fence(d.name))
            self.fenced[d.name] = ft
            switches[d.name] = SonicClient(ft, sleep=self.sleep, clock=self.monotonic)
        hosts = {
            d.name: HostClient(RecordingTransport(self.tf(gen, d.name), self.rec.record_command))
            for d in gen.hosts()
        }
        return switches, hosts

    @property
    def writes_issued(self) -> int:
        return sum(t.writes for t in self.fenced.values())

    # ------------------------------------------------------------------ main

    def run(self) -> JobState:
        plan = self.plan
        self.rec.set(
            "job",
            {
                "job_id": self.job.job_id,
                "executed_by": self.job.executed_by,
                "options": self.job.options,
            },
        )
        self.rec.set(
            "plan",
            {
                "plan_id": plan.plan_id,
                "digest": plan.digest,
                "risk": plan.risk,
                "targets": plan.targets,
                "creator": plan.creator,
                "stages": [s.model_dump() for s in plan.stages],
            },
        )
        self.rec.snapshot("plan", "fabric", "plan.json", plan.model_dump(mode="json"))
        if self.job.approval_id:
            self.rec.set("approvals", [self.store.get_approval(self.job.approval_id).model_dump()])
        if plan.remediation is not None:
            self.rec.set("remediation", plan.remediation)
        self.rec.set("faults_requested", list(self.job.options.get("faults", [])))
        self.rec.set("intent_sha256", plan.intent_sha256)
        self.rec.set("generated_manifest_sha256", plan.generated_manifest_sha256)
        self.rec.set("targets", plan.targets)
        try:
            self._run()
        except LeaseLostError as exc:
            # Another worker owns the job now (or will classify it). Write nothing more.
            self.say(f"LEASE LOST: {exc}; stopping without further writes")
            self.result["lease_lost"] = str(exc)
            self.rec.limitation(f"worker lost lease: {exc}")
        except Exception as exc:  # F1: nothing may leave a job RUNNING without its locks
            self.unexpected(exc)
        finally:
            self.finish_job()
        return self.state

    def unexpected(self, exc: BaseException) -> None:
        """Classify an exception that escaped every specific handler (ADR-0011 addendum).

        A write began -> RECOVERY_REQUIRED (locks held, never retried); no write yet ->
        FAILED. If even that transition fails, the job stays non-terminal and its locks
        stay held; ``finish_job`` clears the lease so restart classification takes over.
        """
        reason = f"unexpected {type(exc).__name__}: {exc}"
        self.say(f"UNEXPECTED ERROR in {self.state}: {reason}")
        self.result["unexpected_error"] = reason
        self.rec.limitation(f"executor caught {reason}")
        if self.state in TERMINAL:
            return  # e.g. checkpoint cleanup after SUCCEEDED: the outcome stands
        try:
            if self.touched:
                self.recovery_required(f"{reason} after writes started")
            else:
                self.result["error"] = reason
                self.move(JobState.FAILED, f"{reason} (nothing written)")
        except LeaseLostError as lexc:
            self.result["lease_lost"] = str(lexc)
        except Exception as mexc:  # the store itself failed: leave it to restart handling
            self.result["classification_error"] = f"{type(mexc).__name__}: {mexc}"
            self.rec.limitation(f"could not record the outcome: {type(mexc).__name__}: {mexc}")

    def finish_job(self) -> None:
        """Release (terminal, non-recovery) or keep locks, write evidence, finish the row."""
        self.result["final_state"] = str(self.state)
        self.result["writes_issued"] = self.writes_issued
        self.result["touched_devices"] = self.touched
        try:
            self.record_post_digests()
        except Exception as exc:  # evidence enrichment only
            self.rec.limitation(f"post-state digests failed: {type(exc).__name__}: {exc}")
        lease_lost = "lease_lost" in self.result
        terminal = self.state in TERMINAL
        if terminal and self.state is not JobState.RECOVERY_REQUIRED and not lease_lost:
            self.store.release_locks(self.job.job_id)
        elif not terminal and not lease_lost:
            # Never release locks in a non-terminal state; restart classification decides.
            self.rec.limitation(
                f"job left in non-terminal state {self.state}: locks kept, lease cleared "
                "for restart classification"
            )
        self.rec.set("result", self.result)
        path: Path | None = None
        manifest_sha: str | None = None
        try:
            path = self.rec.finalize(str(self.state).lower())
            manifest_sha = manifest_digest(path)
            self.result["evidence"] = str(path)
            self.result["evidence_manifest_sha256"] = manifest_sha
        except Exception as exc:
            self.result["evidence_error"] = f"{type(exc).__name__}: {exc}"
        if not lease_lost:
            try:
                self.store.finish(
                    self.job.job_id,
                    self.result,
                    str(path) if path else None,
                    evidence_manifest_sha256=manifest_sha,
                    lease_owner=self.worker_id,
                )
            except LeaseLostError as exc:
                self.result["lease_lost"] = str(exc)
                self.say(f"LEASE LOST before finish: {exc}; result not recorded on the job")
        self.store.audit(
            self.worker_id,
            "job.finish",
            self.job.job_id,
            str(self.state),
            {
                "evidence": str(path) if path else None,
                "evidence_manifest_sha256": manifest_sha,
                "writes_issued": self.writes_issued,
            },
        )
        self.say(f"evidence bundle: {path}")

    def _run(self) -> None:
        plan = self.plan
        self.move(JobState.ACQUIRING_LOCKS, f"targets {plan.targets}")
        try:
            authorize_faults(self.faults)
        except AuthorizationError as exc:
            self.result["error"] = str(exc)
            self.move(JobState.FAILED, str(exc))
            return
        try:
            self.tokens = self.store.acquire_locks(
                self.job.job_id, plan.targets, self.settings.lock_ttl_s
            )
        except LockUnavailableError as exc:
            self.result["error"] = str(exc)
            self.move(JobState.FAILED, f"lock unavailable: {exc}")
            return
        self.rec.set("locks", {"fencing_tokens": self.tokens, "holder_job_id": self.job.job_id})
        self.move(JobState.PRECHECKING, f"locks held, fencing tokens {self.tokens}")
        try:
            gen, switches, hosts, pre_fabric = self.revalidate()
        except StaleError as exc:
            self.result["stale_reasons"] = str(exc)
            self.result["writes_issued_before_stale"] = self.writes_issued
            self.move(JobState.STALE, str(exc))
            return
        except LeaseLostError:
            raise
        except NetOps360Error as exc:
            self.result["error"] = f"revalidation failed: {type(exc).__name__}: {exc}"
            self.move(JobState.FAILED, self.result["error"] + " (nothing written)")
            return
        self.gen = gen
        ctx = LiveContext(gen, switches, hosts, self.rec, sleep=self.sleep, clock=self.monotonic)
        self.ctx = ctx
        try:
            self.move(JobState.RUNNING, f"{len(plan.operations)} operations")
            self.run_stages(ctx)
            self.move(JobState.VALIDATING, "all stages complete")
            if not self.post_validate(ctx, pre_fabric):
                raise NeedRollback("post-change validation failed")
            self.move(JobState.SUCCEEDED, f"writes issued: {self.writes_issued}")
            self.cleanup_checkpoints(ctx)
        except NeedRollback as exc:
            self.roll_back_or_fail(ctx, str(exc))
        except DiffMismatchError as exc:
            self.diff_mismatch(ctx, exc)
        except RecoveryRequiredError as exc:
            self.recovery_required(str(exc))
        except LeaseLostError:
            raise
        except (TransportError, LockLostError) as exc:
            if self.touched:
                self.recovery_required(f"uncertain state after {type(exc).__name__}: {exc}")
            else:
                self.result["error"] = str(exc)
                self.move(JobState.FAILED, f"{type(exc).__name__}: {exc} (nothing written)")
        except NetOps360Error as exc:
            # Unexpected read/command failure: never guess. Written -> recovery; else failed.
            if self.touched:
                self.recovery_required(f"unexpected {type(exc).__name__} after writes: {exc}")
            else:
                self.result["error"] = str(exc)
                self.move(JobState.FAILED, f"{type(exc).__name__}: {exc} (nothing written)")

    def roll_back_or_fail(self, ctx: LiveContext, reason: str) -> None:
        """NeedRollback semantics: nothing written -> FAILED/CANCELLED, else roll back the
        touched devices in reverse order (failure -> RECOVERY_REQUIRED)."""
        if not self.touched:
            self.result["error"] = reason
            cancel = "cancel" in reason and self.state is JobState.RUNNING
            terminal = JobState.CANCELLED if cancel else JobState.FAILED
            self.move(terminal, f"{reason} (no device was written)")
            return
        self.result["rollback_reason"] = reason
        self.move(JobState.ROLLBACK_REQUIRED, reason)
        try:
            self.move(JobState.ROLLING_BACK, f"devices {list(reversed(self.touched))}")
            self.rollback(ctx)
            self.move(JobState.ROLLED_BACK, "rollback validated")
            self.cleanup_checkpoints(ctx)
        except LeaseLostError:
            raise
        except (RecoveryRequiredError, NetOps360Error) as rexc:
            self.recovery_required(f"rollback failed: {type(rexc).__name__}: {rexc}")

    def diff_mismatch(self, ctx: LiveContext, exc: DiffMismatchError) -> None:
        """The approved per-device diff no longer matches live state (ADR-0012 addendum).

        Nothing is written to ``exc.device`` after the mismatch. A device whose only
        write so far was the GCU checkpoint (the race window between the pre-write check
        and the apply step) is dropped from the rollback set: its configuration was not
        changed, and rolling it back to a backup older than the out-of-band change would
        revert that change. Then: no configuration changed anywhere -> STALE; else the
        changed devices are rolled back (RUNNING -> STALE requires "no write started").
        """
        dev = exc.device
        reason = f"approved diff no longer matches live state: {exc}"
        self.result["stale_reasons"] = reason
        self.result["approved_diff_mismatch"] = {"device": dev, **exc.detail}
        self.rec.result("approved-diff-binding", False, dev, **exc.detail)
        prog = self.progress.get(dev)
        if dev in self.touched and prog is not None and not prog.config_written:
            self.touched.remove(dev)
            self.rec.limitation(
                f"{dev}: GCU checkpoint {prog.checkpoint} was taken before the diff mismatch "
                "was detected; it is left in place (configuration unchanged)"
            )
        if not any(self.progress[d].config_written for d in self.touched):
            self.result["writes_issued_before_stale"] = self.writes_issued
            self.touched.clear()
            self.move(JobState.STALE, f"{reason} (no configuration written; re-plan)")
            return
        self.roll_back_or_fail(ctx, reason)

    def record_post_digests(self) -> None:
        """Re-read every target's state digest at the end (proves what changed / not)."""
        if not self.switches:
            return
        try:
            post, _ = snapshot_digests(self.gen, self.switches, self.plan.targets)
        except NetOps360Error as exc:
            self.rec.limitation(f"post-state digests unavailable: {exc}")
            return
        pre = self.plan.device_snapshot_digests
        self.result["state_digests"] = {
            d: {"plan": pre.get(d), "end": v, "changed": pre.get(d) != v} for d, v in post.items()
        }
        self.result["devices_unchanged"] = sorted(d for d, v in post.items() if pre.get(d) == v)

    def recovery_required(self, reason: str) -> None:
        self.result["recovery_reason"] = reason
        self.rec.result("recovery-required", False, "", reason=reason)
        self.move(JobState.RECOVERY_REQUIRED, reason)
        self.store.hold_for_recovery(self.job.job_id, self.touched or self.plan.targets)
        self.say(
            "RECOVERY_REQUIRED: device locks held; inspect evidence, recover, then "
            f"'netops recovery resolve {self.job.job_id}'"
        )

    # ------------------------------------------------------------------ revalidation

    def revalidate(
        self,
    ) -> tuple[GeneratedEnv, dict[str, SonicClient], dict[str, HostClient], dict[str, Any]]:
        """ADR-0012 step list. Raises StaleError (nothing written) on any mismatch."""
        plan = self.plan
        reasons: list[str] = []
        checks_out: dict[str, Any] = {}
        if plan.expires_at <= self.store.now():
            reasons.append(f"plan expired at {plan.expires_at}")
        try:
            gen = self.gen_loader(plan.environment)
        except NetOps360Error as exc:
            raise StaleError(f"intent/generated artifacts changed or invalid: {exc}") from None
        git_meta = self.git(self.settings.repo)
        now_vals = {
            "git_sha": str(git_meta.get("revision", "unknown")),
            "git_dirty": git_meta.get("dirty"),
            "intent_sha256": gen.intent_sha256,
            "generated_manifest_sha256": gen.manifest_sha256,
        }
        for key, val in now_vals.items():
            checks_out[key] = {"plan": getattr(plan, key), "now": val}
            if getattr(plan, key) != val:
                reasons.append(f"{key} changed: {getattr(plan, key)} -> {val}")
        switch_names = sorted(d.name for d in gen.switches())
        missing = sorted(set(plan.targets) - set(switch_names))
        if missing:
            reasons.append(f"targets no longer in environment: {missing}")
        switches, hosts = self.build_clients(gen)
        self.gen, self.switches = gen, switches
        if not missing:
            digests, states = snapshot_digests(gen, switches, plan.targets)
            combined = combined_digest(digests)
            checks_out["current_state_snapshot_digest"] = {
                "plan": plan.current_state_snapshot_digest,
                "now": combined,
                "per_device": {
                    d: {"plan": plan.device_snapshot_digests.get(d), "now": v}
                    for d, v in digests.items()
                },
            }
            if combined != plan.current_state_snapshot_digest:
                changed = [
                    d for d, v in digests.items() if plan.device_snapshot_digests.get(d) != v
                ]
                reasons.append(f"device state changed since plan on {changed}")
            pre: list[Any] = []
            details: dict[str, Any] = {}
            holds = {d: j for d, j in self.store.recovery_holds().items() if j != self.job.job_id}
            for t in plan.targets:
                if plan.remediation is not None:
                    res, det = self.hooks.remediation_prechecks(
                        gen,
                        switches[t],
                        frr_text=states[t].frr_text,
                        recovery_holds=holds,
                        remediation=plan.remediation,
                    )
                else:
                    res, det = self.hooks.prechecks(
                        gen, switches[t], frr_text=states[t].frr_text, recovery_holds=holds
                    )
                pre += res
                details[t] = det
            pdig = precheck_digest(pre)
            checks_out["precheck_result_digest"] = {
                "plan": plan.precheck_result_digest,
                "now": pdig,
            }
            failed = [f"{p.device}:{p.check}" for p in pre if not p.passed]
            checks_out["prechecks_failed_now"] = failed
            if pdig != plan.precheck_result_digest:
                reasons.append(f"precheck results changed since plan (failing now: {failed})")
            self.rec.snapshot("pre", "fabric", "prechecks.json", details)
            for t in plan.targets:
                self.rec.snapshot("pre", t, "snapshot.json", states[t].snapshot(gen))
        if self.hooks.stale_guard is not None:
            guard = self.hooks.stale_guard(self.store, plan)
            checks_out["stale_guard"] = guard
            reasons += guard
        self.rec.set("preconditions", checks_out)
        self.result["revalidation"] = checks_out
        if reasons:
            self.say("STALE: " + "; ".join(reasons))
            raise StaleError("; ".join(reasons))
        self.say("revalidation OK: git/intent/manifest/targets/state/prechecks unchanged")
        ctx = LiveContext(gen, switches, hosts, self.rec, sleep=self.sleep, clock=self.monotonic)
        pre_fabric = self.hooks.fabric_snapshot(ctx, self.settings.telemetry_exporter_url)
        self.rec.snapshot("pre", "fabric", "fabric_state.json", pre_fabric)
        return gen, switches, hosts, pre_fabric

    # ------------------------------------------------------------------ apply

    def between_ops(self) -> None:
        self.check_lease()
        if self.cancel_requested():
            raise NeedRollback("cancel requested by operator")

    def run_stages(self, ctx: LiveContext) -> None:
        for stage in self.plan.stages:
            self.say(f"stage {stage.name}: {stage.devices}")
            for op in [o for o in self.plan.operations if o.stage == stage.name]:
                self.between_ops()
                self.run_op(ctx, op)
            self.add_step(f"stage-complete:{stage.name}", "ok")

    def verify_device_diff(self, dev: str, c: SonicClient) -> None:
        """ADR-0012 per-device binding: the delta recomputed from live state must equal
        the approved ``plan.diff[dev]`` (canonical JSON). Reads only."""
        approved = self.plan.diff.get(dev)
        if approved is None:
            raise DiffMismatchError(dev, "plan diff", None, "device has no approved diff")
        try:
            patch = compute_patch(c.config_db(), self.gen.candidate_config_db(dev))
            delta = compute_delta(
                parse_frr_config(c.frr_running_config()),
                parse_frr_config(self.gen.candidate_frr(dev)),
            )
        except ValueError as exc:
            raise DiffMismatchError(dev, "diff", "computable", f"{exc}") from None
        if canonical(patch) != canonical(approved.config_db_patch):
            raise DiffMismatchError(dev, "CONFIG_DB patch", approved.config_db_patch, patch)
        if canonical(delta) != canonical(approved.frr_delta):
            raise DiffMismatchError(dev, "FRR delta", approved.frr_delta, delta)
        self.rec.result("approved-diff-binding", True, dev)

    def reset_target_hold(
        self, c: SonicClient, dev: str, peer_ip: str, peer_dev: str, op: Operation
    ) -> int:
        """Negotiated hold a reset from ``dev`` will produce: min(local configured, the
        PEER's live configured hold). Fails closed (NeedRollback, nothing written) when the
        peer cannot be read, or when the value differs from the one the plan scheduled
        (``negotiated_hold_after_ms``; absent in plans built before the ADR-0015 addendum)."""
        n = c.bgp_neighbors().get(peer_ip)
        peer_cfg, err = checks.peer_configured_hold_ms(self.switches, self.gen, dev, peer_dev)
        if n is None or n.configured_hold_ms <= 0 or peer_cfg is None:
            raise NeedRollback(
                f"{dev}: cannot derive the negotiated hold for {peer_ip} "
                f"({err or 'local configured hold unknown'}); reset not attempted"
            )
        want = min(n.configured_hold_ms, peer_cfg)
        planned = op.detail.get("negotiated_hold_after_ms")
        if planned is not None and int(planned) != want:
            raise NeedRollback(
                f"{dev}: reset of {peer_ip} would negotiate {want} ms, plan scheduled "
                f"{planned} ms (configured holds changed); reset not attempted"
            )
        return want

    def run_op(self, ctx: LiveContext, op: Operation) -> None:
        dev = op.device
        prog = self.progress.setdefault(dev, DeviceProgress()) if dev else DeviceProgress()
        c = ctx.switches[dev] if dev else None
        step = f"{op.seq}:{op.kind}:{dev}"
        prior_config_written = prog.config_written
        if op.kind in WRITE_KINDS:
            if prog.backup is None:
                raise NeedRollback(f"{dev}: no backup before write (fail closed)")
            if not prog.diff_verified:
                assert c is not None  # noqa: S101
                self.verify_device_diff(dev, c)  # before ANY write to this device
                prog.diff_verified = True
            if dev not in self.touched:
                self.touched.append(dev)
            if op.kind in CONFIG_WRITE_KINDS:
                prog.config_written = True
            self.write_phase("in-flight", step)
        if op.kind == "backup":
            assert c is not None  # noqa: S101
            try:
                prog.backup = take_backup(
                    c,
                    self.settings.backups,
                    plan_id=self.plan.plan_id,
                    job_id=self.job.job_id,
                    meta={
                        "intent_sha256": self.plan.intent_sha256,
                        "generated_manifest_sha256": self.plan.generated_manifest_sha256,
                        "taken_at": self.store.now(),
                    },
                )
            except BackupError as exc:
                raise NeedRollback(str(exc)) from exc
            self.step(
                StepOutcome(
                    dev,
                    "backup",
                    "ok",
                    {"path": str(prog.backup.path), "digests": prog.backup.digests},
                )
            )
            return
        if op.kind == "checkpoint":
            assert c is not None  # noqa: S101
            name = str(op.detail["name"])
            self.step(sonic_apply.take_checkpoint(c, name))
            prog.checkpoint = name
        elif op.kind in ("gcu-apply", "frr-apply"):
            assert c is not None  # noqa: S101
            try:
                if op.kind == "gcu-apply":
                    out = sonic_apply.apply_config_db(
                        c,
                        self.gen.candidate_config_db(dev),
                        self.job.job_id,
                        checkpoint=prog.checkpoint,
                        expected_patch=self.plan.diff[dev].config_db_patch,
                    )
                else:
                    out = sonic_apply.apply_frr(
                        c,
                        self.gen.candidate_frr(dev),
                        self.job.job_id,
                        expected_delta=self.plan.diff[dev].frr_delta,
                    )
            except DiffMismatchError:
                # Raised before anything was staged or written by this step.
                prog.config_written = prior_config_written
                self.write_phase("verified", f"{step}:diff-mismatch")
                raise
            self.step(out)
        elif op.kind == "bgp-session-reset":
            assert c is not None  # noqa: S101
            peer_ip, peer_dev = str(op.detail["peer_ip"]), str(op.detail["peer_device"])
            try:
                want = self.reset_target_hold(c, dev, peer_ip, peer_dev, op)
            except NeedRollback:
                self.write_phase("verified", f"{step}:refused")
                raise
            now_n = c.bgp_neighbors().get(peer_ip)
            if now_n is not None and now_n.state == "Established" and now_n.hold_ms == want:
                # Idempotent: already renegotiated (e.g. the session re-established since).
                self.step(
                    StepOutcome(
                        dev,
                        f"bgp-session-reset:{peer_ip}",
                        "noop",
                        {"reason": f"negotiated hold already {want} ms"},
                    )
                )
                self.write_phase("verified", f"{step}:noop")
                return
            try:
                out = reset_session(
                    c,
                    peer_ip,
                    guard=lambda: self.hooks.leaf_guard(ctx, dev, peer_dev),
                    sleep=self.sleep,
                    clock=self.monotonic,
                )
            except SessionResetRefusedError as exc:
                self.write_phase("verified", f"{step}:refused")
                raise NeedRollback(str(exc)) from exc
            prog.resets.append(peer_ip)
            self.step(out)
        elif op.kind == "bgp-session-recover":
            assert c is not None  # noqa: S101
            peer_ip, peer_dev = str(op.detail["peer_ip"]), str(op.detail["peer_device"])
            try:
                out = recover_session(
                    c,
                    peer_ip,
                    guard=lambda: self.hooks.leaf_guard(ctx, dev, peer_dev),
                    sleep=self.sleep,
                    clock=self.monotonic,
                )
            except SessionResetRefusedError as exc:
                self.write_phase("verified", f"{step}:refused")
                raise NeedRollback(str(exc)) from exc
            self.step(out)
        elif op.kind == "postcheck":
            results = self.hooks.device_postcheck(ctx, dev, intended=True)
            if dev in self.faults.postcheck_fail:
                results.append(
                    CheckResult(
                        "injected-postcheck-failure",
                        dev,
                        False,
                        {
                            "fault": f"postcheck-fail:{dev}",
                            "authorized_by": "NETOPS360_ALLOW_FAULTS=1",
                        },
                    )
                )
            ok = self.record_checks(results)
            self.add_step("postcheck", "pass" if ok else "fail", dev)
            if not ok:
                failed = [r.name for r in results if not r.passed]
                raise NeedRollback(f"{dev}: postcheck failed {failed}")
            return
        elif op.kind == "persist":
            assert c is not None  # noqa: S101
            self.step(sonic_apply.persist(c))
            prog.complete = True
            self.add_step("device-complete", "ok", dev)
        elif op.kind == "stage-gate":
            results = self.hooks.stage_gate(ctx)
            if op.stage in self.faults.stage_gate_fail:
                results.append(
                    CheckResult(
                        "injected-stage-gate-failure",
                        "fabric",
                        False,
                        {"fault": f"stage-gate-fail:{op.stage}"},
                    )
                )
            ok = self.record_checks(results)
            self.add_step(f"stage-gate:{op.stage}", "pass" if ok else "fail")
            self.say(f"stage gate {op.stage}: {'PASS' if ok else 'FAIL'} ({len(results)} checks)")
            if not ok:
                raise NeedRollback(f"stage gate after {op.stage} failed")
            return
        else:  # pragma: no cover - plan schema forbids other kinds
            raise NeedRollback(f"unknown operation kind {op.kind}")
        self.write_phase("verified", step)

    # ------------------------------------------------------------------ validation

    def hold_extra(self, ctx: LiveContext) -> Callable[[str], list[CheckResult]]:
        def extra(name: str) -> list[CheckResult]:
            if name in self.plan.targets:
                return [checks.check_bgp_hold(ctx, name)]
            return []

        return extra

    def post_validate(self, ctx: LiveContext, pre_fabric: dict[str, Any]) -> bool:
        self.say("post-validation: full non-disruptive suite (+ECMP, hold times)")
        ok = self.hooks.suite(
            ctx,
            echo=lambda m: None,
            bypass=False,
            intended_scope=set(self.plan.targets),
            extra=self.hold_extra(ctx),
            snapshot_phases=("validate-start", "validate-end"),
        )
        post = self.hooks.fabric_snapshot(ctx, self.settings.telemetry_exporter_url)
        self.rec.snapshot("post", "fabric", "fabric_state.json", post)
        resets = {o.device for o in self.plan.operations if o.kind == "bgp-session-reset"}
        peers = {
            str(o.detail["peer_device"])
            for o in self.plan.operations
            if o.kind == "bgp-session-reset"
        }
        if self.plan.remediation is not None:
            # Starts degraded: services must not change; BGP/interfaces/routes were proven
            # against intent by the suite above; config may change only on the target.
            domain = set(self.plan.targets) | {
                str(o.detail["peer_device"])
                for o in self.plan.operations
                if "peer_device" in o.detail
            }
            params = self.plan.remediation.get("params", {})
            if isinstance(params, dict) and params.get("peer_device"):
                domain.add(str(params["peer_device"]))
            for i in self.gen.devices[self.plan.targets[0]].interfaces:
                if i.port in (params.get("ports") or []):
                    domain.add(i.peer_device)
            cmp = compare(
                pre_fabric,
                post,
                config_may_change=set(self.plan.changed_devices),
                hold_may_change=domain,
                unchanged_keys=("services",),
            )
        else:
            cmp = compare(
                pre_fabric,
                post,
                config_may_change=set(self.plan.changed_devices),
                hold_may_change=resets | peers,
            )
        ok &= self.record_checks(cmp)
        passed = sum(1 for r in self.rec.results if r["passed"])
        self.result["validation"] = {
            "passed": ok,
            "checks_passed": passed,
            "checks_total": len(self.rec.results),
        }
        self.say(f"post-validation {'PASSED' if ok else 'FAILED'}")
        return ok

    # ------------------------------------------------------------------ rollback

    def rollback(self, ctx: LiveContext) -> None:
        rb: dict[str, Any] = {}
        for dev in reversed(self.touched):
            self.check_lease()
            rb[dev] = self.rollback_device(ctx, dev)
        self.rec.set("rollback", rb)
        results: list[CheckResult] = []
        for dev in self.touched:
            prog = self.progress[dev]
            assert prog.backup is not None  # noqa: S101
            results.append(
                checks.check_running_vs_backup(
                    ctx.switches[dev], ctx.gen, prog.backup.config_db, prog.backup.frr_running
                )
            )
        for dev in self.touched:
            ips = set(self.progress[dev].resets)
            if ips:
                # Sessions reset during the job (apply and rollback) must have negotiated
                # min(both ends' live configured hold) once every device is restored.
                results.append(
                    wait_for(
                        ctx,
                        lambda d=dev, i=ips: checks.check_bgp_hold_consistent(ctx, d, i),  # type: ignore[misc]
                        30,
                    )
                )
        ok = self.record_checks(results)
        self.say("rollback validation: full non-disruptive suite (running == backup)")
        untouched_targets = set(self.plan.targets) - set(self.touched)
        intended = {d for d in untouched_targets if self.plan.diff[d].empty}
        ok &= self.hooks.suite(
            ctx,
            echo=lambda m: None,
            bypass=False,
            intended_scope=intended,
            snapshot_phases=("rollback-validate-start", "rollback-validate-end"),
        )
        self.result["rollback"] = {"devices": list(reversed(self.touched)), "validated": ok}
        if not ok:
            raise RecoveryRequiredError("rollback validation failed")

    def rollback_device(self, ctx: LiveContext, dev: str) -> dict[str, Any]:
        prog = self.progress[dev]
        c = ctx.switches[dev]
        if prog.backup is None:
            raise RecoveryRequiredError(f"{dev}: no backup to roll back to")
        self.say(f"rolling back {dev}")
        self.write_phase("in-flight", f"rollback:{dev}")
        if prog.checkpoint is not None:
            ports = used_ports(ctx.gen.candidate_config_db(dev))
            self.step(
                sonic_apply.rollback_config_db(c, prog.checkpoint, prog.backup.config_db, ports)
            )
        frr_client = c
        dropper: _DropFrrWrites | None = None
        if dev in self.faults.rollback_fail:
            dropper = _DropFrrWrites(c.transport)
            frr_client = SonicClient(dropper, sleep=self.sleep, clock=self.monotonic)
            self.say(f"{dev}: INJECTED rollback failure: FRR compensating write will be dropped")
        out = sonic_apply.apply_frr(frr_client, prog.backup.frr_running, f"rb-{self.job.job_id}")
        out.step = "frr-compensating-rollback"
        self.step(out)
        for peer_ip in prog.resets:
            peer_dev = next(
                p["peer_device"]
                for p in ctx.gen.expectations["bgp"]["devices"][dev]["peers"]
                if p["peer_ip"] == peer_ip
            )
            self.step(
                reset_session(
                    c,
                    peer_ip,
                    guard=lambda pd=peer_dev: self.hooks.leaf_guard(ctx, dev, pd),  # type: ignore[misc]
                    sleep=self.sleep,
                    clock=self.monotonic,
                )
            )
        self.step(sonic_apply.persist(c))
        self.write_phase("verified", f"rollback:{dev}")
        return {
            "checkpoint": prog.checkpoint,
            "backup": str(prog.backup.path),
            "sessions_reset_again": prog.resets,
            "injected_dropped_writes": [list(a) for a in dropper.dropped] if dropper else [],
        }

    def cleanup_checkpoints(self, ctx: LiveContext) -> None:
        for dev, prog in self.progress.items():
            if prog.checkpoint:
                try:
                    self.step(sonic_apply.delete_checkpoint(ctx.switches[dev], prog.checkpoint))
                except NetOps360Error as exc:
                    self.rec.limitation(f"{dev}: checkpoint cleanup failed: {exc}")
        removed = prune_backups(
            self.settings.backups, self.settings.backup_retention, protect={self.plan.plan_id}
        )
        if removed:
            self.rec.set("backups_pruned", removed)
