"""Hardening gaps 3 and 4: read-only lock visibility and safe RECOVERY_REQUIRED
resolution (validate devices or --force --reason; job stays terminal, annotated;
only unresolved jobs count towards netops_jobs_recovery_required)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from netops360.cli import change as change_cli
from netops360.cli.app import app
from netops360.config import Settings
from netops360.deployment.recovery import (
    RecoveryRefusedError,
    device_recovery_checks,
    recovery_devices,
    resolve,
)
from netops360.jobs.states import JobState
from netops360.jobs.store import JobStore, StoreError
from netops360.validation.live import CheckResult

from job_fixtures import FakeClock, make_plan, settings_for, sim_clients
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]

runner = CliRunner()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return settings_for(tmp_path)


@pytest.fixture
def store(settings: Settings, clock: FakeClock) -> JobStore:
    return JobStore(settings.db, clock=clock).init()


def recovery_job(
    store: JobStore, plan_id: str = "a" * 32, targets: tuple[str, ...] = ("leaf1",)
) -> str:
    plan = make_plan(plan_id=plan_id, targets=list(targets))
    store.save_plan(plan)
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
    job_id = store.request_execute(plan.plan_id, "carol").job_id
    assert store.claim_job("w1", 30) is not None
    store.transition(job_id, JobState.ACQUIRING_LOCKS, "w1", lease_owner="w1")
    store.acquire_locks(job_id, list(targets), 60)
    store.transition(job_id, JobState.PRECHECKING, "w1", lease_owner="w1")
    store.transition(job_id, JobState.RUNNING, "w1", lease_owner="w1")
    store.transition(job_id, JobState.RECOVERY_REQUIRED, "w1", "uncertain write")
    store.hold_for_recovery(job_id, list(targets))
    return job_id


def ok_checks(devices: list[str]) -> tuple[list[CheckResult], str | None]:
    return [CheckResult(n, d, True) for d in devices for n in ("a", "b")], "/ev/ok"


def bad_checks(devices: list[str]) -> tuple[list[CheckResult], str | None]:
    return [CheckResult("running-vs-intended", devices[0], False)], "/ev/bad"


def unresolved(store: JobStore) -> int:
    return int(store.metrics_snapshot(600)["jobs_recovery_required"])


# ------------------------------------------------------------------ locks (gap 3)


def test_lock_view_classifies_held_expired_and_recovery(store: JobStore, clock: FakeClock) -> None:
    held = recovery_job(store)
    plan = make_plan(plan_id="b" * 32, targets=["leaf2"])
    store.save_plan(plan)
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
    j2 = store.request_execute(plan.plan_id, "carol").job_id
    store.acquire_locks(j2, ["leaf2"], 60)
    rows = {r["device"]: r for r in store.lock_view()}
    assert rows["leaf1"]["status"] == "recovery-hold" and rows["leaf1"]["expires_at"] is None
    assert rows["leaf1"]["holder_job_id"] == held
    assert rows["leaf1"]["holder_state"] == "RECOVERY_REQUIRED"
    assert rows["leaf2"]["status"] == "held" and rows["leaf2"]["fencing_token"] > 0
    clock.advance(61)
    assert {r["device"]: r["status"] for r in store.lock_view()}["leaf2"] == "expired"


def test_cli_locks_list(
    monkeypatch: pytest.MonkeyPatch, store: JobStore, settings: Settings
) -> None:
    monkeypatch.setattr(change_cli, "settings_for", lambda profile: settings)
    monkeypatch.setattr(change_cli, "os_user", lambda: "ops")  # CLI identity = OS user
    job = recovery_job(store)
    r = runner.invoke(app, ["locks", "list"])
    assert r.exit_code == 0, r.output
    assert "leaf1" in r.output and job in r.output and "recovery-hold" in r.output
    r = runner.invoke(app, ["locks", "list", "--json"])
    rows = json.loads(r.output)
    assert rows[0]["device"] == "leaf1" and rows[0]["recovery_hold"] is True


# ------------------------------------------------------------------ resolution (gap 4)


def test_validated_resolution_releases_and_annotates(store: JobStore) -> None:
    job_id = recovery_job(store)
    assert unresolved(store) == 1
    res = resolve(store, job_id, "ops", "verified equals backup", run_checks=ok_checks)
    assert res.mode == "validated" and res.released == ["leaf1"]
    job = store.get_job(job_id)
    assert job.state is JobState.RECOVERY_REQUIRED  # stays terminal
    assert job.recovery_resolved_by == "ops" and job.recovery_resolved_at
    assert job.recovery_resolution is not None
    assert job.recovery_resolution["mode"] == "validated"
    assert job.recovery_resolution["evidence"] == "/ev/ok"
    assert store.recovery_holds() == {}
    assert unresolved(store) == 0  # the alert clears
    ev = [e for e in store.audit_events(job_id) if e["action"] == "recovery.resolve"]
    assert ev[0]["outcome"] == "ok"
    with pytest.raises(StoreError, match="already resolved"):
        resolve(store, job_id, "ops", "again", run_checks=ok_checks)


def test_failed_validation_refuses_and_keeps_locks(store: JobStore) -> None:
    job_id = recovery_job(store)
    with pytest.raises(RecoveryRefusedError, match="locks retained"):
        resolve(store, job_id, "ops", "looked fine", run_checks=bad_checks)
    assert store.recovery_holds() == {"leaf1": job_id}
    assert store.get_job(job_id).recovery_resolved_at is None
    assert unresolved(store) == 1
    ev = [e for e in store.audit_events(job_id) if e["action"] == "recovery.resolve"]
    assert ev[0]["outcome"] == "refused"


def test_validation_error_is_fail_closed(store: JobStore) -> None:
    job_id = recovery_job(store)

    def boom(devices: list[str]) -> tuple[list[CheckResult], str | None]:
        raise RuntimeError("lab not running")

    with pytest.raises(RecoveryRefusedError, match="lab not running"):
        resolve(store, job_id, "ops", "n", run_checks=boom)
    res = resolve(
        store, job_id, "ops", "node dead; redeploying", run_checks=boom, force=True, reason="dead"
    )
    assert res.mode == "forced"
    assert res.record["validation_error"] == "RuntimeError: lab not running"


def test_forced_resolution_requires_reason_and_is_flagged(store: JobStore) -> None:
    job_id = recovery_job(store)
    with pytest.raises(ValueError, match="--reason"):
        resolve(store, job_id, "ops", "n", run_checks=bad_checks, force=True)
    res = resolve(
        store, job_id, "ops", "mixed state", run_checks=bad_checks, force=True, reason="converge"
    )
    assert res.mode == "forced" and res.released == ["leaf1"]
    rec = store.get_job(job_id).recovery_resolution or {}
    assert rec["reason"] == "converge" and rec["failed_checks"] == ["leaf1:running-vs-intended"]
    ev = next(e for e in store.audit_events(job_id) if e["action"] == "recovery.resolve")
    assert ev["detail"]["audit_flag"] == "FORCED_RECOVERY_RESOLUTION"


def test_refuses_jobs_not_in_recovery(store: JobStore) -> None:
    plan = make_plan(plan_id="c" * 32)
    job_id = store.save_plan(plan).job_id
    with pytest.raises(StoreError, match="not RECOVERY_REQUIRED"):
        resolve(store, job_id, "ops", "n", run_checks=ok_checks)
    with pytest.raises(StoreError, match="not RECOVERY_REQUIRED"):
        store.resolve_recovery(job_id, "ops", "n")


def test_recovery_devices_union(store: JobStore) -> None:
    job_id = recovery_job(store, targets=("leaf1", "spine1"))
    assert recovery_devices(store, store.get_job(job_id)) == ["leaf1", "spine1"]


def test_device_checks_on_simulated_fabric() -> None:
    fab = SimFabric(deployed=True)
    sw = sim_clients(fab)
    results = device_recovery_checks(fab.gen, sw, ["leaf1", "spine1"])
    assert {r.name for r in results} == {
        "services-running",
        "running-vs-intended",
        "bgp-established",
    }
    assert all(r.passed for r in results), [r for r in results if not r.passed]
    fab.devices["leaf1"].config_db["PORT"]["Ethernet0"]["admin_status"] = "down"
    bad = [r for r in device_recovery_checks(fab.gen, sw, ["leaf1"]) if not r.passed]
    assert [r.name for r in bad] == ["running-vs-intended"]
    unknown = device_recovery_checks(fab.gen, sw, ["nope"])
    assert unknown[0].passed is False


def test_cli_resolve_exit_codes(
    monkeypatch: pytest.MonkeyPatch, store: JobStore, settings: Settings
) -> None:
    monkeypatch.setattr(change_cli, "settings_for", lambda profile: settings)
    monkeypatch.setattr(change_cli, "os_user", lambda: "ops")  # CLI identity = OS user
    job_id = recovery_job(store)
    results: dict[str, Any] = {"ok": False}

    def fake(_s: Settings, _env: str, devices: list[str]) -> tuple[list[CheckResult], str]:
        return [CheckResult("running-vs-intended", devices[0], results["ok"])], "/ev"

    monkeypatch.setattr(change_cli, "_recovery_checks", fake)
    base = ["recovery", "resolve", job_id, "--note", "checked", "--actor", "ops"]
    r = runner.invoke(app, base)
    assert r.exit_code == 4, r.output
    assert "REFUSED" in r.output and "locks retained" in r.output
    r = runner.invoke(app, [*base, "--force"])
    assert r.exit_code == 2, r.output  # --force needs --reason
    results["ok"] = True
    r = runner.invoke(app, base)
    assert r.exit_code == 0, r.output
    assert "recovery resolved (validated)" in r.output and "['leaf1']" in r.output
    r = runner.invoke(app, ["jobs", "show", job_id])
    assert "recovery resolved" in r.output and "(validated): checked" in r.output
    r = runner.invoke(app, base)
    assert r.exit_code == 2  # already resolved


def test_cli_forced_resolution(
    monkeypatch: pytest.MonkeyPatch, store: JobStore, settings: Settings
) -> None:
    monkeypatch.setattr(change_cli, "settings_for", lambda profile: settings)
    monkeypatch.setattr(change_cli, "os_user", lambda: "ops")  # CLI identity = OS user
    job_id = recovery_job(store)
    monkeypatch.setattr(
        change_cli,
        "_recovery_checks",
        lambda s, e, d: ([CheckResult("bgp-established", d[0], False)], "/ev"),
    )
    r = runner.invoke(
        app,
        ["recovery", "resolve", job_id, "--note", "n", "--force", "--reason", "node dead"],
    )
    assert r.exit_code == 0, r.output
    assert "[AUDIT FLAG: FORCED_RECOVERY_RESOLUTION]" in r.output
    r = runner.invoke(app, ["jobs", "show", job_id])
    assert "FORCED_RECOVERY_RESOLUTION" in r.output


def test_old_schema_db_is_migrated(tmp_path: Path) -> None:
    db = tmp_path / "old.sqlite"
    JobStore(db).init()
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE jobs DROP COLUMN recovery_resolution_json")
    conn.execute("ALTER TABLE jobs DROP COLUMN recovery_resolved_by")
    conn.close()
    JobStore(db).init()
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    conn.close()
    assert {"recovery_resolved_by", "recovery_resolution_json"} <= cols
