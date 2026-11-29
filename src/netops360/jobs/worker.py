"""The worker: the only process that executes change jobs (``netops worker run``).

* Claims APPROVED+queued change jobs under a lease (``BEGIN IMMEDIATE``) and
  heartbeats it (and its device locks) from a background thread; a lost lease
  sets an event the executor checks before every operation and every write.
* On start and between jobs it classifies orphaned jobs (executing state, lease
  expired: crashed/killed worker) per ADR-0011:
    - no write started            -> STALE (operator re-plans; nothing retried)
    - write in flight / rollback  -> RECOVERY_REQUIRED (locks held)
    - only verified writes        -> resume validation only
* Also runs queued read-only validation runs (API ``POST /validation/runs``); runs a
  crashed worker left 'running' end as 'error' (never re-queued).
* Survives anything a job throws (ADR-0011 addendum): the executor classifies
  unexpected exceptions itself; whatever still escapes (or a plan that fails digest
  verification when the executor is built) is recorded and the loop continues.
"""

from __future__ import annotations

import dataclasses
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from netops360.config import Settings
from netops360.deployment.executor import ChangeExecutor, ExecHooks, GenLoader, TransportFactory
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder
from netops360.incidents.service import IncidentService, maintenance_guard, sync_job_transition
from netops360.jobs.states import EXECUTING, JobState
from netops360.jobs.store import Job, JobStore, LeaseLostError
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.host_client import HostClient
from netops360.lab.session import (
    STANDARD_LIMITATIONS,
    evidence_platform,
    host_transport,
    switch_transport,
)
from netops360.sonic.client import SonicClient
from netops360.transports.base import RecordingTransport, Transport
from netops360.validation.change import compare
from netops360.validation.live import LiveContext

Echo = Callable[[str], None]


def docker_transport(gen: GeneratedEnv, device: str) -> Transport:
    """Platform-selected transport (name kept for callers): docker exec for sonic-vs
    switches and Linux hosts, SSH + sonic-vm command variants for sonic-vm switches."""
    dev = gen.devices[device]
    if dev.role.is_switch:
        return switch_transport(gen.env, dev)
    return host_transport(gen.env, dev)


def default_gen_loader(repo: Path) -> GenLoader:
    def load(env: str) -> GeneratedEnv:
        return load_generated(repo / "intent", repo / "artifacts" / "generated", env)

    return load


def classify_orphan(job: Job) -> str:
    """ADR-0011 restart classification from the persisted restart point."""
    if job.state in (JobState.ROLLBACK_REQUIRED, JobState.ROLLING_BACK):
        return "recovery-required"
    if job.write_phase == "in-flight":
        return "recovery-required"
    if job.write_phase == "verified":
        return "resume-validation"
    return "stale"


