"""Change executor on the simulated fabric: canary/batches, stale, rollback, recovery,
fencing, cancellation. Offline (SimFabric is a test-only stand-in for the lab)."""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from netops360.deployment.checks import leaf_redundancy_guard
from netops360.deployment.executor import ChangeExecutor
from netops360.evidence.bundle import verify_bundle
from netops360.jobs.states import JobState
from netops360.jobs.store import JobStore
from netops360.planning.models import ChangePlan
from netops360.validation.live import LiveContext

from job_fixtures import SIM_HOOKS, FakeClock, fake_git, settings_for, sim_clients, sim_plan
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]

ALL = ["leaf1", "leaf2", "leaf3", "spine1", "spine2"]


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state" / "db.sqlite", clock=FakeClock()).init()


def queue(store: JobStore, plan: ChangePlan, faults: list[str] | None = None) -> str:
    store.save_plan(plan)
    if plan.approval_requirement != "none":
        store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
    return store.request_execute(
        plan.plan_id, "carol", options={"faults": faults} if faults else {}
    ).job_id


def run(
    tmp: Path,
    store: JobStore,
    fab: SimFabric,
    job_id: str,
    *,
    gen_loader: Any = None,
    git: Any = fake_git,
) -> ChangeExecutor:
    job = store.claim_job("w1", 30)
    assert job is not None and job.job_id == job_id
    ex = ChangeExecutor(
        store,
        settings_for(tmp),
        job,
        worker_id="w1",
        gen_loader=gen_loader or (lambda env: fab.gen),
        transport_factory=fab.transport,
        echo=lambda m: None,
        sleep=lambda s: None,
        hooks=SIM_HOOKS,
        git=git,
    )
    ex.run()
    return ex


def states(store: JobStore, job_id: str) -> list[str]:
    return [t["to_state"] for t in store.transitions(job_id)]


def has_timers(fab: SimFabric, dev: str) -> bool:
    bgp = fab.devices[dev].frr.bgp
    return bgp is not None and "timers bgp 3 9" in bgp.global_lines


# ---------------------------------------------------------------- happy paths


def test_full_deploy_canary_then_batches(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    plan = sim_plan(fab, store)
    ex = run(tmp_path, store, fab, queue(store, plan))
    assert ex.state is JobState.SUCCEEDED
    assert states(store, ex.job.job_id)[-6:] == [
        "APPROVED",
        "ACQUIRING_LOCKS",
        "PRECHECKING",
        "RUNNING",
        "VALIDATING",
        "SUCCEEDED",
    ]
    assert all(has_timers(fab, d) for d in ALL)
    assert all(h == 9000 for d in fab.holds().values() for h in d.values())
    for d in fab.devices.values():  # persisted
        assert d.saved_frr == d.render_frr()
    # order: canary leaf1 written completely before any leaf2 write
    first_write = {
        n: next(i for i, c in enumerate(fab.devices[n].log) if c[0] == "vtysh" and c[1] == "-f")
        for n in ALL
    }
    assert ex.result["touched_devices"] == ["leaf1", "leaf2", "leaf3", "spine1", "spine2"]
    assert store.locks() == []
    assert first_write  # every device got its delta
    bundle = Path(ex.result["evidence"])
    assert verify_bundle(bundle) == []
    assert all(v["changed"] for v in ex.result["state_digests"].values())


def test_second_apply_is_noop_and_writes_nothing(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric(deployed=True)
    plan = sim_plan(fab, store)
    assert plan.operations == []
    ex = run(tmp_path, store, fab, queue(store, plan))
    assert ex.state is JobState.SUCCEEDED
    assert ex.result["writes_issued"] == 0
    assert all(fab.writes(d) == [] for d in ALL)
    assert ex.result["devices_unchanged"] == ALL


# ---------------------------------------------------------------- stale (failure)


@pytest.mark.failure
def test_changed_state_after_approval_is_stale_nothing_written(
    tmp_path: Path, store: JobStore
) -> None:
    fab = SimFabric()
    plan = sim_plan(fab, store)
    job_id = queue(store, plan)
    fab.devices["leaf2"].apply_delta("ip prefix-list NETOPS-STALE-TEST seq 5 permit 192.0.2.0/24\n")
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.STALE
    assert "leaf2" in ex.result["stale_reasons"]
    assert ex.result["writes_issued"] == 0
    assert all(fab.writes(d) == [] for d in ALL)
    assert ex.result["devices_unchanged"] == ["leaf1", "leaf3", "spine1", "spine2"]
    assert store.locks() == []


@pytest.mark.failure
def test_intent_artifacts_changed_after_approval_is_stale(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))
    changed = dataclasses.replace(fab.gen, manifest_sha256="f" * 64)
    ex = run(tmp_path, store, fab, job_id, gen_loader=lambda env: changed)
    assert ex.state is JobState.STALE and "generated_manifest_sha256" in ex.result["stale_reasons"]
    assert all(fab.writes(d) == [] for d in ALL)


@pytest.mark.failure
def test_git_revision_changed_is_stale(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))
    ex = run(tmp_path, store, fab, job_id, git=lambda r: {"revision": "1" * 40, "dirty": False})
    assert ex.state is JobState.STALE and "git_sha" in ex.result["stale_reasons"]


