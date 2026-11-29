"""Live Slice D: plan -> approve -> execute through the API and the worker against the
running FULL lab. Skips explicitly (never mocks) when the lab is absent.

* The converged-fabric run is a no-op plan: it must execute and write nothing.
* A plan with pending operations is only executed with NETOPS360_ALLOW_CHANGES=1.
* The stale drill makes an authorized out-of-band FRR change (an unreferenced
  prefix-list, an owned construct) on leaf2 after approval and always removes it;
  it needs NETOPS360_ALLOW_FAULTS=1.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lab_env import full_topology_env
from netops360.api.app import ApiContext, create_app
from netops360.api.auth import create_token
from netops360.cli.api import docker_clients
from netops360.config import Settings
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import verify_bundle
from netops360.jobs.store import JobStore
from netops360.jobs.worker import Worker
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.lifecycle import Lab, clab_runner
from netops360.scenarios.framework import ALLOW_ENV
from netops360.validation.live import check_running_vs_intended

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.integration, pytest.mark.requires_lab, pytest.mark.change]
ENV = full_topology_env()  # full or a full-topology variant (e.g. full-gnmi)
STALE_LINE = "ip prefix-list NETOPS-STALE-TEST seq 5 permit 192.0.2.0/24"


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


class Live:
    def __init__(self, tmp: Path, gen: GeneratedEnv) -> None:
        self.settings = Settings.model_validate(
            {
                "profile": "lab",
                "repo": REPO_ROOT,
                "db_path": tmp / "state" / "it.db",
                "api_token_file": tmp / "tokens.json",
                "allow_self_approval": True,
                "evidence_dir": REPO_ROOT / "artifacts" / "evidence",
            }
        )
        self.store = JobStore(self.settings.db).init()
        token, _ = create_token(
            self.settings.token_file, "it-agent", ["operator", "approver", "executor"]
        )
        self.h = {"Authorization": f"Bearer {token}"}
        repo = self.settings.repo

        def loader(env: str) -> GeneratedEnv:
            return load_generated(repo / "intent", repo / "artifacts" / "generated", env)

        self.client = TestClient(
            create_app(ApiContext(self.settings, self.store, ENV, loader, docker_clients))
        )
        self.worker = Worker(self.store, self.settings, echo=print)

    def plan(self) -> dict[str, object]:
        r = self.client.post("/api/v1/plans", headers=self.h, json={"targets": "all"})
        assert r.status_code == 201, r.text
        return r.json()  # type: ignore[no-any-return]


@pytest.fixture
def live(tmp_path: Path, gen: GeneratedEnv) -> Iterator[Live]:
    yield Live(tmp_path, gen)


def test_plan_approve_execute_via_api_and_worker(live: Live) -> None:
    out = live.plan()
    plan = out["plan"]
    assert isinstance(plan, dict) and plan["prechecks"]
    assert all(p["passed"] for p in plan["prechecks"]), plan["prechecks"]
    pid = plan["plan_id"]
    if plan["operations"]:
        if os.environ.get("NETOPS360_ALLOW_CHANGES") != "1":
            pytest.skip("fabric not converged: plan has operations; set NETOPS360_ALLOW_CHANGES=1")
        r = live.client.post(
            f"/api/v1/plans/{pid}/approve",
            headers=live.h,
            json={"plan_digest": plan["digest"], "reason": "integration test"},
        )
        assert r.status_code == 201, r.text
    r = live.client.post(f"/api/v1/plans/{pid}/execute", headers=live.h)
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    assert live.worker.run_once()
    job = live.client.get(f"/api/v1/jobs/{job_id}", headers=live.h).json()["job"]
    assert job["state"] == "SUCCEEDED", job
    if not plan["operations"]:
        assert job["result"]["writes_issued"] == 0
        assert job["result"]["devices_unchanged"] == plan["targets"]
    assert verify_bundle(Path(job["evidence_path"])) == []
    replay = live.client.post(f"/api/v1/plans/{pid}/execute", headers=live.h)
    assert replay.status_code == 409


@pytest.mark.failure
@pytest.mark.skipif(
    os.environ.get(ALLOW_ENV) != "1", reason=f"out-of-band change: set {ALLOW_ENV}=1"
)
def test_live_state_change_after_approval_goes_stale(live: Live, gen: GeneratedEnv) -> None:
    plan = live.plan()["plan"]
    assert isinstance(plan, dict)
    pid = plan["plan_id"]
    if plan["operations"]:
        live.client.post(
            f"/api/v1/plans/{pid}/approve", headers=live.h, json={"plan_digest": plan["digest"]}
        )
    switches, _ = docker_clients(gen)
    leaf2 = switches["leaf2"]
    try:
        leaf2.transport.run(
            ["vtysh", "-c", "configure terminal", "-c", STALE_LINE, "-c", "end"]
        ).check()
        r = live.client.post(f"/api/v1/plans/{pid}/execute", headers=live.h)
        assert r.status_code == 202
        assert live.worker.run_once()
        job = live.client.get(f"/api/v1/jobs/{r.json()['job_id']}", headers=live.h).json()["job"]
        assert job["state"] == "STALE", job
        assert "leaf2" in job["result"]["stale_reasons"]
        assert job["result"]["writes_issued"] == 0
    finally:
        leaf2.transport.run(
            ["vtysh", "-c", "configure terminal", "-c", f"no {STALE_LINE}", "-c", "end"]
        )
    assert check_running_vs_intended(leaf2, gen).passed
