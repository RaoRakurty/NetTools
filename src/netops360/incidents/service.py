"""Incident orchestration: ingest -> correlate -> diagnose -> propose -> (approve ->
execute via the Slice D worker) -> validate -> resolve/close, or escalate.

Alerts never execute configuration. A remediation is always an immutable
remediation ChangePlan in the shared job store; it needs an approval bound to its
digest and runs in the single worker/executor (fenced device locks, revalidation,
postconditions, rollback/RECOVERY_REQUIRED, evidence). The incident follows the
job: :func:`reconcile` maps job states onto incident states.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from netops360.clock import parse_iso
from netops360.config import Settings
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder
from netops360.incidents.correlate import Domain, domain_for
from netops360.incidents.diagnosis import (
    Diagnosis,
    IncidentContext,
    classify,
    involved_devices,
    observe,
)
from netops360.incidents.models import Cause, IncidentState
from netops360.incidents.store import IncidentConflictError, IncidentStore
from netops360.jobs.states import JobState
from netops360.jobs.store import Job, JobStore, NotFoundError, StoreError
from netops360.lab.generated import GeneratedEnv
from netops360.planning.builder import PlanningError
from netops360.planning.models import ChangePlan
from netops360.remediation.actions import LAB_SAFE_AUTO, RemediationRefusedError, check_allowed
from netops360.remediation.planner import PrecheckFn, build_remediation_plan
from netops360.remediation.prechecks import remediation_prechecks
from netops360.sonic.client import SonicClient

GenLoader = Callable[[str], GeneratedEnv]
SwitchFactory = Callable[[GeneratedEnv, EvidenceRecorder | None], dict[str, SonicClient]]
SYSTEM = "netops-incidents"
AUTO_APPROVER = "system-auto-remediation"

S = IncidentState
_TO_REMEDIATING = frozenset(
    {
        JobState.ACQUIRING_LOCKS,
        JobState.PRECHECKING,
        JobState.RUNNING,
        JobState.ROLLBACK_REQUIRED,
        JobState.ROLLING_BACK,
    }
)
_JOB_FAILED = frozenset(
    {
        JobState.FAILED,
        JobState.ROLLED_BACK,
        JobState.RECOVERY_REQUIRED,
        JobState.STALE,
        JobState.CANCELLED,
    }
)
# Incident path the job drives (each hop is a validated transition).
_PATH = (S.AWAITING_APPROVAL, S.REMEDIATING, S.VALIDATING, S.RESOLVED)


@dataclass
class Proposal:
    incident_id: str
    diagnosis: dict[str, Any]
    diagnosis_id: int | None
    plan: ChangePlan | None = None
    job: Job | None = None
    existing: bool = False
    refused: str | None = None
    evidence: str | None = None
    auto: dict[str, Any] = field(default_factory=dict)


def fallback_domain(labels: dict[str, str]) -> Domain:
    """Used when generated artifacts cannot be loaded (alerts are still recorded)."""
    dev = labels.get("device", "")
    key = f"device:{dev}" if dev else f"unknown:{labels.get('alertname', 'alert')}"
    return Domain(key, "device" if dev else "unknown", (dev,) if dev else (), None, key)


class IncidentService:
    def __init__(
        self,
        store: JobStore,
        settings: Settings,
        *,
        gen_loader: GenLoader,
        switch_factory: SwitchFactory,
        prechecks_fn: PrecheckFn = remediation_prechecks,
        git: Callable[..., dict[str, Any]] | None = None,
        echo: Callable[[str], None] = lambda m: None,
    ) -> None:
        self.jobs = store
        self.inc = IncidentStore(store)
        self.settings = settings
        self.gen_loader = gen_loader
        self.switch_factory = switch_factory
        self.prechecks_fn = prechecks_fn
        self.git = git
        self.echo = echo

    # ------------------------------------------------------------------ ingest

    def domain_fn(self, env: str) -> Callable[[dict[str, str]], Domain]:
        try:
            gen = self.gen_loader(env)
        except NetOps360Error:
            return fallback_domain
        return lambda labels: domain_for(gen, labels)

    # ------------------------------------------------------------------ reconcile

    def reconcile(self, actor: str = SYSTEM) -> list[tuple[str, str, str]]:
        return reconcile_all(self.jobs, self.inc, actor)

    def reconcile_one(self, iid: str, actor: str = SYSTEM) -> list[tuple[str, str, str]]:
        return reconcile_incident(self.jobs, self.inc, iid, actor)

    # ------------------------------------------------------------------ diagnose

    def diagnose(
        self,
        iid: str,
        actor: str,
        *,
        rec: EvidenceRecorder | None = None,
        switches: dict[str, SonicClient] | None = None,
    ) -> tuple[Diagnosis, int, str | None]:
        """Read-only. OPEN/ESCALATED -> DIAGNOSING; records an append-only diagnosis.
        Refused causes move the incident to ESCALATED (no plan)."""
        self.inc.claim_diagnosis(iid, actor, self.settings.diagnosis_lease_s)
        try:
            row = self.inc.get(iid)
            gen = self.gen_loader(row["environment"])
            firing = self.inc.firing_alerts(iid) or [
                {"alertname": a["alertname"], "labels": a["labels"]} for a in row["alerts"]
            ]
            ctx0 = IncidentContext(
                iid,
                row["domain_kind"],
                row["link"],
                tuple(row["devices"]),
                tuple(sorted({a["alertname"] for a in firing})),
            )
            devices = involved_devices(gen, ctx0)
            involved = set(devices) | set(row["devices"])
            maint = self.inc.maintenance_for(involved) + change_lock_windows(self.jobs, involved)
            ctx = IncidentContext(
                ctx0.incident_id,
                ctx0.domain_kind,
                ctx0.link,
                ctx0.devices,
                ctx0.alertnames,
                tuple(maint),
            )
            own_rec = rec is None
            recorder = rec or EvidenceRecorder(
                self.settings.evidence,
                environment=gen.env,
                operation="incident-diagnose",
                repo=self.settings.repo,
                clock=self.jobs.clock.now,
            )
            recorder.set("intent_sha256", gen.intent_sha256)
            recorder.set("generated_manifest_sha256", gen.manifest_sha256)
            recorder.set("targets", devices)
            sw = switches if switches is not None else self.switch_factory(gen, recorder)
            obs = observe(gen, sw, devices)
            diag = classify(gen, ctx, obs)
            recorder.set(
                "incident",
                {
                    "incident_id": iid,
                    "correlation_key": row["correlation_key"],
                    "alerts": firing,
                    "maintenance": maint,
                },
            )
            recorder.set("diagnosis", diag.as_dict())
            recorder.snapshot("diagnosis", "fabric", "observations.json", diag.evidence)
            recorder.result(
                "diagnosis-classified", True, "", cause=str(diag.cause), action=diag.action
            )
            path = str(recorder.finalize("passed")) if own_rec else None
        except Exception as exc:
            self.inc.transition(
                iid, S.ESCALATED, actor, f"diagnosis failed (fail closed): {type(exc).__name__}"
            )
            self.inc.event(iid, actor, "diagnosis-error", {"error": f"{type(exc).__name__}: {exc}"})
            raise
        did = self.inc.record_diagnosis(
            iid,
            actor,
            cause=str(diag.cause),
            action=diag.action,
            target_device=diag.target_device,
            summary=diag.summary,
            detail={**diag.as_dict(), "observations": diag.evidence.get("observations")},
            evidence_path=path,
        )
        try:
            check_allowed(diag.cause, diag.action, diag.refusal)
        except RemediationRefusedError as exc:
            self.inc.transition(
                iid,
                S.ESCALATED,
                actor,
                f"{diag.cause}: remediation refused ({exc.reason}); no plan created",
            )
        else:
            self.inc.release_diagnosis(iid)
        return diag, did, path

    # ------------------------------------------------------------------ propose

    def propose(self, iid: str, actor: str, *, request_key: str | None = None) -> Proposal:
        row = self.inc.get(iid)
        st = S(row["state"])
        if row["job_id"]:
            job = self.jobs.get_job(row["job_id"])
            if not job.terminal and st in (
                S.REMEDIATION_PROPOSED,
                S.AWAITING_APPROVAL,
                S.REMEDIATING,
                S.VALIDATING,
            ):
                return Proposal(
                    iid,
                    self.inc.latest_diagnosis(iid) or {},
                    None,
                    self.jobs.get_plan(str(job.plan_id)),
                    job,
                    existing=True,
                )
        if st in (S.RESOLVED, S.CLOSED, S.REMEDIATING, S.VALIDATING):
            raise IncidentConflictError(f"incident {iid} is {st}; no new remediation plan")
        gen = self.gen_loader(row["environment"])
        diag, did, dpath = self.diagnose(iid, actor)  # its own evidence bundle
        rec = EvidenceRecorder(
            self.settings.evidence,
            environment=gen.env,
            operation="remediation-plan",
            repo=self.settings.repo,
            clock=self.jobs.clock.now,
        )
        rec.set("diagnosis", {**diag.as_dict(), "diagnosis_id": did, "evidence": dpath})
        switches = self.switch_factory(gen, rec)
        try:
            check_allowed(diag.cause, diag.action, diag.refusal)
        except RemediationRefusedError as exc:
            rec.result("remediation-allowed", False, "", refusal=exc.reason)
            path = str(rec.finalize("refused"))
            self.inc.event(
                iid, actor, "remediation-refused", {"reason": exc.reason, "evidence": path}
            )
            return Proposal(iid, diag.as_dict(), did, refused=exc.reason, evidence=path)
        details: dict[str, Any] = {}
        kwargs: dict[str, Any] = {}
        if self.git is not None:
            kwargs["git"] = self.git
        try:
            plan = build_remediation_plan(
                gen,
                switches,
                diag,
                incident_id=iid,
                diagnosis_id=did,
                creator=actor,
                clock=self.jobs.clock,
                expiry_s=self.settings.plan_expiry_s,
                recovery_holds=self.jobs.recovery_holds(),
                repo=self.settings.repo,
                prechecks_fn=self.prechecks_fn,
                precheck_details=details,
                auto=self.settings.remediation_auto_execute,
                **kwargs,
            )
        except (PlanningError, NetOps360Error, ValueError) as exc:
            rec.result("remediation-plan", False, "", error=str(exc))
            path = str(rec.finalize("failed"))
            self.inc.transition(iid, S.ESCALATED, actor, f"plan could not be built: {exc}")
            return Proposal(iid, diag.as_dict(), did, refused=str(exc), evidence=path)
        job = self.jobs.save_plan(plan, request_key=request_key, kind="remediation")
        rec.set("plan", {"plan_id": plan.plan_id, "digest": plan.digest, "job_id": job.job_id})
        rec.snapshot("plan", "fabric", "plan.json", plan.model_dump(mode="json"))
        rec.snapshot("plan", "fabric", "prechecks.json", details)
        for p in plan.prechecks:
            rec.result(f"precheck:{p.check}", p.passed, p.device)
        path = str(rec.finalize("passed" if plan.prechecks_passed else "failed"))
        try:
            with self.jobs.tx() as c:
                self.inc._move(
                    c,
                    iid,
                    S.REMEDIATION_PROPOSED,
                    actor,
                    f"{plan.remediation and plan.remediation['action']} on {plan.targets} "
                    f"(plan {plan.plan_id}, digest {plan.digest[:16]})",
                    plan_id=plan.plan_id,
                    job_id=job.job_id,
                )
                self.inc._move(
                    c, iid, S.AWAITING_APPROVAL, actor, "approval bound to the plan digest required"
                )
                self.inc._event(
                    c,
                    iid,
                    actor,
                    "remediation-plan",
                    {
                        "plan_id": plan.plan_id,
                        "digest": plan.digest,
                        "job_id": job.job_id,
                        "action": (plan.remediation or {}).get("action"),
                        "prechecks_passed": plan.prechecks_passed,
                        "evidence": path,
                    },
                )
        except (IncidentConflictError, StoreError, ValueError):
            _cancel_pending(self.jobs, job.job_id, actor)
            raise
        prop = Proposal(iid, diag.as_dict(), did, plan, job, evidence=path)
        if (
            self.settings.remediation_auto_execute
            and plan.remediation is not None
            and plan.remediation["action"] in LAB_SAFE_AUTO
            and plan.prechecks_passed
        ):
            prop.auto = self._auto_execute(iid, plan)
        return prop

    def _auto_execute(self, iid: str, plan: ChangePlan) -> dict[str, Any]:
        """Default-off lab flag: SYSTEM approval (still bound to the digest, single use,
        audit-flagged AUTO_REMEDIATION), then queue the job for the worker."""
        appr = self.jobs.approve(
            plan.plan_id,
            plan.digest,
            AUTO_APPROVER,
            reason="AUTO_REMEDIATION: allowlisted lab-safe action (remediation_auto_execute)",
            ttl_s=self.settings.approval_ttl_s,
        )
        self.jobs.audit(
            AUTO_APPROVER,
            "remediation.auto-approve",
            plan.plan_id,
            "ok",
            {"audit_flag": "AUTO_REMEDIATION", "approval_id": appr.approval_id, "incident": iid},
        )
        job = self.jobs.request_execute(plan.plan_id, AUTO_APPROVER, approval_id=appr.approval_id)
        self.inc.event(
            iid,
            AUTO_APPROVER,
            "auto-remediation",
            {"approval_id": appr.approval_id, "job_id": job.job_id, "flag": "AUTO_REMEDIATION"},
        )
        self.reconcile_one(iid)
        return {"approval_id": appr.approval_id, "job_id": job.job_id}

    # ------------------------------------------------------------------ worker hook

    def auto_diagnose(self, actor: str = "netops-worker") -> list[str]:
        """Worker: diagnose OPEN incidents older than the settle time; propose a plan
        when allowlisted (never execute without an approval)."""
        done = []
        now = self.jobs.clock.now()
        for row in self.inc.active_rows():
            if row["state"] != S.OPEN:
                continue
            age = (now - parse_iso(row["created_at"])).total_seconds()
            if age < self.settings.incident_settle_s:
                continue
            iid = str(row["incident_id"])
            try:
                if self.settings.incident_auto_plan:
                    p = self.propose(iid, actor)
                    self.echo(
                        f"incident {iid[:8]}: {p.diagnosis.get('cause')} -> "
                        + (f"plan {p.plan.plan_id[:8]}" if p.plan else f"ESCALATED ({p.refused})")
                    )
                else:
                    d, _, _ = self.diagnose(iid, actor)
                    self.echo(f"incident {iid[:8]}: diagnosed {d.cause}")
            except (IncidentConflictError, NetOps360Error) as exc:
                self.echo(f"incident {iid[:8]}: diagnosis skipped/failed: {exc}")
                continue
            done.append(iid)
        return done


# --------------------------------------------------------------------------- reconcile


def reconcile_all(
    jobs: JobStore, inc: IncidentStore, actor: str = SYSTEM
) -> list[tuple[str, str, str]]:
    changes: list[tuple[str, str, str]] = []
    for row in inc.active_rows():
        try:
            changes += reconcile_incident(jobs, inc, str(row["incident_id"]), actor)
        except (IncidentConflictError, NotFoundError):
            continue
    return changes


def reconcile_incident(
    jobs: JobStore, inc: IncidentStore, iid: str, actor: str = SYSTEM
) -> list[tuple[str, str, str]]:
    """Follow the remediation job; close when every member alert has resolved.

    Concurrency: webhook deliveries, the worker and CLI/API calls reconcile the same
    incident concurrently. Every read that drives a decision (incident row, job
    state, member alert states) and every resulting transition happen inside ONE
    ``BEGIN IMMEDIATE`` transaction, so a reconciler always decides on the current
    state; a reconciler that lost the race finds the incident already in the target
    (or a later terminal) state and does nothing. Pending-job cancellation runs after
    commit (it opens its own transaction).
    """
    to_cancel: list[str] = []
    with jobs.tx() as c:
        changes = _reconcile_locked(jobs, inc, c, iid, actor, to_cancel)
    for job_id in to_cancel:
        _cancel_pending(jobs, job_id, actor)
    return changes


def _reconcile_locked(  # noqa: PLR0917
    jobs: JobStore,
    inc: IncidentStore,
    c: sqlite3.Connection,
    iid: str,
    actor: str,
    to_cancel: list[str],
) -> list[tuple[str, str, str]]:
    changes: list[tuple[str, str, str]] = []
    row = dict(inc._row(c, iid))
    st = S(row["state"])
    if st is S.CLOSED:
        return changes  # already terminal: idempotent no-op
    if row["job_id"] and st not in (S.ESCALATED, S.RESOLVED):
        job = jobs.get_job(row["job_id"], conn=c)
        changes += _follow_job(inc, c, iid, st, job, actor)
        st = S(inc._row(c, iid)["state"])
    states = inc.member_alert_states(iid, conn=c)
    if not states or any(s != "resolved" for s in states):
        return changes
    if st is S.DIAGNOSING:
        until = row.get("diag_until")
        if until and parse_iso(str(until)) > jobs.clock.now():
            return changes  # a diagnosis is running; it decides
    if st in (S.OPEN, S.DIAGNOSING, S.REMEDIATION_PROPOSED, S.AWAITING_APPROVAL):
        if row["job_id"]:
            to_cancel.append(str(row["job_id"]))
        inc._move(c, iid, S.RESOLVED, actor, "every member alert resolved without remediation")
        changes.append((iid, str(st), "RESOLVED"))
        st = S.RESOLVED
    if st in (S.RESOLVED, S.ESCALATED):
        inc._move(c, iid, S.CLOSED, actor, "every member alert resolved")
        changes.append((iid, str(st), "CLOSED"))
    return changes


def _cancel_pending(jobs: JobStore, job_id: str, actor: str) -> None:
    try:
        job = jobs.get_job(job_id)
        if not job.terminal and job.execute_requested_at is None:
            jobs.request_cancel(job_id, actor)
    except StoreError:
        return


def _follow_job(  # noqa: PLR0917
    inc: IncidentStore,
    c: sqlite3.Connection,
    iid: str,
    st: IncidentState,
    job: Job,
    actor: str,
) -> list[tuple[str, str, str]]:
    js = job.state
    if js in _JOB_FAILED:
        if st in (S.REMEDIATION_PROPOSED, S.AWAITING_APPROVAL, S.REMEDIATING, S.VALIDATING):
            reason = f"remediation job {job.job_id} ended {js}"
            if job.result:
                why = job.result.get("error") or job.result.get("stale_reasons") or ""
                why = why or job.result.get("recovery_reason") or ""
                reason += f": {str(why)[:300]}" if why else ""
            inc._move(
                c,
                iid,
                S.ESCALATED,
                actor,
                reason,
                evidence_json={"job_id": job.job_id, "job_evidence": job.evidence_path},
            )
            return [(iid, str(st), "ESCALATED")]
        return []
    if js is JobState.SUCCEEDED:
        target = S.RESOLVED
    elif js is JobState.VALIDATING:
        target = S.VALIDATING
    elif js in _TO_REMEDIATING or (
        js is JobState.APPROVED and job.execute_requested_at is not None
    ):
        target = S.REMEDIATING
    else:
        return []
    if st not in _PATH or _PATH.index(st) >= _PATH.index(target):
        return []  # already there (or further): idempotent
    out = []
    cur = st
    for nxt in _PATH[_PATH.index(st) + 1 : _PATH.index(target) + 1]:
        fields: dict[str, Any] = {}
        reason = f"remediation job {job.job_id} {js}"
        if nxt is S.RESOLVED:
            if job.evidence_path is None:
                break  # finished but not yet finalized: resolve on the next pass
            diag = inc.latest_diagnosis(iid)
            plan_ev = inc.latest_event(iid, "remediation-plan")
            fields["evidence_json"] = {
                "job_id": job.job_id,
                "job_evidence": job.evidence_path,
                "diagnosis_evidence": (diag["evidence_path"] if diag else None)
                or (plan_ev or {}).get("evidence"),
                "validation": (job.result or {}).get("validation"),
            }
            reason = (
                f"remediation job {job.job_id} SUCCEEDED: postconditions and full validation "
                f"passed (evidence {job.evidence_path})"
            )
        inc._move(c, iid, nxt, actor, reason, **fields)
        out.append((iid, str(cur), str(nxt)))
        cur = nxt
    return out


# --------------------------------------------------------------------------- hooks


def sync_job_transition(store: JobStore, job_id: str, _state: JobState) -> None:
    """Executor hook: move the incident that owns ``job_id`` along with its job."""
    inc = IncidentStore(store)
    row = inc.by_job(job_id)
    if row is None:
        return
    reconcile_incident(store, inc, str(row["incident_id"]), "netops-worker")


def change_lock_windows(store: JobStore, devices: set[str]) -> list[dict[str, Any]]:
    """Implicit maintenance: devices whose lock is held by an in-flight job.

    A planned change makes the not-yet-changed (or mid-change) devices differ from
    the new intent, so ConfigDrift can fire while the job still runs (live: hold
    timer change, 2026-11-30). Diagnosis must not propose a competing fix for a
    device another job owns: it is classified MAINTENANCE (escalate, no plan), like
    a declared window. Recovery holds are excluded (they have their own handling)
    and so are expired lock rows (they block nobody).
    """
    by_job: dict[str, list[str]] = {}
    states: dict[str, str] = {}
    for lk in store.lock_view():
        if lk["status"] != "held" or lk["device"] not in devices:
            continue
        by_job.setdefault(lk["holder_job_id"], []).append(lk["device"])
        states[lk["holder_job_id"]] = str(lk.get("holder_state") or "?")
    return [
        {
            "window_id": f"change-job:{job_id}",
            "reason": f"device lock held by in-flight job {job_id} ({states[job_id]})",
            "devices": sorted(devs),
            "implicit": True,
        }
        for job_id, devs in sorted(by_job.items())
    ]


def maintenance_guard(store: JobStore, plan: ChangePlan) -> list[str]:
    """Executor stale guard: a maintenance window declared after planning blocks a
    remediation (nothing is written)."""
    if plan.remediation is None:
        return []
    wins = IncidentStore(store).maintenance_for(plan.targets)
    return [
        f"maintenance window {w['window_id']} ({w['reason']}) covers {w['devices']}" for w in wins
    ]


def is_refused(cause: str) -> bool:
    try:
        check_allowed(Cause(cause), None, None)
    except RemediationRefusedError:
        return True
    return False