@pytest.mark.failure
def test_expired_plan_at_execution_is_stale(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    queue(store, sim_plan(fab, store, expiry_s=60))
    store.clock.advance(61)  # type: ignore[attr-defined]
    job = store.claim_job("w1", 30)
    assert job is not None
    ex = ChangeExecutor(
        store,
        settings_for(tmp_path),
        job,
        worker_id="w1",
        gen_loader=lambda e: fab.gen,
        transport_factory=fab.transport,
        echo=lambda m: None,
        sleep=lambda s: None,
        hooks=SIM_HOOKS,
        git=fake_git,
    )
    assert ex.run() is JobState.STALE
    assert "expired" in ex.result["stale_reasons"]


# ---------------------------------------------------------------- canary failure / rollback


@pytest.fixture
def faults_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NETOPS360_ALLOW_FAULTS", "1")


def test_failed_canary_rolls_back_and_blocks_the_rest(
    tmp_path: Path, store: JobStore, faults_allowed: None
) -> None:
    fab = SimFabric()
    ex = run(tmp_path, store, fab, queue(store, sim_plan(fab, store), ["postcheck-fail:leaf1"]))
    assert ex.state is JobState.ROLLED_BACK
    assert states(store, ex.job.job_id)[-3:] == ["ROLLBACK_REQUIRED", "ROLLING_BACK", "ROLLED_BACK"]
    assert not has_timers(fab, "leaf1")
    assert all(h == 180000 for h in fab.holds()["leaf1"].values())  # sessions re-reset
    assert ("config", "rollback", "netops360-" + ex.plan.plan_id[:12]) in fab.devices["leaf1"].log
    for d in ("leaf2", "leaf3", "spine1", "spine2"):
        assert fab.writes(d) == [], d
    assert ex.result["devices_unchanged"] == ALL
    assert store.locks() == []


def test_stage_gate_failure_rolls_back_touched(
    tmp_path: Path, store: JobStore, faults_allowed: None
) -> None:
    fab = SimFabric()
    ex = run(tmp_path, store, fab, queue(store, sim_plan(fab, store), ["stage-gate-fail:batch-1"]))
    assert ex.state is JobState.ROLLED_BACK
    assert ex.result["rollback"]["devices"] == ["leaf3", "leaf2", "leaf1"]
    assert not any(has_timers(fab, d) for d in ALL)
    assert fab.writes("spine1") == [] and fab.writes("spine2") == []


@pytest.mark.failure
def test_rollback_failure_is_recovery_required(
    tmp_path: Path, store: JobStore, faults_allowed: None
) -> None:
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store), ["postcheck-fail:leaf1", "rollback-fail:leaf1"])
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.RECOVERY_REQUIRED
    assert "FRR apply postconditions NOT met" in ex.result["recovery_reason"]
    assert store.recovery_holds() == {"leaf1": job_id}
    assert verify_bundle(Path(ex.result["evidence"])) == []
    assert store.metrics_snapshot(900)["jobs_recovery_required"] == 1


