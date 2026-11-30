"""Slice G remediation through the Slice D pipeline on the simulated fabric:
incident -> diagnosis -> immutable remediation plan -> approval bound to the digest ->
worker (fenced locks, revalidation, one bounded action, validation) -> RESOLVED ->
CLOSED. Failure modes: replayed approval/execute, self-approval, STALE on self-heal,
maintenance window, lock conflicts in both directions, refused causes, auto flag."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from incident_fixtures import alert, ingest, link_fault_alerts, payload
from netops360.config import Settings
from netops360.evidence.bundle import EvidenceRecorder, verify_bundle
from netops360.incidents.service import IncidentService, reconcile_all
from netops360.jobs.states import JobState
from netops360.jobs.store import ApprovalError, JobStore, ReplayError
from netops360.jobs.worker import Worker
from netops360.lab.generated import GeneratedEnv
from netops360.sonic.client import SonicClient
from netops360.transports.base import RecordingTransport

from job_fixtures import SIM_HOOKS, FakeClock, fake_git, settings_for, sim_plan
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline, pytest.mark.failure]


class Env:
    def __init__(self, tmp: Path, **over: Any) -> None:
        over.setdefault("incident_auto_diagnose", False)
        self.settings: Settings = settings_for(tmp, **over)
        self.fab = SimFabric(deployed=True)
        self.store = JobStore(self.settings.db, clock=FakeClock()).init()

        def switches(gen: GeneratedEnv, rec: EvidenceRecorder | None) -> dict[str, SonicClient]:
            out = {}
            for n in self.fab.devices:
                t = self.fab.transport(gen, n)
                out[n] = SonicClient(RecordingTransport(t, rec.record_command) if rec else t)
            return out

        self.svc = IncidentService(
            self.store,
            self.settings,
            gen_loader=lambda e: self.fab.gen,
            switch_factory=switches,
            git=fake_git,
        )
        self.inc = self.svc.inc
        self.hooks = SIM_HOOKS

    def worker(self, wid: str = "w1", hooks: Any = None) -> Worker:
        return Worker(
            self.store,
            self.settings,
            worker_id=wid,
            transport_factory=self.fab.transport,
            gen_loader=lambda e: self.fab.gen,
            echo=lambda m: None,
            sleep=lambda s: None,
            hooks=hooks or self.hooks,
            git=fake_git,
        )

    def port_down(self, dev: str = "leaf1", port: str = "Ethernet0") -> None:
        self.fab.devices[dev].config_db["PORT"][port]["admin_status"] = "down"
        self.fab.refresh()

    def incident(self, alerts: list[dict[str, Any]] | None = None) -> str:
        res = ingest(self.inc, payload(*(alerts or link_fault_alerts())))
        return str(res.alerts[0].incident_id)

    def writes(self, dev: str = "leaf1") -> list[tuple[str, ...]]:
        return [w for w in self.fab.writes(dev) if w[0] not in ("mkdir", "tee")]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _approve(e: Env, plan_id: str, digest: str, who: str = "bob") -> str:
    return e.store.approve(plan_id, digest, who, ttl_s=600).approval_id


def test_config_drift_end_to_end(env: Env) -> None:
    env.port_down()
    iid = env.incident()
    p = env.svc.propose(iid, "alice")
    assert p.plan is not None and p.job is not None and p.refused is None
    plan = p.plan
    assert plan.is_remediation and plan.remediation is not None
    assert plan.remediation["action"] == "restore-port-admin-state"
    assert plan.remediation["incident_id"] == iid
    assert [o.kind for o in plan.operations] == [
        "backup",
        "checkpoint",
        "gcu-apply",
        "postcheck",
        "stage-gate",
    ]
    assert plan.targets == ["leaf1"] and plan.prechecks_passed and plan.verify()
    assert p.job.kind == "remediation" and p.job.state is JobState.WAITING_APPROVAL
    assert env.inc.get(iid)["state"] == "AWAITING_APPROVAL"
    assert verify_bundle(Path(str(p.evidence))) == []

    with pytest.raises(ApprovalError, match="self-approval refused"):
        _approve(env, plan.plan_id, plan.digest, "alice")
    with pytest.raises(ApprovalError, match="does not match"):
        _approve(env, plan.plan_id, "0" * 64)
    appr = _approve(env, plan.plan_id, plan.digest)
    with pytest.raises(ApprovalError):  # replayed approval: job no longer WAITING_APPROVAL
        _approve(env, plan.plan_id, plan.digest)
    job = env.store.request_execute(plan.plan_id, "carol", approval_id=appr)
    with pytest.raises(ReplayError):  # replayed execute
        env.store.request_execute(plan.plan_id, "carol", approval_id=appr)
    env.svc.reconcile_one(iid)
    assert env.inc.get(iid)["state"] == "REMEDIATING"
    assert env.writes() == []  # nothing written before the worker runs

    assert env.worker().run_once()
    done = env.store.get_job(job.job_id)
    assert done.state is JobState.SUCCEEDED, done.result
    assert env.fab.port_admin("leaf1", "Ethernet0") == "up"
    kinds = [w[:2] for w in env.writes()]
    assert kinds == [
        ("config", "checkpoint"),
        ("config", "apply-patch"),
        ("config", "apply-patch"),
        ("config", "delete-checkpoint"),
    ]
    full = env.inc.get(iid)
    assert full["state"] == "RESOLVED"
    assert full["evidence"]["job_evidence"] == done.evidence_path
    assert [t["to_state"] for t in full["transitions"]] == [
        "OPEN",
        "DIAGNOSING",
        "REMEDIATION_PROPOSED",
        "AWAITING_APPROVAL",
        "REMEDIATING",
        "VALIDATING",
        "RESOLVED",
    ]
    assert verify_bundle(Path(str(done.evidence_path))) == []
    # alerts resolve -> CLOSED
    ingest(env.inc, payload(*link_fault_alerts("resolved")))
    reconcile_all(env.store, env.inc)
    assert env.inc.get(iid)["state"] == "CLOSED"
    m = env.inc.metrics_snapshot()
    assert m["attempts"] == {("restore-port-admin-state", "succeeded"): 1}


def test_reapply_owned_frr(env: Env) -> None:
    env.fab.devices["leaf1"].apply_delta("ip prefix-list HOST_SUBNETS seq 99 permit 192.0.2.0/24\n")
    iid = env.incident([alert("NetOpsConfigDrift", device="leaf1", scope="frr")])
    p = env.svc.propose(iid, "alice")
    assert p.plan is not None and [o.kind for o in p.plan.write_operations] == ["frr-apply"]
    _approve(env, p.plan.plan_id, p.plan.digest)
    job = env.store.request_execute(p.plan.plan_id, "carol")
    env.worker().run_once()
    assert env.store.get_job(job.job_id).state is JobState.SUCCEEDED
    assert ("HOST_SUBNETS", 99) not in env.fab.devices["leaf1"].frr.prefix_lists
    assert env.inc.get(iid)["state"] == "RESOLVED"


def test_reset_bgp_session_for_protocol_failure(env: Env) -> None:
    env.fab.protocol_down("leaf1", "spine1")
    iid = env.incident(link_fault_alerts()[1:])
    p = env.svc.propose(iid, "alice")
    assert p.plan is not None
    ops = [o for o in p.plan.operations if o.kind == "bgp-session-recover"]
    assert len(ops) == 1 and ops[0].detail["peer_ip"] == "10.0.0.0" and ops[0].device == "leaf1"
    _approve(env, p.plan.plan_id, p.plan.digest)
    job = env.store.request_execute(p.plan.plan_id, "carol")
    env.worker().run_once()
    assert env.store.get_job(job.job_id).state is JobState.SUCCEEDED
    assert ("vtysh", "-c", "clear bgp ipv4 unicast 10.0.0.0") in env.writes()
    assert env.fab.devices["leaf1"].sessions["10.0.0.0"].state == "Established"


@pytest.mark.parametrize("fault", ["carrier", "unreachable", "maintenance"])
def test_refused_causes_escalate_without_plan(env: Env, fault: str) -> None:
    if fault == "carrier":
        env.fab.devices["leaf1"].oper_down.add("Ethernet0")
        env.fab.refresh()
    elif fault == "unreachable":
        env.fab.devices["leaf1"].unreachable = True
    else:
        env.port_down()
        env.inc.add_maintenance(["leaf1"], 3600, "planned optics swap", "ops")
    iid = env.incident()
    p = env.svc.propose(iid, "alice")
    assert p.plan is None and p.refused
    full = env.inc.get(iid)
    assert full["state"] == "ESCALATED" and full["plan_id"] is None
    assert (
        full["cause"]
        == {
            "carrier": "LINK_FAILURE",
            "unreachable": "DEVICE_UNREACHABLE",
            "maintenance": "MAINTENANCE",
        }[fault]
    )
    assert env.store.list_jobs() == []
    assert all(w[0] in ("mkdir", "tee") for d in env.fab.devices for w in env.fab.writes(d))


def test_device_locked_by_inflight_job_is_maintenance_not_drift(env: Env) -> None:
    """Live finding 2026-11-30: ConfigDrift fired on devices a change job was still
    rolling out; diagnosis proposed competing remediation plans. A held change lock
    now counts as an implicit maintenance window: escalate, no plan, no writes."""
    env.port_down()
    env.store.acquire_locks("c" * 32, ["leaf1"], 600)  # in-flight change job
    iid = env.incident()
    p = env.svc.propose(iid, "alice")
    assert p.plan is None and p.refused
    full = env.inc.get(iid)
    assert full["state"] == "ESCALATED" and full["cause"] == "MAINTENANCE"
    assert env.store.list_jobs() == []


def test_expired_lock_row_does_not_suppress_diagnosis(env: Env) -> None:
    env.port_down()
    env.store.acquire_locks("c" * 32, ["leaf1"], 0.0)  # expired leftover row
    env.store.clock.advance(1)
    iid = env.incident()
    p = env.svc.propose(iid, "alice")
    assert p.plan is not None  # CONFIG_DRIFT -> restore-port-admin-state as usual


def test_self_healed_fault_goes_stale_and_escalates(env: Env) -> None:
    env.port_down()
    iid = env.incident()
    p = env.svc.propose(iid, "alice")
    assert p.plan is not None
    _approve(env, p.plan.plan_id, p.plan.digest)
    job = env.store.request_execute(p.plan.plan_id, "carol")
    env.fab.devices["leaf1"].config_db["PORT"]["Ethernet0"]["admin_status"] = "up"  # healed
    env.fab.refresh()
    env.worker().run_once()
    assert env.store.get_job(job.job_id).state is JobState.STALE
    assert env.writes() == []
    full = env.inc.get(iid)
    assert full["state"] == "ESCALATED" and "STALE" in full["transitions"][-1]["reason"]


def test_maintenance_declared_after_approval_blocks_execution(env: Env) -> None:
    env.port_down()
    iid = env.incident()
    p = env.svc.propose(iid, "alice")
    assert p.plan is not None
    _approve(env, p.plan.plan_id, p.plan.digest)
    job = env.store.request_execute(p.plan.plan_id, "carol")
    env.inc.add_maintenance(["leaf1"], 3600, "change window", "ops")
    env.worker().run_once()
    j = env.store.get_job(job.job_id)
    assert j.state is JobState.STALE and "maintenance window" in str(j.result)
    assert env.writes() == [] and env.inc.get(iid)["state"] == "ESCALATED"


def test_remediation_blocked_by_lock_held_elsewhere(env: Env) -> None:
    env.port_down()
    iid = env.incident()
    p = env.svc.propose(iid, "alice")
    assert p.plan is not None
    _approve(env, p.plan.plan_id, p.plan.digest)
    job = env.store.request_execute(p.plan.plan_id, "carol")
    env.store.acquire_locks("f" * 32, ["leaf1"], 600)  # another job holds leaf1
    env.worker().run_once()
    j = env.store.get_job(job.job_id)
    assert j.state is JobState.FAILED and "leaf1 locked by job " + "f" * 32 in str(j.result)
    assert env.writes() == [] and env.inc.get(iid)["state"] == "ESCALATED"


def test_change_job_blocked_while_remediation_holds_the_lock(env: Env) -> None:
    change = sim_plan(env.fab, env.store, targets=["leaf1"])
    change_job = env.store.save_plan(change)
    assert change_job.state is JobState.APPROVED  # empty change: no approval needed
    env.port_down()
    iid = env.incident()
    p = env.svc.propose(iid, "alice")
    assert p.plan is not None
    _approve(env, p.plan.plan_id, p.plan.digest)
    rjob = env.store.request_execute(p.plan.plan_id, "carol")
    seen: dict[str, Any] = {}
    w2 = env.worker("w2")

    def gate(ctx: Any) -> Any:
        # while the remediation job holds leaf1 (mid-run), a second worker runs the change
        seen["locks"] = env.store.locks()
        env.store.request_execute(change.plan_id, "dave")
        w2.run_once()
        seen["change"] = env.store.get_job(change_job.job_id)
        return SIM_HOOKS.stage_gate(ctx)

    env.worker("w1", dataclasses.replace(SIM_HOOKS, stage_gate=gate)).run_once()
    assert env.store.get_job(rjob.job_id).state is JobState.SUCCEEDED
    assert [lk["device"] for lk in seen["locks"]] == ["leaf1"]
    assert seen["locks"][0]["holder_job_id"] == rjob.job_id
    assert seen["change"].state is JobState.FAILED
    assert "locked by job " + rjob.job_id in str(seen["change"].result)
    assert env.inc.get(iid)["state"] == "RESOLVED"


def test_auto_execute_flag_still_creates_plan_and_flagged_approval(tmp_path: Path) -> None:
    env = Env(tmp_path, remediation_auto_execute=True)
    env.port_down()
    iid = env.incident()
    p = env.svc.propose(iid, "netops-worker")
    assert p.plan is not None and p.plan.remediation is not None
    assert p.plan.remediation["auto"] is True and p.auto["job_id"]
    appr = env.store.approvals_for(p.plan.plan_id)
    assert len(appr) == 1 and appr[0].approver == "system-auto-remediation"
    assert appr[0].consumed_at is not None
    flags = [e for e in env.store.audit_events() if e["action"] == "remediation.auto-approve"]
    assert flags and flags[0]["detail"]["audit_flag"] == "AUTO_REMEDIATION"
    assert env.inc.get(iid)["state"] == "REMEDIATING"
    env.worker().run_once()
    assert env.inc.get(iid)["state"] == "RESOLVED"


def test_auto_execute_is_off_by_default(env: Env) -> None:
    assert env.settings.remediation_auto_execute is False
    env.port_down()
    p = env.svc.propose(env.incident(), "netops-worker")
    assert p.auto == {} and p.job is not None and p.job.state is JobState.WAITING_APPROVAL


def test_worker_auto_diagnoses_and_proposes_but_never_executes(tmp_path: Path) -> None:
    env = Env(tmp_path, incident_auto_diagnose=True, incident_settle_s=0)
    env.port_down()
    iid = env.incident()
    assert env.worker().run_once()  # incident pass did work
    full = env.inc.get(iid)
    assert full["state"] == "AWAITING_APPROVAL" and full["plan_id"]
    job = env.store.job_for_plan(full["plan_id"])
    assert job.state is JobState.WAITING_APPROVAL and job.created_by == "netops-worker"
    assert env.writes() == []


def test_propose_is_idempotent_while_plan_active(env: Env) -> None:
    env.port_down()
    iid = env.incident()
    first = env.svc.propose(iid, "alice")
    again = env.svc.propose(iid, "alice")
    assert again.existing and again.plan is not None and first.plan is not None
    assert again.plan.plan_id == first.plan.plan_id
    assert len(env.store.list_jobs()) == 1
