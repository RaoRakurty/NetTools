"""Change workflow CLI (Slice D): plan, diff, approve, execute, jobs, snapshot, validate,
worker, recovery.

Exit codes: 0 ok, 1 failed/rolled back, 2 usage, 4 fail-closed (stale, unauthorized,
refused approval, tampered plan, lock unavailable), 5 RECOVERY_REQUIRED.
"""

from __future__ import annotations

import json
import re
import signal
import threading
import time
from pathlib import Path
from typing import Annotated, Any

import typer

from netops360.cli.lab import EXIT_LAB, _err, _load, _require_running
from netops360.config import Settings, load_settings
from netops360.deployment.faults import parse_faults
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder
from netops360.jobs.states import EXIT_FOR_STATE, JobState
from netops360.jobs.store import (
    ApprovalError,
    ApprovalExpiredError,
    JobStore,
    NotFoundError,
    ReplayError,
    StoreError,
    TamperError,
)
from netops360.jobs.worker import Worker
from netops360.lab.lifecycle import Lab, clab_runner
from netops360.lab.session import make_clients, new_recorder
from netops360.planning.builder import PlanningError, build_plan, resolve_targets
from netops360.planning.models import ChangePlan
from netops360.validation.change import compare, fabric_snapshot
from netops360.validation.live import LiveContext
from netops360.validation.suite import run_validation

EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_RECOVERY = 5

change_app = typer.Typer(no_args_is_help=True, help="Plans (list/show/verify).")
jobs_app = typer.Typer(no_args_is_help=True, help="Durable jobs.")
worker_app = typer.Typer(no_args_is_help=True, help="The change worker.")
snapshot_app = typer.Typer(no_args_is_help=True, help="Fabric state snapshots (read-only).")
recovery_app = typer.Typer(no_args_is_help=True, help="RECOVERY_REQUIRED handling.")
locks_app = typer.Typer(no_args_is_help=True, help="Per-device change locks (read-only view).")

ProfileOpt = Annotated[str | None, typer.Option("--profile", help="config/profiles/<name>.yml")]
ActorOpt = Annotated[
    str | None,
    typer.Option(
        "--actor",
        help="Must equal your OS account (the CLI identity is the OS user; F3). Use the "
        "API with a personal token to act as another identity.",
    ),
]
EnvOpt = Annotated[str, typer.Option("--env")]
_ACTOR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._@-]{0,63}$")
_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def settings_for(profile: str | None) -> Settings:
    try:
        return load_settings(Path.cwd(), profile)
    except NetOps360Error as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_USAGE) from None


def store_for(settings: Settings) -> JobStore:
    return JobStore(settings.db).init()


def os_user() -> str:
    """The OS account running the CLI, from the real uid (not $USER/$LOGNAME)."""
    import os  # noqa: PLC0415
    import pwd  # noqa: PLC0415

    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return f"uid{os.getuid()}"


def actor_of(actor: str | None) -> str:
    """CLI identity = the OS account (F3). ``--actor`` / ``$NETOPS360_ACTOR`` may only
    restate it: a self-asserted identity would defeat separation of duties (ADR-0012).
    The CLI opens the job DB directly, so it is a trusted-admin path (threat model)."""
    import os  # noqa: PLC0415

    name = os_user()
    claimed = actor or os.environ.get("NETOPS360_ACTOR")
    if claimed and claimed != name:
        _err(
            f"--actor/NETOPS360_ACTOR {claimed!r} differs from your OS account {name!r}: the "
            "CLI acts as the OS user; use the API with a personal token for other identities"
        )
        raise typer.Exit(EXIT_USAGE)
    if _ACTOR_RE.fullmatch(name) is None:
        _err(f"invalid actor {name!r}")
        raise typer.Exit(EXIT_USAGE)
    return name


def check_id(value: str, what: str) -> str:
    if _ID_RE.fullmatch(value) is None:
        _err(f"invalid {what} {value!r} (32 hex characters)")
        raise typer.Exit(EXIT_USAGE)
    return value


