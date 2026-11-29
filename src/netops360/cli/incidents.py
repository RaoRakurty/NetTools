"""``netops incidents|remediation|maintenance`` (Slice G).

Same store as the API and the worker. ``remediation plan`` diagnoses (reads only)
and persists an immutable remediation plan; ``approve`` binds an approval to its
digest; ``execute`` only queues the job (the worker executes it). Exit codes as in
``netops`` (4 = refused / fail closed, 5 = RECOVERY_REQUIRED).
"""

from __future__ import annotations

import json
from typing import Annotated, Any

import typer

from netops360.cli.change import (
    EXIT_FAILED,
    EXIT_USAGE,
    ActorOpt,
    ProfileOpt,
    _print_job,
    _store_error,
    _wait,
    actor_of,
    check_id,
    settings_for,
    store_for,
    summarize_plan,
)
from netops360.cli.lab import EXIT_LAB, _err
from netops360.config import Settings
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder
from netops360.incidents.service import IncidentService
from netops360.incidents.store import IncidentConflictError, IncidentStore
from netops360.jobs.states import EXIT_FOR_STATE
from netops360.jobs.store import JobStore, StoreError
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.sonic.client import SonicClient
from netops360.transports.base import RecordingTransport
from netops360.transports.docker_exec import DockerExecTransport

incidents_app = typer.Typer(no_args_is_help=True, help="Incidents (Slice G).")
remediation_app = typer.Typer(no_args_is_help=True, help="Remediation plans (Slice G).")
maintenance_app = typer.Typer(no_args_is_help=True, help="Maintenance windows (Slice G).")


def _service(settings: Settings, store: JobStore) -> IncidentService:
    repo = settings.repo

    def loader(env: str) -> GeneratedEnv:
        return load_generated(repo / "intent", repo / "artifacts" / "generated", env)

    def switches(gen: GeneratedEnv, rec: EvidenceRecorder | None) -> dict[str, SonicClient]:
        out = {}
        for d in gen.switches():
            t = DockerExecTransport(gen.env, d.name)
            out[d.name] = SonicClient(RecordingTransport(t, rec.record_command) if rec else t)
        return out

    return IncidentService(store, settings, gen_loader=loader, switch_factory=switches)


def _row(inc: dict[str, Any]) -> str:
    return (
        f"{inc['incident_id']}  {inc['created_at']}  {inc['state']:<20} "
        f"{inc['correlation_key']:<24} cause={inc.get('cause') or '-':<17} "
        f"alerts {inc.get('alerts_firing', '?')}/{inc.get('alerts_total', '?')} firing"
    )


@incidents_app.command("list")
def incidents_list(
    state: Annotated[str | None, typer.Option("--state", help="state or 'active'")] = None,
    limit: int = 20,
    profile: ProfileOpt = None,
) -> None:
    """List incidents (newest first)."""
    inc = IncidentStore(store_for(settings_for(profile)))
    rows = inc.list_incidents(state, limit)
    if not rows:
        typer.echo("no incidents")
    for r in rows:
        typer.echo(_row(r))


@incidents_app.command("show")
def incidents_show(
    incident_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    profile: ProfileOpt = None,
) -> None:
    """Show one incident: alerts, append-only transitions/events, diagnoses, timings."""
    inc = IncidentStore(store_for(settings_for(profile)))
    try:
        d = inc.get(check_id(incident_id, "incident id"))
    except StoreError as exc:
        raise _store_error(exc) from None
    if as_json:
        typer.echo(json.dumps(d, indent=1, sort_keys=True, default=str))
        return
    typer.echo(
        f"incident {d['incident_id']} [{d['state']}] {d['title']} ({d['correlation_key']}, "
        f"env {d['environment']})"
    )
    typer.echo(f"  devices {d['devices']}  cause {d['cause']}  action {d['remediation_action']}")
    typer.echo(f"  plan {d['plan_id']}  job {d['job_id']}")
    if d.get("acked_at"):
        typer.echo(f"  acknowledged by {d['acked_by']} at {d['acked_at']}")
    typer.echo(f"  timings {d['timings']}")
    typer.echo("  alerts:")
    for a in d["alerts"]:
        lbl = {k: v for k, v in a["labels"].items() if k not in ("alertname", "severity", "lab")}
        typer.echo(
            f"    {a['status']:<8} {a['alertname']:<30} startsAt {a['starts_at']} "
            f"resolved {a['resolved_at'] or '-'} {lbl}"
        )
    typer.echo("  transitions:")
    for t in d["transitions"]:
        typer.echo(
            f"    {t['at']}  {t['from_state'] or '-':<20} -> {t['to_state']:<20} "
            f"{t['actor']}: {t['reason'][:120]}"
        )
    typer.echo("  diagnoses:")
    for g in d["diagnoses"]:
        typer.echo(
            f"    {g['at']}  {g['cause']:<17} action={g['action']} target={g['target_device']}: "
            f"{g['summary'][:140]}"
        )
        typer.echo(f"      evidence bundle: {g['evidence_path']}")
    if d["evidence"]:
        typer.echo(f"  closure evidence: {json.dumps(d['evidence'], sort_keys=True)}")


