"""Hardening gap 8: incident operator actions. ``ack`` records ownership (no state
change, idempotent, audited); manual ``close`` only from RESOLVED or ESCALATED
(audited, flagged); CLI and API (operator role) equivalents."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from incident_fixtures import alert, ingest, payload
from netops360.api.app import ApiContext, create_app
from netops360.api.auth import ROLES, create_token
from netops360.cli import change as change_cli
from netops360.cli.app import app
from netops360.incidents.models import IncidentState
from netops360.incidents.store import IncidentConflictError, IncidentStore
from netops360.jobs.store import JobStore
from netops360.lab.generated import GeneratedEnv

from job_fixtures import FakeClock, fake_git, settings_for, sim_clients
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]
S = IncidentState
runner = CliRunner()


@pytest.fixture
def inc(tmp_path: Path) -> IncidentStore:
    settings = settings_for(tmp_path)
    return IncidentStore(JobStore(settings.db, clock=FakeClock()).init())


def _open(inc: IncidentStore, device: str = "leaf2") -> str:
    ingest(inc, payload(alert("NetOpsDeviceUnreachable", device=device)))
    return str(inc.list_incidents("active")[0]["incident_id"])


def _escalate(inc: IncidentStore, iid: str) -> None:
    inc.transition(iid, S.DIAGNOSING, "w", "diagnosis started")
    inc.transition(iid, S.ESCALATED, "w", "DEVICE_UNREACHABLE: refused")


def test_ack_is_idempotent_audited_and_not_a_transition(inc: IncidentStore) -> None:
    iid = _open(inc)
    r = inc.acknowledge(iid, "ops", "looking")
    assert r["acked_by"] == "ops" and not r["already"]
    r2 = inc.acknowledge(iid, "someone-else")
    assert r2["already"] and r2["acked_by"] == "ops"
    d = inc.get(iid)
    assert d["state"] == S.OPEN and d["acked_by"] == "ops"
    assert [t["to_state"] for t in d["transitions"]] == ["OPEN"]
    assert [e["kind"] for e in d["events"]].count("acknowledged") == 1
    assert [e["action"] for e in inc.jobs.audit_events(iid)].count("incident.ack") == 1


def test_manual_close_only_from_resolved_or_escalated(inc: IncidentStore) -> None:
    iid = _open(inc)
    with pytest.raises(IncidentConflictError, match="only allowed from RESOLVED or ESCALATED"):
        inc.close_manually(iid, "ops", "noise")
    inc.transition(iid, S.DIAGNOSING, "w", "diagnosis started")
    with pytest.raises(IncidentConflictError):
        inc.close_manually(iid, "ops", "noise")
    inc.transition(iid, S.ESCALATED, "w", "refused")
    with pytest.raises(ValueError, match="reason"):
        inc.close_manually(iid, "ops", "  ")
    assert inc.close_manually(iid, "ops", "node redeployed by hand") is S.ESCALATED
    d = inc.get(iid)
    assert d["state"] == S.CLOSED and d["closed_at"]
    assert d["transitions"][-1]["reason"] == "manual close: node redeployed by hand"
    audit = next(e for e in inc.jobs.audit_events(iid) if e["action"] == "incident.close")
    assert audit["detail"]["audit_flag"] == "MANUAL_INCIDENT_CLOSE"
    assert audit["detail"]["alerts_still_firing"] == 1
    with pytest.raises(IncidentConflictError):  # closed is final
        inc.close_manually(iid, "ops", "again")
    with pytest.raises(IncidentConflictError, match="CLOSED"):
        inc.acknowledge(iid, "ops")


def test_close_from_resolved(inc: IncidentStore) -> None:
    iid = _open(inc)
    inc.transition(iid, S.RESOLVED, "w", "alerts resolved")
    assert inc.close_manually(iid, "ops", "verified") is S.RESOLVED


def test_cli_ack_and_close(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(change_cli, "os_user", lambda: "ops")  # CLI identity = OS user
    settings = settings_for(tmp_path)
    monkeypatch.setattr(change_cli, "settings_for", lambda profile: settings)
    import netops360.cli.incidents as inc_cli

    monkeypatch.setattr(inc_cli, "settings_for", lambda profile: settings)
    inc = IncidentStore(JobStore(settings.db).init())
    iid = _open(inc)
    r = runner.invoke(app, ["incidents", "ack", iid, "--actor", "ops"])
    assert r.exit_code == 0 and "acknowledged by ops" in r.output, r.output
    r = runner.invoke(app, ["incidents", "close", iid, "--reason", "x", "--actor", "ops"])
    assert r.exit_code == 4 and "REFUSED" in r.output, r.output
    _escalate(inc, iid)
    r = runner.invoke(app, ["incidents", "close", iid, "--reason", "fixed by redeploy"])
    assert r.exit_code == 0, r.output
    assert "ESCALATED -> CLOSED" in r.output and "still firing" in r.output
    r = runner.invoke(app, ["incidents", "show", iid])
    assert "acknowledged by ops" in r.output


class ApiEnv:
    def __init__(self, tmp: Path) -> None:
        self.settings = settings_for(tmp)
        self.store = JobStore(self.settings.db, clock=FakeClock()).init()
        fab = SimFabric(deployed=True)

        def clients(gen: GeneratedEnv) -> tuple[dict[str, Any], dict[str, Any]]:
            return sim_clients(fab), {}

        ctx = ApiContext(
            self.settings, self.store, "full", lambda e: fab.gen, clients, git=fake_git
        )
        self.client = TestClient(create_app(ctx))
        self.tokens = {
            r: create_token(self.settings.token_file, f"user-{r.replace('-', '')}", [r])[0]
            for r in ROLES
        }
        self.inc = IncidentStore(self.store)

    def post(self, path: str, who: str, body: Any = None) -> Any:
        h = {"Authorization": f"Bearer {self.tokens[who]}"}
        return self.client.post(path, headers=h, json=body)


def test_api_ack_and_close_roles(tmp_path: Path) -> None:
    env = ApiEnv(tmp_path)
    iid = _open(env.inc)
    base = f"/api/v1/incidents/{iid}"
    for who in ROLES:
        if who in ("operator", "admin"):
            continue
        assert env.post(f"{base}/ack", who).status_code == 403, who
        assert env.post(f"{base}/close", who, {"reason": "x"}).status_code == 403, who
    r = env.post(f"{base}/ack", "operator", {"note": "mine"})
    assert r.status_code == 200 and r.json()["acked_by"] == "user-operator", r.text
    r = env.post(f"{base}/close", "operator", {"reason": "x"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "refused", r.text
    assert env.post(f"{base}/close", "operator", {}).status_code == 422
    _escalate(env.inc, iid)
    r = env.post(f"{base}/close", "operator", {"reason": "manual recovery done"})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "incident_id": iid,
        "from_state": "ESCALATED",
        "state": "CLOSED",
        "alerts_still_firing": 1,
    }


def test_oldest_open_incident_metric(inc: IncidentStore) -> None:
    assert inc.metrics_snapshot()["oldest_open_created"] == 0.0
    iid = _open(inc)
    created = inc.metrics_snapshot()["oldest_open_created"]
    assert created > 0
    _escalate(inc, iid)
    inc.close_manually(iid, "ops", "done")
    assert inc.metrics_snapshot()["oldest_open_created"] == 0.0
