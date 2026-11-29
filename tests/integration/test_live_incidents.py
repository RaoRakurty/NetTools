"""Live Slice G drill against the RUNNING full lab, telemetry stack, API and worker:

real fault (config-drift-port hand-off scenario) -> Prometheus -> Alertmanager ->
webhook -> incident -> worker diagnosis + remediation plan -> approval bound to the
digest (replay rejected) -> execute (replay rejected) -> worker (fenced, validated) ->
RESOLVED -> alerts resolve -> CLOSED, with the scenario verifying the restore.

Skips explicitly (never mocks) unless the lab is up, NETOPS360_ALLOW_FAULTS=1 is set,
and the API (NETOPS360_API_URL, default http://172.31.250.1:8000) is ready with a
running worker. Tokens are read from files (never from the command line):
NETOPS360_AGENT_HEADER (default secrets/agent_api_header: operator+approver+executor)
and telemetry/secrets/alertmanager_webhook_token (alert-ingest, for the replay test).
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from lab_env import full_topology_env
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder, verify_bundle
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.lifecycle import Lab, clab_runner
from netops360.scenarios.framework import ALLOW_ENV, ScenarioOutcome
from netops360.scenarios.runner import run_scenario
from netops360.scenarios.spec import load_specs

from contract_fixtures import REPO_ROOT

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_lab,
    pytest.mark.e2e,
    pytest.mark.failure,
    pytest.mark.slow,
]
ENV = full_topology_env()  # full or a full-topology variant (e.g. full-gnmi)
API = os.environ.get("NETOPS360_API_URL", "http://172.31.250.1:8000")
HEADER = Path(os.environ.get("NETOPS360_AGENT_HEADER", REPO_ROOT / "secrets/agent_api_header"))
AM_TOKEN = REPO_ROOT / "telemetry/secrets/alertmanager_webhook_token"


def _header(path: Path) -> dict[str, str]:
    name, _, value = path.read_text().strip().partition(":")
    return {name.strip(): value.strip()}


@pytest.fixture(scope="module")
def gen() -> GeneratedEnv:
    try:
        g = load_generated(REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", ENV)
        _, missing = Lab(Path(REPO_ROOT), ENV, clab_runner).running_devices(sorted(g.devices))
    except NetOps360Error as exc:
        pytest.skip(f"lab {ENV} unavailable: {exc}")
    if missing:
        pytest.skip(f"lab netops360-{ENV} not running (missing: {', '.join(missing)})")
    return g


@pytest.fixture(scope="module")
def api() -> httpx.Client:
    if not HEADER.is_file():
        pytest.skip(f"agent token header file {HEADER} missing")
    headers = _header(HEADER)
    try:
        # /ready returns check details only to authenticated callers (threat model F6)
        r = httpx.get(f"{API}/ready", headers=headers, timeout=5)
    except httpx.HTTPError as exc:
        pytest.skip(f"NetOps360 API not reachable at {API}: {exc}")
    ready = r.json()
    checks = ready.get("checks") or {}
    if not ready.get("ready") or checks.get("worker_heartbeat_age_s") is None:
        pytest.skip(f"API not ready or no worker running: {ready}")
    return httpx.Client(base_url=API, headers=headers, timeout=120)


def test_webhook_replay_of_a_real_delivery_is_a_noop(api: httpx.Client) -> None:
    """Re-POST the newest Alertmanager body exactly as stored: recorded as a replay."""
    import sqlite3

    db = REPO_ROOT / "tmp/state/netops360.db"
    if not AM_TOKEN.is_file() or not db.is_file():
        pytest.skip("no Alertmanager token or store")
    with sqlite3.connect(db) as c:
        row = c.execute(
            "SELECT id, body_json FROM webhook_deliveries WHERE outcome='accepted' "
            "AND body_json IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if row is None:
        pytest.skip("no real delivery recorded yet")
    r = httpx.post(
        f"{API}/api/v1/alerts/webhook",
        content=row[1].encode(),
        headers={"Authorization": f"Bearer {AM_TOKEN.read_text().strip()}"},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "replay" and r.json()["replay_of"] == row[0]


def test_webhook_dedup_replay_out_of_order_live(api: httpx.Client) -> None:
    """Against the running API + store: replayed real body, regrouped duplicates, the
    out-of-order rule on a synthetic (unmapped, non-network) alert, and rejections.
    Recorded as an evidence bundle."""
    import hashlib
    import sqlite3

    db = REPO_ROOT / "tmp/state/netops360.db"
    if not AM_TOKEN.is_file() or not db.is_file():
        pytest.skip("no Alertmanager token or store")
    with sqlite3.connect(db) as c:
        rows = c.execute(
            "SELECT id, status, body_json FROM webhook_deliveries WHERE outcome='accepted' "
            "AND body_json IS NOT NULL AND group_key NOT LIKE '%drill%' ORDER BY id DESC LIMIT 50"
        ).fetchall()
    firing = next((r for r in rows if r[1] == "firing"), None)
    resolved = next((r for r in rows if r[1] == "resolved"), None)
    if firing is None or resolved is None:
        pytest.skip("need one real firing and one real resolved delivery")
    hook = f"{API}/api/v1/alerts/webhook"
    am = {"Authorization": f"Bearer {AM_TOKEN.read_text().strip()}"}
    rec = EvidenceRecorder(
        REPO_ROOT / "artifacts" / "evidence", environment=ENV, operation="webhook-dedup-drill"
    )

    def post(body: bytes, headers: dict[str, str] | None = None) -> httpx.Response:
        return httpx.post(
            hook, content=body, headers=am if headers is None else headers, timeout=30
        )

    def regroup(raw: str, tag: str) -> bytes:
        d = json.loads(raw)
        d["groupKey"] = f"{d['groupKey']}/drill-{tag}"
        return json.dumps(d).encode()

    results: dict[str, Any] = {}
    r = post(firing[2].encode())
    results["replay_real_firing"] = r.json()
    assert r.json()["outcome"] == "replay" and r.json()["replay_of"] == firing[0]
    r = post(regroup(firing[2], "dup"))
    results["regrouped_real_firing_after_resolution"] = r.json()
    assert {a["outcome"] for a in r.json()["alerts"]} == {"duplicate"}
    r = post(regroup(resolved[2], "dup"))
    results["regrouped_real_resolved"] = r.json()
    assert {a["outcome"] for a in r.json()["alerts"]} == {"duplicate"}
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    labels = {"alertname": "NetOpsWebhookDrill", "drill": stamp, "severity": "none"}
    fpr = hashlib.sha256(stamp.encode()).hexdigest()[:16]

    def synthetic(status: str) -> bytes:
        return json.dumps(
            {
                "version": "4",
                "groupKey": f"drill-{stamp}-{status}",
                "status": status,
                "receiver": "netops360-api",
                "alerts": [
                    {
                        "status": status,
                        "labels": labels,
                        "annotations": {"summary": "Slice G webhook drill (synthetic)"},
                        "startsAt": f"{stamp}.000000000Z",
                        "endsAt": f"{stamp}.500000000Z"
                        if status == "resolved"
                        else "0001-01-01T00:00:00Z",
                        "fingerprint": fpr,
                    }
                ],
            }
        ).encode()

    r = post(synthetic("resolved"))
    results["synthetic_resolved_before_firing"] = r.json()
    assert r.json()["alerts"][0]["outcome"] == "resolved_without_firing"
    r = post(synthetic("firing"))
    results["synthetic_stale_firing_after_resolved"] = r.json()
    assert r.json()["alerts"][0]["outcome"] == "stale_firing_after_resolved"
    assert r.json()["alerts"][0]["incident_id"] is None
    rej = {
        "no_token": post(firing[2].encode(), {}).status_code,
        "viewer_token": post(
            firing[2].encode(), _header(REPO_ROOT / "secrets/viewer_api_header")
        ).status_code,
        "agent_token": post(firing[2].encode(), _header(HEADER)).status_code,
        "bad_schema": post(b'{"version":"3","alerts":[]}').status_code,
    }
    results["rejections"] = rej
    assert rej == {"no_token": 401, "viewer_token": 403, "agent_token": 403, "bad_schema": 422}
    for k, v in results.items():
        rec.result(k, True, "", response=v)
    rec.snapshot("drill", "webhook", "results.json", results)
    path = rec.finalize("passed")
    assert verify_bundle(path) == []
    print(json.dumps(results, indent=1)[:4000])
    print(f"evidence bundle: {path}")


@pytest.mark.skipif(os.environ.get(ALLOW_ENV) != "1", reason=f"needs {ALLOW_ENV}=1 (disruptive)")
def test_config_drift_incident_remediated_end_to_end(api: httpx.Client, gen: GeneratedEnv) -> None:
    spec = load_specs(REPO_ROOT / "scenarios")["config-drift-port"]
    rec = EvidenceRecorder(
        REPO_ROOT / "artifacts" / "evidence", environment=ENV, operation="it-incident-drill"
    )
    out: dict[str, Any] = {}
    t_start = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())

    def scenario() -> None:
        try:
            out["outcome"] = run_scenario(
                spec, {"leaf": "leaf1", "spine": "spine1"}, gen, rec, f"env {ALLOW_ENV}=1"
            )
        except NetOps360Error as exc:
            out["error"] = exc

    th = threading.Thread(target=scenario, daemon=True)
    th.start()
    deadline = time.monotonic() + 900
    inc: dict[str, Any] = {}
    while time.monotonic() < deadline and th.is_alive():
        rows = api.get("/api/v1/incidents", params={"state": "active"}).json()["incidents"]
        mine = [
            i
            for i in rows
            if i["correlation_key"] == "link:spine1-leaf1" and i["created_at"] >= t_start
        ]
        if mine and mine[0]["state"] in ("AWAITING_APPROVAL", "OPEN", "ESCALATED"):
            inc = mine[0]
            if inc["state"] == "AWAITING_APPROVAL":
                break
            if inc["state"] == "OPEN" and time.monotonic() > deadline - 780:
                api.post(f"/api/v1/incidents/{inc['incident_id']}/remediation-plan")
        time.sleep(3)
    assert inc.get("state") == "AWAITING_APPROVAL", inc
    full = api.get(f"/api/v1/incidents/{inc['incident_id']}").json()["incident"]
    assert full["cause"] == "CONFIG_DRIFT" and full["remediation_action"] == (
        "restore-port-admin-state"
    )
    plan = api.get(f"/api/v1/plans/{full['plan_id']}").json()["plan"]
    url = f"/api/v1/remediation/{plan['plan_id']}"
    r = api.post(f"{url}/approve", json={"plan_digest": plan["digest"], "reason": "it drill"})
    assert r.status_code == 201, r.text
    assert api.post(f"{url}/approve", json={"plan_digest": plan["digest"]}).status_code == 409
    r = api.post(f"{url}/execute")
    assert r.status_code == 202, r.text
    replay = api.post(f"{url}/execute")
    assert replay.status_code == 409 and replay.json()["error"]["code"] == "replay_rejected"
    th.join(timeout=900)
    assert "error" not in out, out.get("error")
    outcome: ScenarioOutcome = out["outcome"]
    path = rec.finalize("passed" if outcome.passed else "failed")
    assert verify_bundle(path) == []
    assert outcome.passed, [r.name for r in outcome.results if not r.passed]
    final = api.get(f"/api/v1/incidents/{inc['incident_id']}").json()["incident"]
    assert final["state"] in ("RESOLVED", "CLOSED")
    assert final["evidence"]["job_evidence"]
    print(json.dumps({"timeline": outcome.measurements.get("timeline")}, indent=1))