def _store_error(exc: StoreError) -> typer.Exit:
    kind = type(exc).__name__
    _err(f"REFUSED ({kind}): {exc}")
    if isinstance(exc, NotFoundError):
        return typer.Exit(EXIT_USAGE)
    return typer.Exit(EXIT_LAB)


def summarize_plan(plan: ChangePlan) -> list[str]:
    lines = [
        f"plan {plan.plan_id}",
        f"  digest     {plan.digest}",
        f"  creator    {plan.creator}  created {plan.created_at}  expires {plan.expires_at}",
        f"  git        {plan.git_sha[:12]} dirty={plan.git_dirty}",
        f"  intent     {plan.intent_sha256[:16]}  manifest {plan.generated_manifest_sha256[:16]}",
        f"  targets    {', '.join(plan.targets)}",
        f"  snapshot   {plan.current_state_snapshot_digest}",
        f"  diff       {plan.diff_digest}  changed: {plan.changed_devices or 'none'}",
        f"  prechecks  {plan.precheck_result_digest}  "
        f"{sum(p.passed for p in plan.prechecks)}/{len(plan.prechecks)} passed",
        f"  risk       {plan.risk}  approval: {plan.approval_requirement}",
        "  stages     " + " | ".join(f"{s.name}:{','.join(s.devices)}" for s in plan.stages),
        f"  operations {len(plan.operations)} ({len(plan.write_operations)} writes)",
    ]
    for op in plan.operations:
        extra = ""
        if op.kind == "bgp-session-reset":
            extra = f" peer {op.detail['peer_device']} {op.detail['peer_ip']}"
        elif op.kind in ("gcu-apply", "frr-apply"):
            extra = f" {op.detail}"
        lines.append(f"    {op.seq:>3} {op.stage:<8} {op.device or '(fabric)':<7} {op.kind}{extra}")
    failed = [f"{p.device}:{p.check}" for p in plan.prechecks if not p.passed]
    if failed:
        lines.append(f"  FAILED PRECHECKS: {failed}")
    return lines


# ---------------------------------------------------------------------------- plan