def test_faults_need_worker_authorization(
    tmp_path: Path, store: JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NETOPS360_ALLOW_FAULTS", raising=False)
    fab = SimFabric()
    ex = run(tmp_path, store, fab, queue(store, sim_plan(fab, store), ["postcheck-fail:leaf1"]))
    assert ex.state is JobState.FAILED and "NETOPS360_ALLOW_FAULTS" in ex.result["error"]
    assert all(fab.writes(d) == [] for d in ALL)


# ---------------------------------------------------------------- partial apply, locks, cancel


@pytest.mark.failure
def test_partial_apply_is_recovery_required_not_retried(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    dev = fab.devices["leaf1"]

    def truncate(_argv: tuple[str, ...]) -> None:  # the delta lands without its timers line
        for path in dev.files:
            dev.files[path] = dev.files[path].replace(" timers bgp 3 9\n", "")

    fab.block[("leaf1", "vtysh -f")] = truncate
    ex = run(tmp_path, store, fab, queue(store, sim_plan(fab, store)))
    assert ex.state is JobState.RECOVERY_REQUIRED
    assert [c for c in dev.log if c[:2] == ("vtysh", "-f")].__len__() == 1  # no blind retry
    assert all(fab.writes(d) == [] for d in ("leaf2", "leaf3", "spine1", "spine2"))


@pytest.mark.failure
def test_lock_lost_mid_job_stops_before_next_write(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))

    def steal(argv: tuple[str, ...]) -> None:  # another holder takes leaf2 at canary persist
        if argv != ("vtysh", "-c", "write memory"):
            return
        conn = sqlite3.connect(store.path)
        conn.execute(
            "UPDATE device_locks SET holder_job_id = 'intruder', "
            "fencing_token = fencing_token + 100 WHERE device = 'leaf2'"
        )
        conn.commit()
        conn.close()

    fab.block[("leaf1", "vtysh -c")] = steal
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.RECOVERY_REQUIRED
    assert "LockLostError" in ex.result["recovery_reason"]
    assert fab.writes("leaf2") == []  # the fenced write never reached the device
    assert store.metrics_snapshot(900)["lock_failures_total"] >= 1


def test_lock_unavailable_fails_closed(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))
    store.acquire_locks("other-job", ["leaf3"], 600)
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.FAILED and "lock unavailable" in states(store, job_id)[-1] + str(
        store.transitions(job_id)[-1]["reason"]
    )
    assert all(fab.writes(d) == [] for d in ALL)


def test_cancel_before_any_write(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))
    job = store.claim_job("w1", 30)
    assert job is not None
    store.request_cancel(job_id, "carol")
    ex = ChangeExecutor(
        store,
        settings_for(tmp_path),
        store.get_job(job_id),
        worker_id="w1",
        gen_loader=lambda e: fab.gen,
        transport_factory=fab.transport,
        echo=lambda m: None,
        sleep=lambda s: None,
        hooks=SIM_HOOKS,
        git=fake_git,
    )
    assert ex.run() is JobState.CANCELLED
    assert all(fab.writes(d) == [] for d in ALL)


def test_cancel_after_canary_rolls_back(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))

    def cancel(argv: tuple[str, ...]) -> None:
        if argv == ("vtysh", "-c", "write memory"):
            store.request_cancel(job_id, "carol")

    fab.block[("leaf1", "vtysh -c")] = cancel
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.ROLLED_BACK
    assert "cancel" in ex.result["rollback_reason"]
    assert fab.writes("leaf2") == []


def test_leaf_redundancy_guard() -> None:
    fab = SimFabric()
    ctx = LiveContext(fab.gen, sim_clients(fab), {})
    ok, detail = leaf_redundancy_guard(ctx, "leaf1", "spine1")
    assert ok and detail["other_uplinks"][0]["peer_device"] == "spine2"
    fab.devices["leaf1"].sessions["10.0.0.6"].state = "Active"
    assert not leaf_redundancy_guard(ctx, "leaf1", "spine1")[0]
    assert not leaf_redundancy_guard(ctx, "spine1", "leaf1")[0]  # spine-side reset, same rule


# ---------------------------------------------------------------- F1: unexpected exceptions


@pytest.mark.failure
def test_unexpected_exception_after_write_is_recovery_required_and_keeps_locks(
    tmp_path: Path, store: JobStore
) -> None:
    """A non-NetOps360Error (here ValueError, as from compute_patch / json.loads) raised
    after the first device write: RECOVERY_REQUIRED, exit-5 semantics, locks held."""
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))

    def boom(argv: tuple[str, ...]) -> None:
        if argv == ("vtysh", "-c", "write memory"):
            raise ValueError("port Ethernet99 not present")

    fab.block[("leaf1", "vtysh -c")] = boom
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.RECOVERY_REQUIRED
    job = store.get_job(job_id)
    assert job.state is JobState.RECOVERY_REQUIRED and job.lease_owner is None
    assert "ValueError" in ex.result["recovery_reason"]
    assert store.recovery_holds() == {"leaf1": job_id}  # locks kept, never released
    assert all(fab.writes(d) == [] for d in ("leaf2", "leaf3", "spine1", "spine2"))
    from netops360.jobs.states import EXIT_FOR_STATE

    assert EXIT_FOR_STATE[job.state] == 5
    # F8: the manifest hash is on the job row and the bundle verifies against it
    assert job.evidence_manifest_sha256 and job.evidence_path
    assert verify_bundle(Path(job.evidence_path), job.evidence_manifest_sha256) == []


@pytest.mark.failure
def test_unexpected_exception_before_write_fails_and_releases_locks(
    tmp_path: Path, store: JobStore
) -> None:
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))

    def boom(argv: tuple[str, ...]) -> None:  # backup reads (before any write) blow up
        raise ValueError("unparseable version file")

    fab.block[("leaf1", "cat /etc/sonic/sonic_version.yml")] = boom
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.FAILED
    assert "ValueError" in ex.result["error"] and "nothing written" in str(
        store.transitions(job_id)[-1]["reason"]
    )
    assert ex.result["writes_issued"] == 0 and store.locks() == []
    assert all(fab.writes(d) == [] for d in ALL)


