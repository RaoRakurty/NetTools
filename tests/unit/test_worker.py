"""Worker restart classification (ADR-0011), including a real SIGKILL of a worker
process in the middle of a (simulated) device write."""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from netops360.jobs.states import JobState
from netops360.jobs.store import Job, JobStore
from netops360.jobs.worker import Worker, classify_orphan

from job_fixtures import SIM_HOOKS, FakeClock, fake_git, settings_for, sim_plan
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]
TESTS_DIR = Path(__file__).resolve().parent.parent


def _job(state: JobState, phase: str) -> Job:
    return Job(
        "j" * 32,
        "change",
        state,
        "p" * 32,
        "full",
        None,
        "a",
        "t",
        "t",
        "t",
        "c",
        None,
        None,
        None,
        None,
        False,
        phase,
        None,
        {},
        None,
        None,
    )


@pytest.mark.parametrize(
    ("state", "phase", "verdict"),
    [
        (JobState.ACQUIRING_LOCKS, "none", "stale"),
        (JobState.PRECHECKING, "none", "stale"),
        (JobState.RUNNING, "none", "stale"),
        (JobState.RUNNING, "in-flight", "recovery-required"),
        (JobState.RUNNING, "verified", "resume-validation"),
        (JobState.VALIDATING, "verified", "resume-validation"),
        (JobState.ROLLBACK_REQUIRED, "verified", "recovery-required"),
        (JobState.ROLLING_BACK, "verified", "recovery-required"),
    ],
)
def test_classification(state: JobState, phase: str, verdict: str) -> None:
    assert classify_orphan(_job(state, phase)) == verdict


def _orphan(
    store: JobStore, fab: SimFabric, state_path: list[JobState], phase: str, step: str
) -> str:
    plan = sim_plan(fab, store)
    store.save_plan(plan)
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600, allow_self_approval=False)
    job_id = store.request_execute(plan.plan_id, "carol").job_id
    store.claim_job("dead-worker", 30)
    for st in state_path:
        store.transition(job_id, st, "dead-worker")
    store.acquire_locks(job_id, plan.targets, 60)
    store.set_write_phase(job_id, phase, step)
    return job_id


def _worker(tmp: Path, store: JobStore, fab: SimFabric) -> Worker:
    return Worker(
        store,
        settings_for(tmp),
        worker_id="w2",
        transport_factory=fab.transport,
        gen_loader=lambda e: fab.gen,
        echo=lambda m: None,
        sleep=lambda s: None,
        hooks=SIM_HOOKS,
        git=fake_git,
    )


@pytest.mark.failure
def test_restart_before_any_write_is_stale(tmp_path: Path) -> None:
    clock = FakeClock()
    store = JobStore(tmp_path / "db", clock=clock).init()
    fab = SimFabric()
    job_id = _orphan(store, fab, [JobState.ACQUIRING_LOCKS, JobState.PRECHECKING], "none", "")
    clock.advance(31)
    assert _worker(tmp_path, store, fab).recover_orphans() == [(job_id, "stale")]
    assert store.get_job(job_id).state is JobState.STALE
    assert store.locks() == []


@pytest.mark.failure
def test_restart_with_verified_writes_resumes_validation_only(tmp_path: Path) -> None:
    clock = FakeClock()
    store = JobStore(tmp_path / "db", clock=clock).init()
    fab = SimFabric(deployed=True)  # devices already converged (writes were verified)
    path = [JobState.ACQUIRING_LOCKS, JobState.PRECHECKING, JobState.RUNNING]
    job_id = _orphan(store, SimFabric(), path, "verified", "7:persist:leaf1")
    store.add_step(job_id, "device-complete", "ok", "leaf1")
    clock.advance(31)
    assert _worker(tmp_path, store, fab).recover_orphans() == [(job_id, "resume-validation")]
    job = store.get_job(job_id)
    assert job.state is JobState.FAILED  # incomplete -> never continues applying
    assert "not applied" in (job.result or {})["reason"]
    assert [t["to_state"] for t in store.transitions(job_id)][-2:] == ["VALIDATING", "FAILED"]
    assert all(fab.writes(d) == [] for d in fab.devices)  # resume wrote nothing