def plan_cmd(  # noqa: PLR0917 (typer options)
    env: EnvOpt = "full",
    target: Annotated[
        str, typer.Option("--target", help="'all' or comma-separated switches")
    ] = "all",
    expiry: Annotated[int | None, typer.Option("--expiry", help="Plan lifetime (s)")] = None,
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Build an immutable ChangePlan from intent + live state (reads only) and persist it."""
    settings = settings_for(profile)
    who = actor_of(actor)
    gen = _load(Path("intent"), Path("artifacts/generated"), env)
    _require_running(Lab(Path.cwd(), env, clab_runner), gen)
    store = store_for(settings)
    try:
        targets = resolve_targets(gen, target)
    except PlanningError as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    rec = new_recorder(gen, settings.evidence, "plan")
    switches, _ = make_clients(gen, rec)
    details: dict[str, Any] = {}
    try:
        plan = build_plan(
            gen,
            switches,
            targets,
            who,
            clock=store.clock,
            expiry_s=expiry or settings.plan_expiry_s,
            leaf_batch_size=settings.leaf_batch_size,
            recovery_holds=store.recovery_holds(),
            repo=settings.repo,
            precheck_details=details,
        )
        job = store.save_plan(plan)
    except NetOps360Error as exc:
        rec.result("plan", False, error=str(exc))
        rec.finalize("failed")
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    rec.set("plan", {"plan_id": plan.plan_id, "digest": plan.digest, "job_id": job.job_id})
    rec.snapshot("plan", "fabric", "plan.json", plan.model_dump(mode="json"))
    rec.snapshot("plan", "fabric", "prechecks.json", details)
    for p in plan.prechecks:
        rec.result(f"precheck:{p.check}", p.passed, p.device)
    path = rec.finalize("passed" if plan.prechecks_passed else "failed")
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "plan": plan.model_dump(mode="json"),
                    "job_id": job.job_id,
                    "job_state": str(job.state),
                    "evidence": str(path),
                },
                indent=1,
            )
        )
        return
    for line in summarize_plan(plan):
        typer.echo(line)
    typer.echo(f"job {job.job_id} state {job.state}")
    typer.echo(f"evidence bundle: {path}")


def diff_cmd(
    plan_id: Annotated[str, typer.Option("--plan", help="Plan id")],
    profile: ProfileOpt = None,
) -> None:
    """Show a persisted plan's diff (the plan digest is re-verified first)."""
    store = store_for(settings_for(profile))
    try:
        plan = store.get_plan(check_id(plan_id, "plan id"))
    except StoreError as exc:
        raise _store_error(exc) from None
    typer.echo(f"plan {plan.plan_id} digest {plan.digest} (verified) diff {plan.diff_digest}")
    for dev, d in sorted(plan.diff.items()):
        if d.empty:
            typer.echo(f"--- {dev}: no changes")
            continue
        typer.echo(f"--- {dev}")
        for op in d.config_db_patch:
            typer.echo(f"  CONFIG_DB {json.dumps(op, sort_keys=True)}")
        for line in d.frr_delta:
            typer.echo(f"  FRR       {line}")


@change_app.command("show")
def plan_show(plan_id: str, profile: ProfileOpt = None) -> None:
    """Show a persisted plan (digest verified on read)."""
    store = store_for(settings_for(profile))
    try:
        plan = store.get_plan(check_id(plan_id, "plan id"))
        job = store.job_for_plan(plan.plan_id)
    except StoreError as exc:
        raise _store_error(exc) from None
    for line in summarize_plan(plan):
        typer.echo(line)
    typer.echo(f"job {job.job_id} state {job.state}")
    for a in store.approvals_for(plan.plan_id):
        typer.echo(
            f"approval {a.approval_id} by {a.approver} at {a.approved_at} expires "
            f"{a.expires_at} self={a.self_approved} consumed={a.consumed_at}"
        )


@change_app.command("verify")
def plan_verify(plan_id: str, profile: ProfileOpt = None) -> None:
    """Recompute the plan digest from the stored body (exit 4 if tampered)."""
    store = store_for(settings_for(profile))
    try:
        plan = store.get_plan(check_id(plan_id, "plan id"))
    except TamperError as exc:
        _err(f"TAMPERED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    except StoreError as exc:
        raise _store_error(exc) from None
    typer.echo(f"plan {plan.plan_id} digest {plan.digest} verified OK")


@change_app.command("list")
def plan_list(
    profile: ProfileOpt = None,
    limit: Annotated[int, typer.Option("--limit", help="Newest N plans")] = 20,
) -> None:
    """List the newest plans: id, created, creator, job state, job id (read-only)."""
    store = store_for(settings_for(profile))
    for r in store.list_plans(limit):
        typer.echo(
            f"{r['plan_id']}  {r['created_at']}  {r['creator']:<10} {r['state']:<18} "
            f"job {r['job_id']}"
        )


def approve_cmd(  # noqa: PLR0917 (typer options)
    plan_id: str,
    digest: Annotated[str, typer.Option("--digest", help="Plan digest you reviewed (binding)")],
    reason: Annotated[str, typer.Option("--reason")] = "",
    ttl: Annotated[int | None, typer.Option("--ttl", help="Approval lifetime (s)")] = None,
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Approve exactly one plan digest (single use, expiring). Self-approval follows the
    policy the API/worker pinned in the job DB from their profile, not --profile."""
    settings = settings_for(profile)
    store = store_for(settings)
    try:
        a = store.approve(
            check_id(plan_id, "plan id"),
            digest,
            actor_of(actor),
            reason=reason,
            ttl_s=ttl or settings.approval_ttl_s,
        )
    except StoreError as exc:
        raise _store_error(exc) from None
    flag = "  [AUDIT FLAG: SELF-APPROVAL]" if a.self_approved else ""
    typer.echo(
        f"approval {a.approval_id} for plan {a.plan_id} digest {a.plan_digest} by "
        f"{a.approver}; expires {a.expires_at}{flag}"
    )


def _wait(store: JobStore, job_id: str, timeout: float, quiet: bool = False) -> JobState:
    deadline = time.monotonic() + timeout
    last = None
    while True:
        job = store.get_job(job_id)
        if job.state != last and not quiet:
            typer.echo(f"job {job_id[:8]} {job.state}")
            last = job.state
        if job.terminal:
            return job.state
        if time.monotonic() > deadline:
            _err(f"timed out waiting for job {job_id} (state {job.state}); it keeps running")
            raise typer.Exit(EXIT_FAILED)
        time.sleep(2)


def execute_cmd(  # noqa: PLR0917 (typer options)
    plan_id: str,
    idempotency_key: Annotated[str | None, typer.Option("--idempotency-key")] = None,
    inject_fault: Annotated[
        list[str] | None,
        typer.Option(
            "--inject-fault", help="Authorized test hook (worker needs NETOPS360_ALLOW_FAULTS=1)"
        ),
    ] = None,
    approval_id: Annotated[str | None, typer.Option("--approval")] = None,
    wait: Annotated[bool, typer.Option("--wait/--no-wait")] = False,
    timeout: Annotated[float, typer.Option("--timeout")] = 3600,
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Queue the approved plan for the worker (consumes the approval). Never writes itself."""
    settings = settings_for(profile)
    store = store_for(settings)
    faults = list(inject_fault or [])
    try:
        parse_faults(faults)
    except ValueError as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    try:
        job = store.request_execute(
            check_id(plan_id, "plan id"),
            actor_of(actor),
            idempotency_key=idempotency_key,
            approval_id=approval_id,
            options={"faults": faults} if faults else {},
        )
    except (ApprovalError, ApprovalExpiredError, ReplayError, StoreError) as exc:
        raise _store_error(exc) from None
    typer.echo(f"queued job {job.job_id} (state {job.state}); the worker executes it")
    if wait:
        state = _wait(store, job.job_id, timeout)
        _print_job(store, job.job_id)
        raise typer.Exit(EXIT_FOR_STATE.get(state, EXIT_FAILED))


# ---------------------------------------------------------------------------- jobs


def _print_job(store: JobStore, job_id: str, verbose: bool = False) -> None:
    job = store.get_job(job_id)
    typer.echo(f"job {job.job_id} kind={job.kind} state={job.state} plan={job.plan_id}")
    typer.echo(
        f"  executed_by={job.executed_by} approval={job.approval_id} "
        f"write_phase={job.write_phase} last_safe_step={job.last_safe_step}"
    )
    typer.echo("  transitions:")
    for t in store.transitions(job_id):
        typer.echo(
            f"    {t['at']}  {t['from_state'] or '-':<17} -> {t['to_state']:<17} "
            f"{t['actor']}: {t['reason'][:110]}"
        )
    if verbose:
        typer.echo("  steps:")
        for s in store.steps(job_id):
            typer.echo(f"    {s['at']}  {s['device']:<7} {s['step']:<40} {s['status']}")
    if job.result:
        res = {k: v for k, v in job.result.items() if k not in ("revalidation",)}
        typer.echo(f"  result: {json.dumps(res, sort_keys=True, default=str)[:1500]}")
    if job.evidence_path:
        typer.echo(f"  evidence bundle: {job.evidence_path}")
    if job.recovery_resolved_at:
        r = job.recovery_resolution or {}
        typer.echo(
            f"  recovery resolved {job.recovery_resolved_at} by {job.recovery_resolved_by} "
            f"({r.get('mode', '?')}): {r.get('note', '')}"
        )
        if r.get("mode") == "forced":
            typer.echo(
                f"    [AUDIT FLAG: FORCED_RECOVERY_RESOLUTION] reason: {r.get('reason')}; "
                f"failed checks: {r.get('failed_checks')}"
            )


@jobs_app.command("show")
def jobs_show(
    job_id: str,
    verbose: Annotated[bool, typer.Option("--steps")] = False,
    profile: ProfileOpt = None,
) -> None:
    """Show a job, its append-only transition history and result."""
    store = store_for(settings_for(profile))
    try:
        _print_job(store, check_id(job_id, "job id"), verbose)
    except StoreError as exc:
        raise _store_error(exc) from None


@jobs_app.command("list")
def jobs_list(
    profile: ProfileOpt = None,
    limit: Annotated[int, typer.Option("--limit", help="Newest N jobs")] = 20,
) -> None:
    """List the newest jobs: id, created, state, plan (read-only)."""
    store = store_for(settings_for(profile))
    for j in store.list_jobs(limit):
        mark = "  (recovery resolved)" if j.recovery_resolved_at else ""
        typer.echo(f"{j.job_id}  {j.created_at}  {j.state:<18} plan {j.plan_id}{mark}")


@jobs_app.command("wait")
def jobs_wait(job_id: str, timeout: float = 3600, profile: ProfileOpt = None) -> None:
    """Wait for a job to reach a terminal state; exit code mirrors the state."""
    store = store_for(settings_for(profile))
    state = _wait(store, check_id(job_id, "job id"), timeout)
    raise typer.Exit(EXIT_FOR_STATE.get(state, EXIT_FAILED))


@jobs_app.command("cancel")
def jobs_cancel(job_id: str, actor: ActorOpt = None, profile: ProfileOpt = None) -> None:
    """Cooperative cancel: immediate before execution, else between operations."""
    store = store_for(settings_for(profile))
    try:
        job = store.request_cancel(check_id(job_id, "job id"), actor_of(actor))
    except StoreError as exc:
        raise _store_error(exc) from None
    typer.echo(f"cancel requested for job {job.job_id} (state now {job.state})")


@locks_app.command("list")
def locks_list(
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
    profile: ProfileOpt = None,
) -> None:
    """List device lock rows: device, holder job (state), fencing token, expiry, status
    (held | expired | recovery-hold). Read-only; there is no force-unlock."""
    rows = store_for(settings_for(profile)).lock_view()
    if as_json:
        typer.echo(json.dumps(rows, indent=1, sort_keys=True))
        return
    if not rows:
        typer.echo("no device locks")
        return
    typer.echo(
        f"{'DEVICE':<8} {'STATUS':<14} {'TOKEN':>6}  {'HOLDER JOB':<32} {'HOLDER STATE':<18} "
        "EXPIRES"
    )
    for r in rows:
        typer.echo(
            f"{r['device']:<8} {r['status']:<14} {r['fencing_token']:>6}  {r['holder_job_id']:<32} "
            f"{r['holder_state'] or '?':<18} {r['expires_at'] or 'never (netops recovery resolve)'}"
        )


def _recovery_checks(
    settings: Settings, environment: str, devices: list[str]
) -> tuple[list[Any], str | None]:
    """Read-only device validation for ``recovery resolve`` (own evidence bundle)."""
    from netops360.deployment.recovery import device_recovery_checks  # noqa: PLC0415

    try:
        gen = _load(Path("intent"), Path("artifacts/generated"), environment)
        _require_running(Lab(Path.cwd(), environment, clab_runner), gen)
    except typer.Exit:
        raise NetOps360Error(
            f"environment {environment}: generated artifacts unavailable or lab not running"
        ) from None
    rec = new_recorder(gen, settings.evidence, "recovery-validate")
    rec.set("targets", devices)
    switches, _ = make_clients(gen, rec)
    results = device_recovery_checks(gen, switches, devices)
    for r in results:
        rec.result(r.name, r.passed, r.device, **r.detail)
        typer.echo(f"[{'PASS' if r.passed else 'FAIL'}] {r.name:<22} {r.device}")
    ok = bool(results) and all(r.passed for r in results)
    path = str(rec.finalize("passed" if ok else "failed"))
    typer.echo(f"evidence bundle: {path}")
    return results, path


@recovery_app.command("resolve")
def recovery_resolve(  # noqa: PLR0917 (typer options)
    job_id: str,
    note: Annotated[str, typer.Option("--note", help="What was done to recover")],
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Resolve although device validation failed or could not run "
            "(requires --reason; audit-flagged FORCED_RECOVERY_RESOLUTION)",
        ),
    ] = False,
    reason: Annotated[
        str | None, typer.Option("--reason", help="Why forcing is justified (with --force)")
    ] = None,
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Resolve a RECOVERY_REQUIRED job: run the read-only validation of its devices
    (running == intended managed CONFIG_DB + owned FRR, BGP, services); release its
    device locks only if every check passes, or with --force --reason. The job stays
    RECOVERY_REQUIRED (terminal) with a resolution record. Exit 4 when refused."""
    from netops360.deployment.recovery import RecoveryRefusedError, resolve  # noqa: PLC0415

    settings = settings_for(profile)
    store = store_for(settings)
    who = actor_of(actor)
    if force and not (reason or "").strip():
        _err('--force requires --reason "..."')
        raise typer.Exit(EXIT_USAGE)
    if not note.strip():
        _err("--note must not be empty")
        raise typer.Exit(EXIT_USAGE)
    try:
        job = store.get_job(check_id(job_id, "job id"))
    except StoreError as exc:
        raise _store_error(exc) from None
    if job.state is not JobState.RECOVERY_REQUIRED:
        _err(f"job {job_id} is {job.state}, not RECOVERY_REQUIRED")
        raise typer.Exit(EXIT_USAGE)
    if job.recovery_resolved_at is not None:
        _err(f"job {job_id} already resolved at {job.recovery_resolved_at}")
        raise typer.Exit(EXIT_USAGE)

    def run_checks(devices: list[str]) -> tuple[list[Any], str | None]:
        typer.echo(f"validating {devices} (read-only) before releasing the hold")
        return _recovery_checks(settings, job.environment, devices)

    try:
        res = resolve(store, job_id, who, note, run_checks=run_checks, force=force, reason=reason)
    except RecoveryRefusedError as exc:
        _err(f"REFUSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    except typer.Exit:
        raise
    except StoreError as exc:
        raise _store_error(exc) from None
    if res.mode == "forced":
        typer.echo(
            f"[AUDIT FLAG: FORCED_RECOVERY_RESOLUTION] failed checks "
            f"{res.record['failed_checks'] or res.record['validation_error']}; reason: {reason}"
        )
    typer.echo(
        f"recovery resolved ({res.mode}) for job {job_id}; released {res.released}; "
        "job stays RECOVERY_REQUIRED (annotated); re-plan to converge"
    )


# ---------------------------------------------------------------------------- worker


@worker_app.command("run")
def worker_run(
    once: Annotated[
        bool, typer.Option("--once", help="Process at most one job, then exit")
    ] = False,
    poll: Annotated[float, typer.Option("--poll")] = 2.0,
    pidfile: Annotated[Path | None, typer.Option("--pidfile")] = None,
    profile: ProfileOpt = None,
) -> None:
    """Run the change worker (the only process that executes change jobs)."""
    import os  # noqa: PLC0415

    settings = settings_for(profile)
    store = store_for(settings)
    # F3: server-side processes pin the approval policy from their profile.
    if store.pin_self_approval_policy(
        settings.allow_self_approval, "netops-worker", f"worker profile {settings.profile}"
    ):
        typer.echo(f"self-approval policy pinned: allowed={settings.allow_self_approval}")
    worker = Worker(store, settings, echo=typer.echo, poll_s=poll)
    stop = threading.Event()

    def _term(signum: int, _frame: object) -> None:
        typer.echo(f"signal {signum}: stopping after the current job")
        stop.set()

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    if pidfile is not None:
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        pidfile.write_text(f"{os.getpid()}\n")
    try:
        if once:
            store.register_worker(worker.worker_id)
            worker.run_once()
            store.worker_heartbeat(worker.worker_id, stopped=True)
        else:
            worker.run_forever(stop)
    finally:
        if pidfile is not None and pidfile.is_file():
            pidfile.unlink()


# ---------------------------------------------------------------------------- snapshot / validate


def _snap_dir(settings: Settings) -> Path:
    d = settings.db.parent / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


@snapshot_app.command("create")
def snapshot_create(env: EnvOpt = "full", profile: ProfileOpt = None) -> None:
    """Capture a read-only fabric snapshot (BGP, routes, interfaces, services, config
    digests, reachability, exporter health) for later 'validate --suite change'."""
    settings = settings_for(profile)
    gen = _load(Path("intent"), Path("artifacts/generated"), env)
    _require_running(Lab(Path.cwd(), env, clab_runner), gen)
    rec = new_recorder(gen, settings.evidence, "snapshot")
    switches, hosts = make_clients(gen, rec)
    snap = fabric_snapshot(LiveContext(gen, switches, hosts, rec), settings.telemetry_exporter_url)
    snap["environment"] = env
    snap["taken_utc"] = rec.meta["started_utc"]
    rec.snapshot("snapshot", "fabric", "fabric_state.json", snap)
    path = rec.finalize("passed")
    target = _snap_dir(settings) / f"{rec.run_id}.json"
    target.write_text(json.dumps(snap, sort_keys=True, indent=1))
    typer.echo(f"snapshot {rec.run_id} -> {target}")
    typer.echo(f"evidence bundle: {path}")


def validate_cmd(
    suite: Annotated[str, typer.Option("--suite", help="full | change")] = "full",
    env: EnvOpt = "full",
    before: Annotated[
        str | None, typer.Option("--before", help="Snapshot id (change suite)")
    ] = None,
    plan_id: Annotated[
        str | None, typer.Option("--plan", help="Plan whose changes are allowed")
    ] = None,
    profile: ProfileOpt = None,
) -> None:
    """Non-disruptive validation. 'change' compares the fabric with a prior snapshot."""
    settings = settings_for(profile)
    if suite not in ("full", "change"):
        _err("suite must be 'full' or 'change'")
        raise typer.Exit(EXIT_USAGE)
    gen = _load(Path("intent"), Path("artifacts/generated"), env)
    _require_running(Lab(Path.cwd(), env, clab_runner), gen)
    before_snap: dict[str, Any] | None = None
    allowed: set[str] = set()
    hold: set[str] = set()
    if suite == "change":
        snaps = sorted(_snap_dir(settings).glob("*.json"), key=lambda p: p.stat().st_mtime)
        if before is not None:
            if re.fullmatch(r"[0-9a-f]{12}", before) is None:
                _err("invalid snapshot id")
                raise typer.Exit(EXIT_USAGE)
            snaps = [_snap_dir(settings) / f"{before}.json"]
        if not snaps or not snaps[-1].is_file():
            _err("no snapshot found: run 'netops snapshot create' before the change")
            raise typer.Exit(EXIT_LAB)
        before_snap = json.loads(snaps[-1].read_text())
        typer.echo(f"comparing with snapshot {snaps[-1].stem} taken {before_snap.get('taken_utc')}")
        if plan_id is not None:
            plan = store_for(settings).get_plan(check_id(plan_id, "plan id"))
            allowed = set(plan.changed_devices)
            hold = {o.device for o in plan.operations if o.kind == "bgp-session-reset"} | {
                str(o.detail["peer_device"])
                for o in plan.operations
                if o.kind == "bgp-session-reset"
            }

    def body(rec: EvidenceRecorder) -> bool:
        switches, hosts = make_clients(gen, rec)
        ctx = LiveContext(gen, switches, hosts, rec)
        ok = run_validation(ctx, echo=typer.echo, bypass=False)
        if before_snap is not None:
            after = fabric_snapshot(ctx, settings.telemetry_exporter_url)
            rec.snapshot("post", "fabric", "fabric_state.json", after)
            for r in compare(before_snap, after, config_may_change=allowed, hold_may_change=hold):
                ctx.record(r)
                typer.echo(f"[{'PASS' if r.passed else 'FAIL'}] {r.name:<32} {r.device}")
                ok &= r.passed
        return ok

    from netops360.cli.lab import _recorded_run  # noqa: PLC0415

    _recorded_run(gen, settings.evidence, f"validate-{suite}", body)