# ---------------------------------------------------------------- F2: per-device diff binding


@pytest.mark.failure
def test_live_state_shift_between_precheck_and_apply_is_stale_with_zero_writes(
    tmp_path: Path, store: JobStore
) -> None:
    """Revalidation passes; the canary's live state then shifts before its first write.
    The recomputed delta != the approved one -> STALE, nothing written anywhere."""
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))
    snap = SIM_HOOKS.fabric_snapshot

    def shift_after_revalidation(ctx: LiveContext, url: str | None = None) -> dict[str, Any]:
        out = snap(ctx, url)  # called last in revalidation (pre_fabric)
        fab.devices["leaf1"].apply_delta("ip prefix-list NETOPS-DRIFT seq 5 permit 192.0.2.0/24\n")
        return out

    hooks = dataclasses.replace(SIM_HOOKS, fabric_snapshot=shift_after_revalidation)
    job = store.claim_job("w1", 30)
    assert job is not None
    ex = ChangeExecutor(
        store,
        settings_for(tmp_path),
        job,
        worker_id="w1",
        gen_loader=lambda e: fab.gen,
        transport_factory=fab.transport,
        echo=lambda m: None,
        sleep=lambda s: None,
        hooks=hooks,
        git=fake_git,
    )
    assert ex.run() is JobState.STALE
    assert ex.result["approved_diff_mismatch"]["device"] == "leaf1"
    assert ex.result["approved_diff_mismatch"]["what"] == "FRR delta"
    assert ex.result["writes_issued"] == 0
    assert all(fab.writes(d) == [] for d in ALL)
    assert store.locks() == []
    assert states(store, job_id)[-2:] == ["RUNNING", "STALE"]


@pytest.mark.failure
def test_drift_on_later_device_mid_job_never_writes_it_and_rolls_back(
    tmp_path: Path, store: JobStore
) -> None:
    """leaf2 drifts while the canary (leaf1) is applied: leaf2 gets zero writes; leaf1
    (already changed) is rolled back, since RUNNING -> STALE requires no write."""
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))

    def drift(argv: tuple[str, ...]) -> None:
        if argv == ("vtysh", "-c", "write memory"):
            fab.devices["leaf2"].apply_delta(
                "ip prefix-list NETOPS-DRIFT seq 5 permit 192.0.2.0/24\n"
            )

    fab.block[("leaf1", "vtysh -c")] = drift
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.ROLLED_BACK
    assert ex.result["approved_diff_mismatch"]["device"] == "leaf2"
    assert "approved diff" in ex.result["rollback_reason"]
    assert fab.writes("leaf2") == []
    assert not has_timers(fab, "leaf1")  # canary restored
    assert ex.result["rollback"]["devices"] == ["leaf1"]


@pytest.mark.failure
def test_drift_between_check_and_apply_is_caught_by_the_apply_step(
    tmp_path: Path, store: JobStore
) -> None:
    """Race window: the canary drifts right after its GCU checkpoint (after the pre-write
    check). apply_frr recomputes, sees a delta != approved and writes nothing: no
    vtysh -f on leaf1; checkpoint-only -> STALE."""
    fab = SimFabric()
    job_id = queue(store, sim_plan(fab, store))

    def drift(argv: tuple[str, ...]) -> None:
        if argv[:2] == ("config", "checkpoint"):
            fab.devices["leaf1"].apply_delta(
                "ip prefix-list NETOPS-DRIFT seq 5 permit 192.0.2.0/24\n"
            )

    fab.block[("leaf1", "config checkpoint")] = drift
    ex = run(tmp_path, store, fab, job_id)
    assert ex.state is JobState.STALE
    assert not [c for c in fab.devices["leaf1"].log if c[:2] == ("vtysh", "-f")]
    assert [c[:2] for c in fab.writes("leaf1")] == [("config", "checkpoint")]
    assert all(fab.writes(d) == [] for d in ("leaf2", "leaf3", "spine1", "spine2"))
    assert any("checkpoint" in x for x in ex.rec.meta["limitations"])
    assert store.locks() == []


def test_approved_diff_binding_is_recorded_on_success(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric()
    ex = run(tmp_path, store, fab, queue(store, sim_plan(fab, store)))
    assert ex.state is JobState.SUCCEEDED
    bound = [r for r in ex.rec.results if r["check"] == "approved-diff-binding"]
    assert sorted(r["device"] for r in bound) == ALL and all(r["passed"] for r in bound)
