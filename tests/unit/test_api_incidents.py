"""Slice G API: webhook authz (alert-ingest ONLY), body limit, schema, rate limit,
replay no-op, metrics; incident and remediation endpoints (approval bound to the
digest, replayed approve/execute rejected, refused causes 409)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from incident_fixtures import alert, link_fault_alerts, payload
from netops360.api.app import ApiContext, create_app
from netops360.api.auth import ROLES, create_token
from netops360.jobs.store import JobStore
from netops360.lab.generated import GeneratedEnv

from job_fixtures import FakeClock, fake_git, settings_for, sim_clients, sim_plan
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]
HOOK = "/api/v1/alerts/webhook"


class Env:
    def __init__(self, tmp: Path, **over: Any) -> None:
        over.setdefault("webhook_burst", 50)
        self.settings = settings_for(tmp, **over)
        self.store = JobStore(self.settings.db, clock=FakeClock()).init()
        self.fab = SimFabric(deployed=True)

        def clients(gen: GeneratedEnv) -> tuple[dict[str, Any], dict[str, Any]]:
            return sim_clients(self.fab), {}

        self.ctx = ApiContext(
            self.settings, self.store, "full", lambda e: self.fab.gen, clients, git=fake_git
        )
        self.client = TestClient(create_app(self.ctx))
        self.tokens = {
            r: create_token(self.settings.token_file, f"user-{r.replace('-', '')}", [r])[0]
            for r in ROLES
        }

    def h(self, who: str | None) -> dict[str, str]:
        return {} if who is None else {"Authorization": f"Bearer {self.tokens.get(who, who)}"}

    def post(self, body: Any, who: str = "alert-ingest") -> Any:
        return self.client.post(HOOK, headers=self.h(who), content=json.dumps(body))


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_webhook_only_alert_ingest_role(env: Env) -> None:
    body = payload(alert("NetOpsDeviceUnreachable", device="leaf2"))
    for who in (None, "n360_" + "x" * 40, *ROLES):
        r = env.post(body, who) if who else env.client.post(HOOK, json=body)
        if who == "alert-ingest":
            assert r.status_code == 200, r.text
        elif who in ROLES:  # admin included: the webhook is Alertmanager-only
            assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden", who
        else:
            assert r.status_code == 401
    # and the ingest token cannot read incidents or approve remediation
    assert env.client.get("/api/v1/incidents", headers=env.h("alert-ingest")).status_code == 403
    pid = "a" * 32
    r = env.client.post(
        f"/api/v1/remediation/{pid}/approve",
        headers=env.h("alert-ingest"),
        json={"plan_digest": "0" * 64},
    )
    assert r.status_code == 403


def test_webhook_rejections_counted(tmp_path: Path) -> None:
    env = Env(tmp_path, webhook_burst=3, webhook_body_limit_bytes=2048)
    big = payload(*[alert(f"A{i}", device="leaf1", pad="x" * 200) for i in range(20)])
    assert env.post(big).status_code == 413
    bad = payload(alert("X", device="leaf1"))
    bad["version"] = "3"
    r = env.post(bad)
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_schema"
    assert env.client.post(HOOK, headers=env.h("alert-ingest"), content=b"{nope").status_code == 422
    codes = [env.post(payload(alert("X", device="leaf1"))).status_code for _ in range(3)]
    assert 429 in codes  # 2 earlier schema rejections already drew from the bucket
    env.post(payload(alert("X", device="leaf1")), "viewer")
    m = env.client.get("/metrics").text
    for reason in ("body_too_large", "invalid_schema", "rate_limited", "forbidden"):
        line = f'netops_webhook_rejected_total{{reason="{reason}"}}'
        assert line in m, reason
        assert not any(ln.startswith(line + " 0.0") for ln in m.splitlines()), reason


def test_webhook_replay_and_dedup_metrics(env: Env) -> None:
    body = payload(*link_fault_alerts())
    r1 = env.post(body)
    r2 = env.post(body)
    assert r1.json()["outcome"] == "accepted" and r2.json()["outcome"] == "replay"
    assert {a["outcome"] for a in r1.json()["alerts"]} == {"new_firing"}
    r3 = env.post(payload(*link_fault_alerts(), group="regrouped"))
    assert {a["outcome"] for a in r3.json()["alerts"]} == {"duplicate"}
    m = env.client.get("/metrics").text
    assert "netops_webhook_received_total 3.0" in m
    assert "netops_webhook_deduplicated_total 6.0" in m
    assert 'netops_incidents_open{state="OPEN"} 1.0' in m
    assert 'netops_alert_events_total{outcome="duplicate"} 3.0' in m
    lst = env.client.get("/api/v1/incidents", headers=env.h("viewer")).json()["incidents"]
    assert len(lst) == 1 and lst[0]["correlation_key"] == "link:spine1-leaf1"
    assert lst[0]["alerts_firing"] == 3


def test_remediation_endpoints_end_to_end(env: Env) -> None:
    env.fab.devices["leaf1"].config_db["PORT"]["Ethernet0"]["admin_status"] = "down"
    env.fab.refresh()
    iid = env.post(payload(*link_fault_alerts())).json()["alerts"][0]["incident_id"]
    r = env.client.post(f"/api/v1/incidents/{iid}/remediation-plan", headers=env.h("operator"))
    assert r.status_code == 201, r.text
    body = r.json()
    plan = body["plan"]
    assert body["incident_state"] == "AWAITING_APPROVAL"
    assert plan["remediation"]["action"] == "restore-port-admin-state"
    again = env.client.post(f"/api/v1/incidents/{iid}/remediation-plan", headers=env.h("operator"))
    assert again.status_code == 200 and again.json()["existing"] is True
    pid, digest = plan["plan_id"], plan["digest"]
    url = f"/api/v1/remediation/{pid}"
    r = env.client.post(f"{url}/approve", headers=env.h("approver"), json={"plan_digest": "1" * 64})
    assert r.status_code == 409 and r.json()["error"]["code"] == "approval_refused"
    r = env.client.post(f"{url}/approve", headers=env.h("approver"), json={"plan_digest": digest})
    assert r.status_code == 201 and r.json()["approval"]["self_approved"] is False
    r = env.client.post(f"{url}/approve", headers=env.h("approver"), json={"plan_digest": digest})
    assert r.status_code == 409  # replayed approval
    r = env.client.post(f"{url}/execute", headers=env.h("executor"))
    assert r.status_code == 202 and r.json()["state"] == "APPROVED"
    replay = env.client.post(f"{url}/execute", headers=env.h("executor"))
    assert replay.status_code == 409 and replay.json()["error"]["code"] == "replay_rejected"
    inc = env.client.get(f"/api/v1/incidents/{iid}", headers=env.h("viewer")).json()["incident"]
    assert inc["state"] == "REMEDIATING" and inc["job"]["state"] == "APPROVED"
    kinds = [e["kind"] for e in inc["events"]]
    assert {"remediation-plan", "remediation-approved", "remediation-queued"} <= set(kinds)


def test_refused_cause_returns_409_and_escalates(env: Env) -> None:
    env.fab.devices["leaf1"].oper_down.add("Ethernet0")
    env.fab.refresh()
    iid = env.post(payload(*link_fault_alerts())).json()["alerts"][0]["incident_id"]
    r = env.client.post(f"/api/v1/incidents/{iid}/remediation-plan", headers=env.h("operator"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "remediation_refused"
    assert r.json()["diagnosis"]["cause"] == "LINK_FAILURE"
    assert r.json()["incident_state"] == "ESCALATED"


def test_change_plan_is_not_a_remediation_plan(env: Env) -> None:
    plan = sim_plan(env.fab, env.store, targets=["leaf1"])
    env.store.save_plan(plan)
    r = env.client.post(
        f"/api/v1/remediation/{plan.plan_id}/approve",
        headers=env.h("approver"),
        json={"plan_digest": plan.digest},
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_a_remediation_plan"


def test_maintenance_endpoints(env: Env) -> None:
    r = env.client.post(
        "/api/v1/maintenance",
        headers=env.h("operator"),
        json={"devices": ["leaf1"], "duration_s": 600, "reason": "optics"},
    )
    assert r.status_code == 201
    wid = r.json()["window"]["window_id"]
    lst = env.client.get("/api/v1/maintenance", headers=env.h("viewer")).json()["windows"]
    assert lst[0]["active"] is True
    assert (
        env.client.post(f"/api/v1/maintenance/{wid}/end", headers=env.h("operator")).status_code
        == 200
    )
    bad = env.client.post(
        "/api/v1/maintenance",
        headers=env.h("operator"),
        json={"devices": ["host1"], "duration_s": 600, "reason": "x"},
    )
    assert bad.status_code == 400