class _Heartbeat(threading.Thread):
    """Extends the job lease and its device locks.

    A definitive refusal (the store says another worker owns the lease) sets ``lost``
    at once. A transient error (e.g. SQLITE_BUSY while the DB is under load, F5) is
    retried on the next tick for as long as the lease cannot have expired yet
    (``worker_lease_s - worker_heartbeat_s`` since the last success); only then is the
    lease treated as lost.
    """

    def __init__(
        self,
        store: JobStore,
        settings: Settings,
        job_id: str,
        worker_id: str,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(daemon=True, name=f"heartbeat-{job_id[:8]}")
        self.store, self.settings, self.job_id, self.worker_id = store, settings, job_id, worker_id
        self.monotonic = monotonic
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.transient_errors = 0

    def beat(self, last_ok: float) -> tuple[bool, float]:
        """One heartbeat. Returns (keep going, time of the last success)."""
        try:
            ok = self.store.heartbeat(
                self.job_id,
                self.worker_id,
                self.settings.worker_lease_s,
                self.settings.lock_ttl_s,
            )
        except Exception:
            self.transient_errors += 1
            budget = self.settings.worker_lease_s - self.settings.worker_heartbeat_s
            if self.monotonic() - last_ok < budget:
                return True, last_ok
            ok = False
        if not ok:
            self.lost.set()
            return False, last_ok
        return True, self.monotonic()

    def run(self) -> None:
        last_ok = self.monotonic()
        while not self.stop.wait(self.settings.worker_heartbeat_s):
            keep, last_ok = self.beat(last_ok)
            if not keep:
                return


class Worker:
    def __init__(
        self,
        store: JobStore,
        settings: Settings,
        *,
        worker_id: str | None = None,
        transport_factory: TransportFactory = docker_transport,
        gen_loader: GenLoader | None = None,
        echo: Echo = print,
        poll_s: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        hooks: ExecHooks | None = None,
        git: Callable[[Path], dict[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.worker_id = (
            worker_id or f"worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        )
        self.tf = transport_factory
        self.gen_loader = gen_loader or default_gen_loader(settings.repo)
        self.echo = echo
        self.poll_s = poll_s
        self.sleep = sleep
        self.monotonic = monotonic
        h = hooks or ExecHooks()
        if h.on_transition is None:
            h = dataclasses.replace(h, on_transition=sync_job_transition)
        if h.stale_guard is None:
            h = dataclasses.replace(h, stale_guard=maintenance_guard)
        self.hooks = h
        self.git = git
        self.incidents = IncidentService(
            store,
            settings,
            gen_loader=self.gen_loader,
            switch_factory=self._switches,
            git=git,
            echo=lambda m: self.echo(f"[incidents] {m}"),
        )

    def _switches(self, gen: GeneratedEnv, rec: EvidenceRecorder | None) -> dict[str, SonicClient]:
        out = {}
        for d in gen.switches():
            t = self.tf(gen, d.name)
            out[d.name] = SonicClient(RecordingTransport(t, rec.record_command) if rec else t)
        return out

    def incident_pass(self) -> bool:
        """Reconcile incidents with their jobs/alerts; auto-diagnose (read-only) if enabled."""
        try:
            self.incidents.reconcile("netops-worker")
            if self.settings.incident_auto_diagnose:
                return bool(self.incidents.auto_diagnose())
        except NetOps360Error as exc:
            self.echo(f"[incidents] pass failed: {exc}")
        return False

    def _executor(self, job: Job, lost: threading.Event) -> ChangeExecutor:
        kwargs: dict[str, Any] = {}
        if self.git is not None:
            kwargs["git"] = self.git
        return ChangeExecutor(
            self.store,
            self.settings,
            job,
            worker_id=self.worker_id,
            gen_loader=self.gen_loader,
            transport_factory=self.tf,
            echo=self.echo,
            sleep=self.sleep,
            monotonic=self.monotonic,
            lease_lost=lost,
            hooks=self.hooks,
            **kwargs,
        )

    # ------------------------------------------------------------------ restart

    def recover_orphans(self) -> list[tuple[str, str]]:
        done = []
        for orphan in self.store.orphaned_jobs():
            try:
                job = self.store.take_over(
                    orphan.job_id, self.worker_id, self.settings.worker_lease_s
                )
            except LeaseLostError:
                continue
            verdict = classify_orphan(job)
            self.echo(
                f"[restart] job {job.job_id[:8]} in {job.state} (write_phase="
                f"{job.write_phase}, last_safe_step={job.last_safe_step}) -> {verdict}"
            )
            self.store.audit(
                self.worker_id,
                "job.restart-classification",
                job.job_id,
                verdict,
                {
                    "state": str(job.state),
                    "write_phase": job.write_phase,
                    "last_safe_step": job.last_safe_step,
                },
            )
            hb = _Heartbeat(self.store, self.settings, job.job_id, self.worker_id)
            hb.start()
            try:
                self._apply_verdict(job, verdict, hb.lost)
            finally:
                hb.stop.set()
            done.append((job.job_id, verdict))
        return done

    def _apply_verdict(self, job: Job, verdict: str, lost: threading.Event) -> None:
        reason = (
            f"worker restart: lease expired in {job.state}, write_phase={job.write_phase}, "
            f"last_safe_step={job.last_safe_step}"
        )
        st = self.store
        w = self.worker_id
        if verdict == "stale":
            dst = JobState.FAILED if job.state is JobState.VALIDATING else JobState.STALE
            st.transition(job.job_id, dst, w, reason + " (no write started)", lease_owner=w)
            st.release_locks(job.job_id)
            st.finish(
                job.job_id,
                {"restart_classification": verdict, "final_state": str(dst)},
                job.evidence_path,
            )
        elif verdict == "recovery-required":
            st.transition(job.job_id, JobState.RECOVERY_REQUIRED, w, reason, lease_owner=w)
            plan = st.get_plan(str(job.plan_id))
            st.hold_for_recovery(job.job_id, plan.targets)
            st.finish(
                job.job_id,
                {"restart_classification": verdict, "final_state": "RECOVERY_REQUIRED"},
                job.evidence_path,
            )
        else:
            self.resume_validation(job, reason, lost)

    def resume_validation(self, job: Job, reason: str, lost: threading.Event) -> JobState:
        ex = self._executor(job, lost)
        st, w = self.store, self.worker_id
        completed = sorted(
            {s["device"] for s in st.steps(job.job_id) if s["step"] == "device-complete"}
        )
        with_ops = sorted({o.device for o in ex.plan.operations if o.device})
        ex.rec.set(
            "restart",
            {"reason": reason, "completed_devices": completed, "devices_with_operations": with_ops},
        )
        state = job.state
        try:
            if state is JobState.RUNNING:
                st.transition(
                    job.job_id,
                    JobState.VALIDATING,
                    w,
                    reason + " -> resume validation",
                    lease_owner=w,
                )
                state = JobState.VALIDATING
            gen = self.gen_loader(ex.plan.environment)
            switches, hosts = ex.build_clients(gen)
            ctx = LiveContext(gen, switches, hosts, ex.rec, sleep=self.sleep, clock=self.monotonic)
            ok = self.hooks.suite(
                ctx, echo=lambda m: None, bypass=False, intended_scope=set(completed)
            )
            if not ok:
                dst, why = JobState.RECOVERY_REQUIRED, "validation failed after restart"
            elif completed != with_ops:
                dst, why = (
                    JobState.FAILED,
                    (
                        f"interrupted after verified writes on {completed}; "
                        f"not applied: {sorted(set(with_ops) - set(completed))}; "
                        "re-plan"
                    ),
                )
            else:
                dst, why = JobState.SUCCEEDED, "all devices complete; validation passed"
        except Exception as exc:  # writes may have happened: never guess
            dst, why = JobState.RECOVERY_REQUIRED, f"resume validation error: {exc}"
        st.transition(job.job_id, dst, w, why, lease_owner=w)
        if dst is JobState.RECOVERY_REQUIRED:
            st.hold_for_recovery(job.job_id, completed or ex.plan.targets)
        else:
            st.release_locks(job.job_id)
        ex.rec.set("result", {"final_state": str(dst), "reason": why})
        path = ex.rec.finalize(str(dst).lower())
        st.finish(
            job.job_id,
            {"restart_classification": "resume-validation", "final_state": str(dst), "reason": why},
            str(path),
        )
        self.echo(f"[restart] job {job.job_id[:8]} -> {dst}: {why} (evidence {path})")
        return dst

    # ------------------------------------------------------------------ main loop

    def run_job(self, job: Job) -> JobState | None:
        """Execute one claimed job. Never raises (the worker keeps processing)."""
        hb = _Heartbeat(self.store, self.settings, job.job_id, self.worker_id)
        hb.start()
        try:
            try:
                ex = self._executor(job, hb.lost)
            except Exception as exc:  # F17: e.g. the plan fails digest verification
                self._refuse_unstartable(job, exc)
                return None
            try:
                return ex.run()
            except Exception as exc:  # the executor classifies; this is the last resort
                self._after_crash(job, exc)
                return None
        finally:
            hb.stop.set()

    def _refuse_unstartable(self, job: Job, exc: Exception) -> None:
        """The executor could not even be built: nothing was locked or written. The job
        goes STALE (re-plan) instead of being re-claimed forever (poison job)."""
        reason = f"job could not start: {type(exc).__name__}: {exc}"
        self.echo(f"job {job.job_id[:8]}: {reason}")
        try:
            self.store.transition(
                job.job_id, JobState.STALE, self.worker_id, reason, lease_owner=self.worker_id
            )
            self.store.finish(
                job.job_id,
                {"final_state": str(JobState.STALE), "error": reason, "writes_issued": 0},
                None,
                lease_owner=self.worker_id,
            )
            self.store.audit(self.worker_id, "job.refused", job.job_id, "stale", {"reason": reason})
        except Exception as inner:
            self.echo(f"job {job.job_id[:8]}: could not record refusal: {inner}")

    def _after_crash(self, job: Job, exc: Exception) -> None:
        """Something escaped the executor (e.g. the store failed while finishing). Keep
        the locks; a job still APPROVED (never started) goes STALE; an executing job has
        its lease cleared so restart classification (write_phase) decides its fate."""
        reason = f"worker caught {type(exc).__name__}: {exc}"
        self.echo(f"job {job.job_id[:8]}: {reason}")
        try:
            now = self.store.get_job(job.job_id)
            if now.state is JobState.APPROVED:
                self._refuse_unstartable(now, exc)
            elif now.state in EXECUTING:
                self.store.finish(
                    job.job_id,
                    {"worker_error": reason, "state_at_error": str(now.state)},
                    now.evidence_path,
                )
            self.store.audit(
                self.worker_id, "job.worker-error", job.job_id, str(now.state), {"error": reason}
            )
        except Exception as inner:
            self.echo(f"job {job.job_id[:8]}: could not record the error: {inner}")

    def run_validation_run(self, run: dict[str, Any]) -> str:
        run_id = str(run["run_id"])
        try:
            gen = self.gen_loader(str(run["environment"]))
            rec = EvidenceRecorder(
                self.settings.evidence,
                environment=gen.env,
                operation=f"validation-{run['suite']}",
                platform=evidence_platform(gen),
                repo=self.settings.repo,
                clock=self.store.clock.now,
                run_id=run_id,
            )
            for text in STANDARD_LIMITATIONS:
                rec.limitation(text)
            switches = {
                d.name: SonicClient(RecordingTransport(self.tf(gen, d.name), rec.record_command))
                for d in gen.switches()
            }
            hosts = {
                d.name: HostClient(RecordingTransport(self.tf(gen, d.name), rec.record_command))
                for d in gen.hosts()
            }
            ctx = LiveContext(gen, switches, hosts, rec, sleep=self.sleep, clock=self.monotonic)
            ok = self.hooks.suite(ctx, echo=lambda m: None, bypass=False)
            if run["suite"] == "change":
                snap = self.hooks.fabric_snapshot(ctx, self.settings.telemetry_exporter_url)
                rec.snapshot("post", "fabric", "fabric_state.json", snap)
                for r in compare(snap, snap, config_may_change=set(), hold_may_change=set()):
                    ctx.record(r)
            path = rec.finalize("passed" if ok else "failed")
            state = "passed" if ok else "failed"
            summary = {
                "checks_total": len(rec.results),
                "checks_passed": sum(1 for r in rec.results if r["passed"]),
                "failed": [f"{r['check']}@{r['device']}" for r in rec.results if not r["passed"]],
            }
            self.store.finish_validation_run(run_id, state, summary, str(path))
        except Exception as exc:  # read-only run: any failure is an 'error' result
            state = "error"
            self.store.finish_validation_run(
                run_id, state, {"error": f"{type(exc).__name__}: {exc}"}, None
            )
        self.echo(f"validation run {run_id[:8]}: {state}")
        return state

    def run_once(self) -> bool:
        self.recover_orphans()
        for job_id in self.store.expire_plans():
            self.echo(f"job {job_id[:8]}: plan expired before execution -> STALE")
        for run_id in self.store.reap_validation_runs():
            self.echo(f"validation run {run_id[:8]}: abandoned by a crashed worker -> error")
        job = self.store.claim_job(self.worker_id, self.settings.worker_lease_s)
        if job is not None:
            self.run_job(job)
            self.incident_pass()
            return True
        run = self.store.claim_validation_run(self.worker_id, self.settings.worker_lease_s * 20)
        if run is not None:
            self.run_validation_run(run)
            return True
        return self.incident_pass()

    def run_forever(self, stop: threading.Event) -> None:
        self.store.register_worker(self.worker_id, reap_after_s=self.settings.worker_lease_s)
        self.echo(f"worker {self.worker_id} started (db {self.store.path})")
        try:
            while not stop.is_set():
                try:
                    worked = self.run_once()
                    self.store.worker_heartbeat(self.worker_id)
                except Exception as exc:  # e.g. the DB is briefly unavailable: keep going
                    self.echo(f"worker loop error: {type(exc).__name__}: {exc}")
                    worked = False
                if not worked:
                    stop.wait(self.poll_s)
        finally:
            self.store.worker_heartbeat(self.worker_id, stopped=True)
            self.echo(f"worker {self.worker_id} stopped")
