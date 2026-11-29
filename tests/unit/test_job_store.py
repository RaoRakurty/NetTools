"""SQLite job store: immutable plans, bound single-use approvals, fencing, idempotency."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from netops360.jobs.states import JobState
from netops360.jobs.store import (
    ApprovalError,
    ApprovalExpiredError,
    JobStore,
    LeaseLostError,
    LockLostError,
    LockUnavailableError,
    ReplayError,
    StoreError,
    TamperError,
)
from netops360.planning.models import canonical_json, sha256_of

from job_fixtures import FakeClock, make_plan

pytestmark = [pytest.mark.unit, pytest.mark.offline]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(tmp_path: Path, clock: FakeClock) -> JobStore:
    return JobStore(tmp_path / "db.sqlite", clock=clock).init()


def approve(store: JobStore, plan_id: str, digest: str, who: str = "bob", **kw: object) -> object:
    kw.setdefault("ttl_s", 600)
    return store.approve(plan_id, digest, who, **kw)  # type: ignore[arg-type]


# ---------------------------------------------------------------- digests


def test_canonical_json_is_order_and_whitespace_independent() -> None:
    assert canonical_json({"b": 1, "a": [1, 2]}) == b'{"a":[1,2],"b":1}'
    assert sha256_of({"x": 1, "y": 2}) == sha256_of({"y": 2, "x": 1})


def test_plan_digest_stable_and_sensitive() -> None:
    p1, p2 = make_plan(), make_plan()
    assert p1.digest == p2.digest == p1.compute_digest()
    assert p1.verify()
    for field, value in (
        ("creator", "mallory"),
        ("targets", ["leaf1", "leaf2"]),
        ("risk", "low"),
        ("expires_at", "2030-01-01T00:00:00.000Z"),
        ("current_state_snapshot_digest", "f" * 64),
    ):
        changed = p1.model_copy(update={field: value})
        assert not changed.verify(), field
        assert changed.compute_digest() != p1.digest, field


def test_save_and_read_plan_verifies_digest(store: JobStore) -> None:
    plan = make_plan()
    job = store.save_plan(plan)
    assert job.state is JobState.WAITING_APPROVAL
    assert store.get_plan(plan.plan_id) == plan
    states = [t["to_state"] for t in store.transitions(job.job_id)]
    assert states == ["CREATED", "PLANNED", "WAITING_APPROVAL"]


def test_noop_plan_needs_no_approval(store: JobStore) -> None:
    job = store.save_plan(make_plan(ops=False))
    assert job.state is JobState.APPROVED


def test_unsealed_plan_refused(store: JobStore) -> None:
    with pytest.raises(TamperError):
        store.save_plan(make_plan().model_copy(update={"digest": "0" * 64}))


def test_plan_rows_are_immutable(store: JobStore) -> None:
    plan = make_plan()
    store.save_plan(plan)
    conn = sqlite3.connect(store.path)
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute("UPDATE plans SET creator = 'x'")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute("DELETE FROM plans")


def test_tampering_detected_on_read(store: JobStore) -> None:
    plan = make_plan()
    store.save_plan(plan)
    conn = sqlite3.connect(store.path)  # an attacker with file access drops the trigger
    conn.execute("DROP TRIGGER plans_immutable")
    body = conn.execute("SELECT body_json FROM plans").fetchone()[0]
    conn.execute("UPDATE plans SET body_json = ?", (body.replace('"medium"', '"low"'),))
    conn.commit()
    with pytest.raises(TamperError, match="FAILED digest verification"):
        store.get_plan(plan.plan_id)
    with pytest.raises(TamperError):
        approve(store, plan.plan_id, plan.digest)


def test_append_only_tables(store: JobStore) -> None:
    job = store.save_plan(make_plan())
    store.add_step(job.job_id, "x", "ok")
    conn = sqlite3.connect(store.path)
    for table in ("job_transitions", "audit_events", "job_steps"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"UPDATE {table} SET at = 'x'")  # noqa: S608
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"DELETE FROM {table}")  # noqa: S608


def test_forbidden_transition_refused(store: JobStore) -> None:
    from netops360.jobs.states import TransitionError

    job = store.save_plan(make_plan())
    with pytest.raises(TransitionError):
        store.transition(job.job_id, JobState.RUNNING, "x")
    assert store.get_job(job.job_id).state is JobState.WAITING_APPROVAL


# ---------------------------------------------------------------- approvals


def test_approval_binds_digest(store: JobStore) -> None:
    plan = make_plan()
    store.save_plan(plan)
    with pytest.raises(ApprovalError, match="does not match"):
        approve(store, plan.plan_id, "0" * 64)
    a = approve(store, plan.plan_id, plan.digest)
    assert a.plan_digest == plan.digest  # type: ignore[attr-defined]
    assert store.job_for_plan(plan.plan_id).state is JobState.APPROVED


def test_self_approval_refused_by_default_and_flagged_when_allowed(store: JobStore) -> None:
    plan = make_plan(creator="alice")
    store.save_plan(plan)
    with pytest.raises(ApprovalError, match="self-approval refused"):
        approve(store, plan.plan_id, plan.digest, who="alice")
    assert store.pin_self_approval_policy(True, "api", "api profile lab")
    assert not store.pin_self_approval_policy(True, "api", "api profile lab")  # unchanged
    a = approve(store, plan.plan_id, plan.digest, who="alice")
    assert a.self_approved  # type: ignore[attr-defined]
    ev = [e for e in store.audit_events(plan.plan_id) if e["action"] == "plan.approve"]
    assert ev[0]["outcome"] == "refused"
    assert ev[-1]["detail"]["audit_flag"] == "SELF_APPROVAL"
    pol = [e for e in store.audit_events() if e["action"] == "policy.self-approval"]
    assert len(pol) == 1 and pol[0]["detail"]["after"] is True


def test_failed_prechecks_block_approval(store: JobStore) -> None:
    plan = make_plan(prechecks_pass=False)
    store.save_plan(plan)
    with pytest.raises(ApprovalError, match="prechecks failed"):
        approve(store, plan.plan_id, plan.digest)


def test_expired_plan_cannot_be_approved(store: JobStore, clock: FakeClock) -> None:
    plan = make_plan(expiry_s=60)
    store.save_plan(plan)
    clock.advance(61)
    with pytest.raises(ApprovalError, match="expired"):
        approve(store, plan.plan_id, plan.digest)
    assert store.job_for_plan(plan.plan_id).state is JobState.STALE


def test_approval_expiry_capped_and_enforced(store: JobStore, clock: FakeClock) -> None:
    plan = make_plan(expiry_s=600)
    store.save_plan(plan)
    a = approve(store, plan.plan_id, plan.digest, ttl_s=10_000)
    assert a.expires_at == plan.expires_at  # type: ignore[attr-defined]
    clock.advance(601)
    with pytest.raises(ApprovalExpiredError):
        store.request_execute(plan.plan_id, "carol")
    assert store.get_approval(a.approval_id).consumed_at is None  # type: ignore[attr-defined]


def test_short_approval_expires_before_plan(store: JobStore, clock: FakeClock) -> None:
    plan = make_plan()
    store.save_plan(plan)
    approve(store, plan.plan_id, plan.digest, ttl_s=5)
    clock.advance(6)
    with pytest.raises(ApprovalExpiredError):
        store.request_execute(plan.plan_id, "carol")


def test_replayed_approval_rejected(store: JobStore) -> None:
    plan = make_plan()
    store.save_plan(plan)
    a = approve(store, plan.plan_id, plan.digest)
    job = store.request_execute(plan.plan_id, "carol")
    assert job.approval_id == a.approval_id  # type: ignore[attr-defined]
    assert store.get_approval(a.approval_id).consumed_by_job == job.job_id  # type: ignore[attr-defined]
    with pytest.raises(ReplayError):
        store.request_execute(plan.plan_id, "carol")
    conn = sqlite3.connect(store.path)
    with pytest.raises(sqlite3.IntegrityError, match="single-use"):
        conn.execute("UPDATE approvals SET consumed_at = NULL")


def test_execute_without_approval_refused(store: JobStore) -> None:
    plan = make_plan()
    store.save_plan(plan)
    with pytest.raises(ApprovalError, match="not APPROVED"):
        store.request_execute(plan.plan_id, "carol")


def test_execute_idempotency_key(store: JobStore) -> None:
    plan = make_plan()
    store.save_plan(plan)
    approve(store, plan.plan_id, plan.digest)
    j1 = store.request_execute(plan.plan_id, "carol", idempotency_key="key-00000001")
    j2 = store.request_execute(plan.plan_id, "carol", idempotency_key="key-00000001")
    assert j1.job_id == j2.job_id
    other = make_plan(plan_id="b" * 32)
    store.save_plan(other)
    approve(store, other.plan_id, other.digest)
    with pytest.raises(ReplayError, match="different plan"):
        store.request_execute(other.plan_id, "carol", idempotency_key="key-00000001")


def test_plan_request_key_idempotent(store: JobStore) -> None:
    j1 = store.save_plan(make_plan(), request_key="req-1")
    j2 = store.save_plan(make_plan(plan_id="c" * 32), request_key="req-1")
    assert j1.job_id == j2.job_id
    assert len(store.list_plans()) == 1


def test_cancel_before_execution(store: JobStore) -> None:
    plan = make_plan()
    job = store.save_plan(plan)
    assert store.request_cancel(job.job_id, "x").state is JobState.CANCELLED


def test_expire_plans_sweep(store: JobStore, clock: FakeClock) -> None:
    job = store.save_plan(make_plan(expiry_s=60))
    clock.advance(120)
    assert store.expire_plans() == [job.job_id]
    assert store.get_job(job.job_id).state is JobState.STALE


# ---------------------------------------------------------------- lease, locks, fencing


def queued(store: JobStore, plan_id: str = "a" * 32, targets: list[str] | None = None) -> str:
    plan = make_plan(plan_id=plan_id, targets=targets or ["leaf1", "spine1"])
    store.save_plan(plan)
    approve(store, plan.plan_id, plan.digest)
    return store.request_execute(plan.plan_id, "carol").job_id


def test_claim_lease_heartbeat_and_loss(store: JobStore, clock: FakeClock) -> None:
    job_id = queued(store)
    job = store.claim_job("w1", lease_s=30)
    assert job is not None and job.job_id == job_id
    assert store.claim_job("w2", lease_s=30) is None  # leased
    assert store.heartbeat(job_id, "w1", 30, 60)
    store.assert_lease(job_id, "w1")
    clock.advance(31)
    assert not store.heartbeat(job_id, "w1", 30, 60)
    with pytest.raises(LeaseLostError):
        store.assert_lease(job_id, "w1")
    with pytest.raises(LeaseLostError):
        store.transition(job_id, JobState.ACQUIRING_LOCKS, "w1", lease_owner="w1")


def test_lock_ordering_all_or_nothing(store: JobStore) -> None:
    j1 = queued(store, "a" * 32, ["leaf2"])
    j2 = queued(store, "b" * 32, ["leaf1", "leaf2", "spine1"])
    store.acquire_locks(j1, ["leaf2"], 60)
    with pytest.raises(LockUnavailableError, match="leaf2"):
        store.acquire_locks(j2, ["spine1", "leaf2", "leaf1"], 60)
    held = {r["device"]: r["holder_job_id"] for r in store.locks()}
    assert held == {"leaf2": j1}  # no partial acquisition (leaf1 sorted first, rolled back)
    assert store.metrics_snapshot(900)["lock_failures_total"] == 1


def test_fencing_tokens_monotonic_and_stale_token_rejected(
    store: JobStore, clock: FakeClock
) -> None:
    j1 = queued(store, "a" * 32, ["leaf1"])
    j2 = queued(store, "b" * 32, ["leaf1"])
    t1 = store.acquire_locks(j1, ["leaf1"], 60)["leaf1"]
    store.check_fence("leaf1", j1, t1)
    clock.advance(61)  # j1's lock expired (e.g. stalled worker) -> j2 takes it
    with pytest.raises(LockLostError):
        store.check_fence("leaf1", j1, t1)
    t2 = store.acquire_locks(j2, ["leaf1"], 60)["leaf1"]
    assert t2 > t1
    with pytest.raises(LockLostError):  # the stale holder can never write again
        store.check_fence("leaf1", j1, t1)
    store.check_fence("leaf1", j2, t2)
    conn = sqlite3.connect(store.path)
    with pytest.raises(sqlite3.IntegrityError, match="increase"):
        conn.execute("UPDATE fencing_counter SET value = 1")


def test_recovery_hold_blocks_new_locks_until_resolved(store: JobStore) -> None:
    j1 = queued(store, "a" * 32, ["leaf1", "leaf2"])
    store.acquire_locks(j1, ["leaf1", "leaf2"], 60)
    store.hold_for_recovery(j1, ["leaf1"])
    assert store.recovery_holds() == {"leaf1": j1}
    assert {r["device"] for r in store.locks()} == {"leaf1"}  # untouched leaf2 released
    j2 = queued(store, "b" * 32, ["leaf1"])
    with pytest.raises(LockUnavailableError, match="RECOVERY"):
        store.acquire_locks(j2, ["leaf1"], 60)
    with pytest.raises(StoreError, match="not RECOVERY_REQUIRED"):  # only that state
        store.resolve_recovery(j1, "admin", "redeployed leaf1")
    assert store.claim_job("w1", 30) is not None
    for st in (JobState.ACQUIRING_LOCKS, JobState.PRECHECKING, JobState.RUNNING):
        store.transition(j1, st, "w1", lease_owner="w1")
    store.transition(j1, JobState.RECOVERY_REQUIRED, "w1", "uncertain write")
    assert store.resolve_recovery(j1, "admin", "redeployed leaf1") == ["leaf1"]
    store.acquire_locks(j2, ["leaf1"], 60)
    assert any(e["action"] == "recovery.resolve" for e in store.audit_events(j1))


def test_orphan_detection_and_take_over(store: JobStore, clock: FakeClock) -> None:
    job_id = queued(store)
    store.claim_job("w1", 30)
    store.transition(job_id, JobState.ACQUIRING_LOCKS, "w1", lease_owner="w1")
    assert store.orphaned_jobs() == []
    clock.advance(31)
    assert [j.job_id for j in store.orphaned_jobs()] == [job_id]
    assert store.take_over(job_id, "w2", 30).lease_owner == "w2"
    with pytest.raises(LeaseLostError):
        store.take_over(job_id, "w3", 30)


def test_metrics_snapshot(store: JobStore, clock: FakeClock) -> None:
    job_id = queued(store)
    store.claim_job("w1", 30)
    store.register_worker("w1")
    store.transition(job_id, JobState.ACQUIRING_LOCKS, "w1")
    store.acquire_locks(job_id, ["leaf1"], 60)
    m = store.metrics_snapshot(900)
    assert m["jobs_by_state"]["ACQUIRING_LOCKS"] == 1
    assert m["active_locks"] == 1 and m["jobs_stuck"] == 0
    assert m["worker_heartbeat"] > 0
    clock.advance(31)
    assert store.metrics_snapshot(900)["jobs_stuck"] == 1


def test_digest_covers_persisted_body_so_schema_additions_do_not_break_old_plans(
    store: JobStore,
) -> None:
    import json

    body = make_plan(plan_id="d" * 32).model_dump(mode="json")
    for d in body["diff"].values():
        d.pop("unsaved")  # a plan persisted before DeviceDiff.unsaved existed
    body.pop("digest")
    digest = sha256_of(body)
    body["digest"] = digest
    conn = sqlite3.connect(store.path)
    conn.execute(
        "INSERT INTO plans (plan_id, digest, environment, creator, created_at, expires_at, "
        "body_json) VALUES (?,?,?,?,?,?,?)",
        (
            "d" * 32,
            digest,
            "full",
            "alice",
            body["created_at"],
            body["expires_at"],
            json.dumps(body),
        ),
    )
    conn.commit()
    assert store.get_plan("d" * 32).digest == digest