def test_worker_runs_queued_job_end_to_end(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "db", clock=FakeClock()).init()
    fab = SimFabric()
    plan = sim_plan(fab, store)
    store.save_plan(plan)
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600, allow_self_approval=False)
    job_id = store.request_execute(plan.plan_id, "carol").job_id
    assert _worker(tmp_path, store, fab).run_once()
    assert store.get_job(job_id).state is JobState.SUCCEEDED


CHILD = textwrap.dedent(
    """
    import sys, time
    sys.path.insert(0, {tests!r})
    from pathlib import Path
    from netops360.jobs.store import JobStore
    from netops360.jobs.worker import Worker
    from job_fixtures import SIM_HOOKS, fake_git, settings_for
    from sim_fabric import SimFabric

    fab = SimFabric()
    fab.block[("leaf1", "vtysh -f")] = lambda argv: time.sleep(300)  # hang mid-write
    store = JobStore(Path({db!r})).init()
    w = Worker(store, settings_for(Path({tmp!r}), worker_lease_s=5), worker_id="doomed",
               transport_factory=fab.transport, gen_loader=lambda e: fab.gen,
               sleep=lambda s: None, hooks=SIM_HOOKS, git=fake_git)
    w.run_once()
    """
)


class _Later:
    """Real clock shifted forward so the killed worker's lease has expired."""

    def __init__(self, seconds: float) -> None:
        self.offset = timedelta(seconds=seconds)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def monotonic(self) -> float:
        return time.monotonic()


@pytest.mark.failure
@pytest.mark.slow
def test_worker_killed_mid_write_becomes_recovery_required(tmp_path: Path) -> None:
    db = tmp_path / "state" / "db.sqlite"
    store = JobStore(db).init()
    fab = SimFabric()
    plan = sim_plan(fab, store)
    store.save_plan(plan)
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600, allow_self_approval=False)
    job_id = store.request_execute(plan.plan_id, "carol").job_id
    script = tmp_path / "child.py"
    script.write_text(CHILD.format(tests=str(TESTS_DIR), db=str(db), tmp=str(tmp_path)))
    proc = subprocess.Popen(  # noqa: S603 (fixed argv)
        [sys.executable, str(script)],
        env={**os.environ},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            job = store.get_job(job_id)
            if job.write_phase == "in-flight" and "frr-apply:leaf1" in (job.last_safe_step or ""):
                break
            assert proc.poll() is None, proc.stderr.read() if proc.stderr else ""
            time.sleep(0.2)
        else:
            pytest.fail("child worker never reached the leaf1 FRR write")
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert store.get_job(job_id).state is JobState.RUNNING  # nobody updated it: it died
    later = JobStore(db, clock=_Later(3600))
    survivor = Worker(
        later,
        settings_for(tmp_path),
        worker_id="survivor",
        transport_factory=fab.transport,
        gen_loader=lambda e: fab.gen,
        echo=lambda m: None,
        hooks=SIM_HOOKS,
        git=fake_git,
    )
    assert survivor.recover_orphans() == [(job_id, "recovery-required")]
    job = later.get_job(job_id)
    assert job.state is JobState.RECOVERY_REQUIRED
    assert later.recovery_holds().keys() == set(plan.targets)
    conn = sqlite3.connect(db)
    reasons = [
        r[0] for r in conn.execute("SELECT reason FROM job_transitions WHERE job_id = ?", (job_id,))
    ]
    assert "write_phase=in-flight" in reasons[-1]
    # it is never retried: a new worker finds nothing to claim
    assert later.claim_job("survivor", 30) is None
