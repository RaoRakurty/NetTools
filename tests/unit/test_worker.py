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
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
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
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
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
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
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


# ---------------------------------------------------------------- F1/F5/F17: worker survival


def _queued(store: JobStore, fab: SimFabric, targets: list[str]) -> str:
    plan = sim_plan(fab, store, targets=targets)
    store.save_plan(plan)
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
    return store.request_execute(plan.plan_id, "carol").job_id


@pytest.mark.failure
def test_worker_survives_unexpected_exception_and_processes_next_job(tmp_path: Path) -> None:
    """A ValueError after the first write: the job ends RECOVERY_REQUIRED (locks held),
    the worker does not die, and the next queued job (other devices) still runs."""
    store = JobStore(tmp_path / "db", clock=FakeClock()).init()
    fab = SimFabric()
    first = _queued(store, fab, ["leaf1"])
    second = _queued(store, fab, ["leaf2"])

    def boom(argv: tuple[str, ...]) -> None:
        if argv == ("vtysh", "-c", "write memory"):
            raise ValueError("list-checkpoints printed non-JSON")

    fab.block[("leaf1", "vtysh -c")] = boom
    w = _worker(tmp_path, store, fab)
    assert w.run_once() and w.run_once()
    assert store.get_job(first).state is JobState.RECOVERY_REQUIRED
    assert store.recovery_holds() == {"leaf1": first}
    assert store.get_job(second).state is JobState.SUCCEEDED


@pytest.mark.failure
def test_unstartable_job_goes_stale_instead_of_crash_looping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F17: the executor cannot even be built (e.g. the plan fails digest verification):
    the job goes STALE with nothing locked or written; the worker continues."""
    from netops360.jobs.store import TamperError

    store = JobStore(tmp_path / "db", clock=FakeClock()).init()
    fab = SimFabric()
    bad = _queued(store, fab, ["leaf1"])
    good = _queued(store, fab, ["leaf2"])
    w = _worker(tmp_path, store, fab)
    real = w._executor

    def executor(job: Job, lost: object) -> object:
        if job.job_id == bad:
            raise TamperError("plan FAILED digest verification")
        return real(job, lost)  # type: ignore[arg-type]

    monkeypatch.setattr(w, "_executor", executor)
    assert w.run_once() and w.run_once()
    job = store.get_job(bad)
    assert job.state is JobState.STALE and job.lease_owner is None
    assert "digest verification" in (job.result or {})["error"]
    assert store.claim_job("w2", 30) is None  # never re-claimed
    assert store.get_job(good).state is JobState.SUCCEEDED
    assert fab.writes("leaf1") == []


@pytest.mark.failure
def test_escaped_exception_keeps_locks_and_hands_job_to_restart_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobStore(tmp_path / "db", clock=FakeClock()).init()
    fab = SimFabric()
    job_id = _queued(store, fab, ["leaf1"])
    w = _worker(tmp_path, store, fab)

    class Crashing:
        def run(self) -> None:
            for st in (JobState.ACQUIRING_LOCKS, JobState.PRECHECKING, JobState.RUNNING):
                store.transition(job_id, st, "w2", "", lease_owner="w2")
            store.acquire_locks(job_id, ["leaf1"], 60)
            store.set_write_phase(job_id, "in-flight", "x", lease_owner="w2")
            raise RuntimeError("store exploded while finishing")

    monkeypatch.setattr(w, "_executor", lambda job, lost: Crashing())
    assert w.run_once()  # did not raise
    job = store.get_job(job_id)
    assert job.lease_owner is None and job.state is JobState.RUNNING
    assert [lk["device"] for lk in store.locks()] == ["leaf1"]  # not released
    assert store.orphaned_jobs()[0].job_id == job_id  # restart classification takes it
    assert w.recover_orphans() == [(job_id, "recovery-required")]


def test_heartbeat_tolerates_transient_errors_until_the_lease_could_expire(
    tmp_path: Path,
) -> None:
    """F5: SQLITE_BUSY-style errors do not abort a job while the lease is still valid."""
    from netops360.jobs.worker import _Heartbeat

    t = [0.0]

    class Flaky:
        calls = 0

        def heartbeat(self, *a: object) -> bool:
            self.calls += 1
            raise RuntimeError("database is locked")

    settings = settings_for(tmp_path)  # lease 30 s, heartbeat 1 s
    hb = _Heartbeat(Flaky(), settings, "j" * 32, "w", monotonic=lambda: t[0])  # type: ignore[arg-type]
    keep, last = hb.beat(0.0)
    assert keep and last == 0.0 and not hb.lost.is_set()
    t[0] = 28.0
    assert hb.beat(0.0)[0] and not hb.lost.is_set()
    t[0] = 29.5  # past lease - heartbeat interval: give up before the lease expires
    assert hb.beat(0.0) == (False, 0.0) and hb.lost.is_set()


def test_heartbeat_definitive_loss_is_immediate(tmp_path: Path) -> None:
    from netops360.jobs.worker import _Heartbeat

    class Refused:
        def heartbeat(self, *a: object) -> bool:
            return False

    hb = _Heartbeat(Refused(), settings_for(tmp_path), "j" * 32, "w", monotonic=lambda: 0.0)  # type: ignore[arg-type]
    assert hb.beat(0.0)[0] is False and hb.lost.is_set()


def test_abandoned_validation_run_is_reaped_not_requeued(tmp_path: Path) -> None:
    clock = FakeClock()
    store = JobStore(tmp_path / "db", clock=clock).init()
    run = store.create_validation_run("full", "full", "alice")
    assert store.claim_validation_run("dead", 30)
    clock.advance(31)
    assert store.reap_validation_runs() == [run["run_id"]]
    got = store.get_validation_run(run["run_id"])
    assert got["state"] == "error" and "abandoned" in got["result"]["error"]
    assert store.claim_validation_run("w", 30) is None
