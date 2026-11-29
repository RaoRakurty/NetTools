"""Perf: worker restart recovery time (extends tests/unit/test_worker.py's SIGKILL test).

A real child worker process runs an approved job against the SIMULATED fabric
and hangs inside the leaf1 FRR write (``write_phase=in-flight``); it is killed with
SIGKILL. A survivor worker with the REAL clock then polls ``recover_orphans()``
every 100 ms. Measured per run:

* ``detect_s``: SIGKILL -> the survivor classifies the orphan (bounded by the
  lease, ``worker_lease_s=5``, the minimum the settings allow; heartbeat 1 s);
* ``classify_call_s``: duration of the one ``recover_orphans()`` call that
  took the job over and classified it;
* ``child_to_write_s``: child start -> in-flight write (worker start-up + plan).

Asserted: the job ends RECOVERY_REQUIRED (write was uncertain), its devices are
held, it is never retried, and detection never exceeds lease + heartbeat + poll.
"""

from __future__ import annotations

import os
import signal
import statistics
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from perf_support import Recorder

from netops360.jobs.states import JobState
from netops360.jobs.store import JobStore
from netops360.jobs.worker import Worker

from job_fixtures import SIM_HOOKS, fake_git, settings_for, sim_plan
from sim_fabric import SimFabric

pytestmark = [pytest.mark.perf, pytest.mark.slow, pytest.mark.offline, pytest.mark.failure]
TESTS_DIR = Path(__file__).resolve().parent.parent
LEASE_S, HEARTBEAT_S, POLL_S, RUNS = 5, 1, 0.1, 3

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
    w = Worker(store, settings_for(Path({tmp!r}), worker_lease_s={lease}, worker_heartbeat_s={hb}),
               worker_id="doomed", transport_factory=fab.transport, gen_loader=lambda e: fab.gen,
               sleep=lambda s: None, hooks=SIM_HOOKS, git=fake_git)
    w.run_once()
    """
)


def _one_run(tmp: Path) -> dict[str, float]:
    db = tmp / "state" / "db.sqlite"
    store = JobStore(db).init()
    fab = SimFabric()
    plan = sim_plan(fab, store)
    store.save_plan(plan)
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600, allow_self_approval=False)
    job_id = store.request_execute(plan.plan_id, "carol").job_id
    script = tmp / "child.py"
    script.write_text(
        CHILD.format(tests=str(TESTS_DIR), db=str(db), tmp=str(tmp), lease=LEASE_S, hb=HEARTBEAT_S)
    )
    t_start = time.monotonic()
    proc = subprocess.Popen(  # noqa: S603 (fixed argv)
        [sys.executable, str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            job = store.get_job(job_id)
            if job.write_phase == "in-flight" and "frr-apply:leaf1" in (job.last_safe_step or ""):
                break
            assert proc.poll() is None, proc.stderr.read() if proc.stderr else ""
            time.sleep(0.05)
        else:
            pytest.fail("child worker never reached the leaf1 FRR write")
        t_write = time.monotonic()
        os.kill(proc.pid, signal.SIGKILL)
        t_kill = time.monotonic()
        proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
    survivor = Worker(
        JobStore(db),  # real clock: detection waits for the real lease to expire
        settings_for(tmp, worker_lease_s=LEASE_S, worker_heartbeat_s=HEARTBEAT_S),
        worker_id="survivor",
        transport_factory=fab.transport,
        gen_loader=lambda e: fab.gen,
        echo=lambda m: None,
        hooks=SIM_HOOKS,
        git=fake_git,
    )
    polls = 0
    while True:
        polls += 1
        c0 = time.monotonic()
        verdicts = survivor.recover_orphans()
        c1 = time.monotonic()
        if verdicts:
            break
        assert c1 - t_kill < LEASE_S + 10, "orphan never detected"
        time.sleep(POLL_S)
    assert verdicts == [(job_id, "recovery-required")]
    job = store.get_job(job_id)
    assert job.state is JobState.RECOVERY_REQUIRED
    assert store.recovery_holds().keys() == set(plan.targets)
    assert survivor.store.claim_job("survivor", 30) is None  # never retried
    detect = c1 - t_kill
    assert detect <= LEASE_S + HEARTBEAT_S + POLL_S + 1.0, detect
    return {
        "child_to_write_s": round(t_write - t_start, 3),
        "detect_s": round(detect, 3),
        "classify_call_s": round(c1 - c0, 3),
        "polls": polls,
    }


def test_worker_restart_recovery_time(tmp_path: Path, recorder: Recorder) -> None:
    runs = []
    with recorder.measure() as m:
        for i in range(RUNS):
            d = tmp_path / f"run{i}"
            d.mkdir()
            runs.append(_one_run(d))
    detect = [r["detect_s"] for r in runs]
    classify = [r["classify_call_s"] for r in runs]
    recorder.add(
        "worker_recovery",
        None,
        runs=runs,
        lease_s=LEASE_S,
        heartbeat_s=HEARTBEAT_S,
        poll_s=POLL_S,
        detect_s={"min": min(detect), "median": statistics.median(detect), "max": max(detect)},
        classify_call_s={"min": min(classify), "max": max(classify)},
        verdict="recovery-required",
        wall_s=round(m.wall_s, 3),
        cpu_s=round(m.cpu_s, 3),
    )
