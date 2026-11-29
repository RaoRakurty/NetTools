"""API: authn/authz matrix per role, body limit, correlation ids, structured errors,
plan -> approve -> execute (202, no network I/O in the request), metrics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from netops360.api.app import ApiContext, create_app
from netops360.api.auth import ROLES, TokenVerifier, create_token, hash_token
from netops360.jobs.store import JobStore
from netops360.lab.generated import GeneratedEnv

from job_fixtures import FakeClock, settings_for, sim_prechecks
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]

PID = "a" * 32


class Env:
    def __init__(self, tmp: Path, *, allow_self: bool = False) -> None:
        self.settings = settings_for(tmp, api_body_limit_bytes=4096, allow_self_approval=allow_self)
        self.store = JobStore(self.settings.db, clock=FakeClock()).init()
        self.fab = SimFabric()
        self.client_calls = 0

        def clients(gen: GeneratedEnv) -> tuple[dict[str, Any], dict[str, Any]]:
            self.client_calls += 1
            from job_fixtures import sim_clients

            return sim_clients(self.fab), {}

        ctx = ApiContext(
            self.settings,
            self.store,
            "full",
            lambda e: self.fab.gen,
            clients,
            prechecks_fn=sim_prechecks,
        )
        self.client = TestClient(create_app(ctx))
        self.tokens: dict[str, str] = {}
        for role in ROLES:
            tok, _ = create_token(self.settings.token_file, f"user-{role}", [role])
            self.tokens[role] = tok
        tok, _ = create_token(
            self.settings.token_file, "alice", ["operator", "approver", "executor"]
        )
        self.tokens["alice"] = tok

    def h(self, who: str | None) -> dict[str, str]:
        return {} if who is None else {"Authorization": f"Bearer {self.tokens.get(who, who)}"}


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


READ = {"viewer", "operator", "approver", "executor", "admin"}
ENDPOINTS: list[tuple[str, str, set[str], dict[str, Any] | None]] = [
    ("GET", "/api/v1/devices", READ, None),
    ("GET", "/api/v1/devices/leaf1", READ, None),
    ("GET", "/api/v1/devices/leaf1/bgp", READ, None),
    ("GET", "/api/v1/devices/leaf1/services", READ, None),
    ("GET", "/api/v1/topology", READ, None),
    ("GET", "/api/v1/config/drift", READ, None),
    ("GET", f"/api/v1/plans/{PID}", READ, None),
    ("GET", f"/api/v1/jobs/{PID}", READ, None),
    ("GET", f"/api/v1/validation/runs/{PID}", READ, None),
    ("GET", "/api/v1/locks", READ, None),
    ("POST", "/api/v1/plans", {"operator", "admin"}, {"targets": ["leaf1"]}),
    ("POST", f"/api/v1/plans/{PID}/approve", {"approver", "admin"}, {"plan_digest": "0" * 64}),
    ("POST", f"/api/v1/plans/{PID}/execute", {"executor", "admin"}, {}),
    ("POST", f"/api/v1/jobs/{PID}/cancel", {"executor", "admin"}, None),
    ("POST", "/api/v1/validation/runs", {"operator", "admin"}, {"suite": "full"}),
]
CALLERS = [None, "n360_" + "x" * 40, "garbage", *ROLES]


@pytest.mark.parametrize(
    ("method", "path", "allowed", "body"), ENDPOINTS, ids=lambda x: str(x)[:40]
)
def test_authz_matrix(env: Env, method: str, path: str, allowed: set[str], body: Any) -> None:
    for who in CALLERS:
        r = env.client.request(method, path, headers=env.h(who), json=body)
        if who is None or who not in ROLES:
            assert r.status_code == 401, (who, r.text)
            assert r.json()["error"]["code"] == "unauthenticated"
        elif who in allowed:
            assert r.status_code not in (401, 403), (who, r.status_code, r.text)
        else:
            assert r.status_code == 403, (who, r.text)
            assert r.json()["error"]["code"] == "forbidden"


def test_alert_ingest_token_cannot_plan(env: Env) -> None:
    r = env.client.post("/api/v1/plans", headers=env.h("alert-ingest"), json={})
    assert r.status_code == 403


def test_unauthenticated_endpoints(env: Env) -> None:
    assert env.client.get("/health").json() == {"status": "ok"}
    r = env.client.get("/ready")
    assert r.status_code == 200 and r.json() == {"ready": True}  # no details anonymously (F6)
    r = env.client.get("/ready", headers=env.h("viewer"))
    assert r.status_code == 200 and r.json()["checks"]["tokens_configured"] is True
    m = env.client.get("/metrics").text
    for name in (
        'netops_jobs_total{state="RUNNING"}',
        "netops_jobs_stuck",
        "netops_jobs_recovery_required",
        "netops_active_locks",
        "netops_lock_failures_total",
        "netops_worker_heartbeat_timestamp_seconds",
        "netops_api_requests_total",
        "netops_api_request_duration_seconds",
    ):
        assert name in m, name


def test_authn_failures_are_audited_and_tokens_never_stored_or_logged(env: Env) -> None:
    env.client.get("/api/v1/devices")
    env.client.post("/api/v1/plans", headers=env.h("viewer"), json={})
    ev = env.store.audit_events()
    assert ("api.authn", "denied") in {(e["action"], e["outcome"]) for e in ev}
    assert ("api.authz", "denied") in {(e["action"], e["outcome"]) for e in ev}
    raw = env.settings.token_file.read_text()
    blob = json.dumps(ev)
    for tok in env.tokens.values():
        assert tok not in raw and tok not in blob
        assert hash_token(tok) in raw
    assert oct(env.settings.token_file.stat().st_mode)[-3:] == "600"


def test_token_verifier_constant_time_lookup(tmp_path: Path) -> None:
    path = tmp_path / "t.json"
    tok, entry = create_token(path, "bob", ["viewer"])
    v = TokenVerifier(path)
    p = v.verify(tok)
    assert p is not None and p.identity == "bob" and p.roles == {"viewer"}
    assert v.verify(tok[:-1] + ("A" if tok[-1] != "A" else "B")) is None
    assert v.verify(None) is None and v.verify("") is None and v.verify("Bearer x") is None
    assert entry["sha256"] == hash_token(tok)


def test_body_limit_and_structured_errors(env: Env) -> None:
    big = {"targets": ["leaf1"], "pad": "x" * 10_000}
    r = env.client.post(
        "/api/v1/plans",
        headers={**env.h("operator"), "X-Request-ID": "req-123"},
        content=json.dumps(big),
    )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "body_too_large"
    assert r.headers["X-Request-ID"] == "req-123"
    r = env.client.post("/api/v1/plans", headers=env.h("operator"), json={"bogus": 1})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_request"
    r = env.client.get("/api/v1/plans/not-an-id", headers=env.h("viewer"))
    assert r.status_code == 400 and r.json()["error"]["request_id"]
    r = env.client.get("/api/v1/devices", headers={**env.h("viewer"), "X-Request-ID": "bad id!"})
    assert r.headers["X-Request-ID"] != "bad id!" and len(r.headers["X-Request-ID"]) == 32


def test_plan_approve_execute_flow(env: Env) -> None:
    r = env.client.post(
        "/api/v1/plans",
        headers={**env.h("operator"), "Idempotency-Key": "plan-0001"},
        json={"targets": "all"},
    )
    assert r.status_code == 201, r.text
    plan = r.json()["plan"]
    assert r.json()["job_state"] == "WAITING_APPROVAL" and plan["creator"] == "user-operator"
    again = env.client.post(
        "/api/v1/plans",
        headers={**env.h("operator"), "Idempotency-Key": "plan-0001"},
        json={"targets": "all"},
    )
    assert again.json()["plan"]["plan_id"] == plan["plan_id"]
    pid = plan["plan_id"]
    r = env.client.post(
        f"/api/v1/plans/{pid}/approve", headers=env.h("approver"), json={"plan_digest": "0" * 64}
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "approval_refused"
    r = env.client.post(
        f"/api/v1/plans/{pid}/approve",
        headers=env.h("approver"),
        json={"plan_digest": plan["digest"], "reason": "ok"},
    )
    assert r.status_code == 201 and r.json()["approval"]["plan_digest"] == plan["digest"]
    calls = env.client_calls
    r = env.client.post(
        f"/api/v1/plans/{pid}/execute",
        headers={**env.h("executor"), "Idempotency-Key": "exec-0001"},
    )
    assert r.status_code == 202 and r.json()["state"] == "APPROVED"
    assert env.client_calls == calls  # queued only: no device access in the request
    job_id = r.json()["job_id"]
    same = env.client.post(
        f"/api/v1/plans/{pid}/execute",
        headers={**env.h("executor"), "Idempotency-Key": "exec-0001"},
    )
    assert same.status_code == 202 and same.json()["job_id"] == job_id
    replay = env.client.post(f"/api/v1/plans/{pid}/execute", headers=env.h("executor"))
    assert replay.status_code == 409 and replay.json()["error"]["code"] == "replay_rejected"
    job = env.client.get(f"/api/v1/jobs/{job_id}", headers=env.h("viewer")).json()
    assert job["job"]["state"] == "APPROVED" and job["transitions"][-1]["to_state"] == "APPROVED"
    c = env.client.post(f"/api/v1/jobs/{job_id}/cancel", headers=env.h("executor"))
    assert c.status_code == 202 and c.json()["state"] == "CANCELLED"


def test_self_approval_refused_via_api_by_default(env: Env) -> None:
    r = env.client.post("/api/v1/plans", headers=env.h("alice"), json={"targets": ["leaf1"]})
    plan = r.json()["plan"]
    r = env.client.post(
        f"/api/v1/plans/{plan['plan_id']}/approve",
        headers=env.h("alice"),
        json={"plan_digest": plan["digest"]},
    )
    assert r.status_code == 409 and "self-approval refused" in r.json()["error"]["message"]


def test_self_approval_allowed_and_flagged_in_lab_profile(tmp_path: Path) -> None:
    env = Env(tmp_path, allow_self=True)
    plan = env.client.post(
        "/api/v1/plans", headers=env.h("alice"), json={"targets": ["leaf1"]}
    ).json()["plan"]
    r = env.client.post(
        f"/api/v1/plans/{plan['plan_id']}/approve",
        headers=env.h("alice"),
        json={"plan_digest": plan["digest"]},
    )
    assert r.status_code == 201 and r.json()["approval"]["self_approved"] is True


def test_device_reads_and_drift(env: Env) -> None:
    bgp = env.client.get("/api/v1/devices/leaf1/bgp", headers=env.h("viewer")).json()
    assert bgp["neighbors"]["10.0.0.0"]["hold_ms"] == 180000
    drift = env.client.get("/api/v1/config/drift", headers=env.h("viewer")).json()
    assert drift["drifted"] == ["leaf1", "leaf2", "leaf3", "spine1", "spine2"]
    assert drift["devices"]["leaf1"]["frr_delta"] == ["router bgp 65001", " timers bgp 3 9", "exit"]
    assert env.client.get("/api/v1/devices/host9/bgp", headers=env.h("viewer")).status_code == 404
    topo = env.client.get("/api/v1/topology", headers=env.h("viewer")).json()
    assert (
        topo["bgp_sessions"] == 12 and len([x for x in topo["links"] if x["kind"] == "fabric"]) == 6
    )


def test_validation_run_is_queued_not_run_in_request(env: Env) -> None:
    calls = env.client_calls
    r = env.client.post(
        "/api/v1/validation/runs", headers=env.h("operator"), json={"suite": "full"}
    )
    assert r.status_code == 202 and r.json()["state"] == "queued"
    assert env.client_calls == calls
    got = env.client.get(f"/api/v1/validation/runs/{r.json()['run_id']}", headers=env.h("viewer"))
    assert got.json()["state"] == "queued"


def test_listen_address_restricted() -> None:
    import typer

    from netops360.cli.api import parse_listen

    assert parse_listen("127.0.0.1:8000") == ("127.0.0.1", 8000)
    assert parse_listen("172.31.250.1:8000") == ("172.31.250.1", 8000)
    for bad in ("0.0.0.0:8000", "192.168.2.10:8000", "localhost:8000", "127.0.0.1:80"):
        with pytest.raises(typer.BadParameter):
            parse_listen(bad)


def _metric(text: str, name: str) -> float:
    line = next(ln for ln in text.splitlines() if ln.startswith(name + " "))
    return float(line.split()[1])


def test_worker_down_inputs_expected_and_interval(env: Env) -> None:
    """NetOpsWorkerDown inputs: an idle store (lab normal: worker stopped, nothing
    queued) exports expected=0; a queued job makes a worker expected."""
    from job_fixtures import make_plan

    m = env.client.get("/metrics").text
    assert _metric(m, "netops_worker_expected") == 0.0
    assert _metric(m, "netops_worker_heartbeat_timestamp_seconds") == 0.0  # none ever ran
    assert _metric(m, "netops_worker_heartbeat_interval_seconds") == float(
        env.settings.worker_heartbeat_s
    )
    plan = make_plan()
    env.store.save_plan(plan)
    env.store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
    assert _metric(env.client.get("/metrics").text, "netops_worker_expected") == 0.0
    env.store.request_execute(plan.plan_id, "carol")
    assert _metric(env.client.get("/metrics").text, "netops_worker_expected") == 1.0
    assert "netops_incident_oldest_open_created_timestamp_seconds 0.0" in m


def test_register_worker_reaps_crashed_rows(env: Env) -> None:
    store = env.store
    store.register_worker("w-dead")
    store.clock.advance(3600)  # type: ignore[attr-defined]
    assert store.metrics_snapshot(600)["worker_heartbeat"] > 0  # crashed: still "live"
    store.register_worker("w-new", reap_after_s=30)
    store.worker_heartbeat("w-new", stopped=True)
    assert store.metrics_snapshot(600)["worker_heartbeat"] == 0.0
    assert any(e["action"] == "worker.reap" for e in store.audit_events())