@incidents_app.command("ack")
def incidents_ack(
    incident_id: str,
    note: Annotated[str, typer.Option("--note", help="Optional context")] = "",
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Acknowledge an incident (a human owns it). Not a state change; audited."""
    inc = IncidentStore(store_for(settings_for(profile)))
    try:
        r = inc.acknowledge(check_id(incident_id, "incident id"), actor_of(actor), note)
    except IncidentConflictError as exc:
        _err(f"REFUSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    except StoreError as exc:
        raise _store_error(exc) from None
    pre = "already " if r["already"] else ""
    typer.echo(f"incident {incident_id} {pre}acknowledged by {r['acked_by']} at {r['acked_at']}")


@incidents_app.command("close")
def incidents_close(
    incident_id: str,
    reason: Annotated[str, typer.Option("--reason", help="Why it is closed by hand")],
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Close an incident by hand: only from RESOLVED or ESCALATED (exit 4 otherwise).
    Audited (MANUAL_INCIDENT_CLOSE). It does not silence alerts in Alertmanager."""
    inc = IncidentStore(store_for(settings_for(profile)))
    iid = check_id(incident_id, "incident id")
    if not reason.strip():
        _err("--reason must not be empty")
        raise typer.Exit(EXIT_USAGE)
    try:
        src = inc.close_manually(iid, actor_of(actor), reason)
    except IncidentConflictError as exc:
        _err(f"REFUSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    except StoreError as exc:
        raise _store_error(exc) from None
    firing = sum(a["status"] == "firing" for a in inc.get(iid)["alerts"])
    typer.echo(f"incident {iid} {src} -> CLOSED (manual close, audited)")
    if firing:
        typer.echo(
            f"WARNING: {firing} member alert(s) still firing; a new alert episode will open a "
            "new incident"
        )


@incidents_app.command("diagnose")
def incidents_diagnose(
    incident_id: str, actor: ActorOpt = None, profile: ProfileOpt = None
) -> None:
    """Read-only diagnosis (classifies the cause; refused causes escalate)."""
    settings = settings_for(profile)
    svc = _service(settings, store_for(settings))
    try:
        diag, did, path = svc.diagnose(check_id(incident_id, "incident id"), actor_of(actor))
    except (StoreError, NetOps360Error) as exc:
        _err(f"REFUSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    typer.echo(f"diagnosis {did}: {diag.cause} action={diag.action} target={diag.target_device}")
    typer.echo(f"  {diag.summary}")
    if diag.refusal:
        typer.echo(f"  refused: {diag.refusal} (incident ESCALATED)")
    typer.echo(f"evidence bundle: {path}")


# ---------------------------------------------------------------------------- remediation


@remediation_app.command("plan")
def remediation_plan(incident_id: str, actor: ActorOpt = None, profile: ProfileOpt = None) -> None:
    """Diagnose and, if allowlisted, persist an immutable remediation plan."""
    settings = settings_for(profile)
    svc = _service(settings, store_for(settings))
    try:
        p = svc.propose(check_id(incident_id, "incident id"), actor_of(actor))
    except (StoreError, NetOps360Error) as exc:
        _err(f"REFUSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    typer.echo(f"diagnosis: {p.diagnosis.get('cause')} - {p.diagnosis.get('summary')}")
    if p.refused is not None:
        _err(f"REMEDIATION REFUSED: {p.refused}; incident ESCALATED, no plan")
        typer.echo(f"evidence bundle: {p.evidence}")
        raise typer.Exit(EXIT_LAB)
    assert p.plan is not None and p.job is not None  # noqa: S101
    for line in summarize_plan(p.plan):
        typer.echo(line)
    typer.echo(f"remediation {json.dumps(p.plan.remediation, sort_keys=True)[:400]}")
    typer.echo(f"job {p.job.job_id} state {p.job.state}{' (existing)' if p.existing else ''}")
    if p.evidence:
        typer.echo(f"evidence bundle: {p.evidence}")


@remediation_app.command("approve")
def remediation_approve(
    plan_id: str,
    digest: Annotated[str, typer.Option("--digest", help="Plan digest you reviewed (binding)")],
    reason: Annotated[str, typer.Option("--reason")] = "",
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Approve one remediation plan digest (single use; self-approval per profile)."""
    settings = settings_for(profile)
    store = store_for(settings)
    inc = IncidentStore(store)
    try:
        plan = store.get_plan(check_id(plan_id, "plan id"))
        if not plan.is_remediation:
            _err(f"plan {plan_id} is not a remediation plan")
            raise typer.Exit(EXIT_USAGE)
        who = actor_of(actor)
        a = store.approve(
            plan_id,
            digest,
            who,
            reason=reason,
            ttl_s=settings.approval_ttl_s,
            allow_self_approval=settings.allow_self_approval,
        )
    except StoreError as exc:
        raise _store_error(exc) from None
    found = inc.by_plan(plan_id)
    if found is not None:
        inc.event(
            found["incident_id"],
            who,
            "remediation-approved",
            {"plan_id": plan_id, "approval_id": a.approval_id, "self_approved": a.self_approved},
        )
    flag = "  [AUDIT FLAG: SELF-APPROVAL]" if a.self_approved else ""
    typer.echo(f"approval {a.approval_id} for remediation plan {plan_id} by {who}{flag}")


@remediation_app.command("execute")
def remediation_execute(
    plan_id: str,
    wait: Annotated[bool, typer.Option("--wait/--no-wait")] = False,
    timeout: Annotated[float, typer.Option("--timeout")] = 1800,
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Queue the approved remediation job for the worker (consumes the approval)."""
    settings = settings_for(profile)
    store = store_for(settings)
    svc = _service(settings, store)
    try:
        plan = store.get_plan(check_id(plan_id, "plan id"))
        if not plan.is_remediation:
            _err(f"plan {plan_id} is not a remediation plan")
            raise typer.Exit(EXIT_USAGE)
        who = actor_of(actor)
        job = store.request_execute(plan_id, who)
    except StoreError as exc:
        raise _store_error(exc) from None
    found = svc.inc.by_plan(plan_id)
    if found is not None:
        svc.inc.event(found["incident_id"], who, "remediation-queued", {"job_id": job.job_id})
        svc.reconcile_one(found["incident_id"], who)
    typer.echo(f"queued remediation job {job.job_id}; the worker executes it")
    if wait:
        state = _wait(store, job.job_id, timeout)
        _print_job(store, job.job_id)
        if found is not None:
            svc.reconcile_one(found["incident_id"], who)
            typer.echo(
                f"incident {found['incident_id']} now {svc.inc.get(found['incident_id'])['state']}"
            )
        raise typer.Exit(EXIT_FOR_STATE.get(state, EXIT_FAILED))


# ---------------------------------------------------------------------------- maintenance


@maintenance_app.command("add")
def maintenance_add(
    devices: Annotated[str, typer.Option("--devices", help="comma-separated switches")],
    duration: Annotated[int, typer.Option("--duration", help="seconds")],
    reason: Annotated[str, typer.Option("--reason")],
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Declare a maintenance window (diagnosis then reports MAINTENANCE; no remediation)."""
    inc = IncidentStore(store_for(settings_for(profile)))
    names = [d.strip() for d in devices.split(",") if d.strip()]
    if not names or duration < 60:
        _err("need --devices and --duration >= 60")
        raise typer.Exit(EXIT_USAGE)
    w = inc.add_maintenance(names, duration, reason, actor_of(actor))
    typer.echo(f"maintenance {w['window_id']} {w['devices']} until {w['ends_at']}")


@maintenance_app.command("list")
def maintenance_list(profile: ProfileOpt = None) -> None:
    """List maintenance windows (newest first): devices, start -> end, active, ended."""
    for w in IncidentStore(store_for(settings_for(profile))).maintenance():
        typer.echo(
            f"{w['window_id']}  {w['devices']}  {w['starts_at']} -> {w['ends_at']}  "
            f"active={w['active']}  ended={w['ended_at']}  {w['reason']}"
        )


@maintenance_app.command("end")
def maintenance_end(window_id: str, actor: ActorOpt = None, profile: ProfileOpt = None) -> None:
    """End an open maintenance window now (audited; a window can be ended once)."""
    inc = IncidentStore(store_for(settings_for(profile)))
    try:
        inc.end_maintenance(check_id(window_id, "window id"), actor_of(actor))
    except StoreError as exc:
        raise _store_error(exc) from None
    typer.echo(f"maintenance {window_id} ended")


def register(app: typer.Typer) -> None:
    app.add_typer(incidents_app, name="incidents")
    app.add_typer(remediation_app, name="remediation")
    app.add_typer(maintenance_app, name="maintenance")
