"""Regression tests for the security review findings F3, F5-F16 (offline; unit-test
fixtures only). F1/F2 live in test_executor.py / test_worker.py."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import typer
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from incident_fixtures import alert, payload
from netops360.api.app import ApiContext, AuthFailureGuard, BodyLimitMiddleware, create_app
from netops360.api.auth import TokenFileError, TokenVerifier, create_token, load_tokens
from netops360.deployment.backup import take_backup
from netops360.deployment.fencing import is_write
from netops360.evidence.bundle import EvidenceRecorder, manifest_digest, verify_bundle
from netops360.evidence.redact import REDACTED, redact, redact_obj
from netops360.jobs.store import JobStore, LeaseLostError, ReplayError
from netops360.lab.generated import GeneratedEnv
from netops360.sonic.apply import DiffMismatchError, apply_config_db, apply_frr
from netops360.sonic.client import SonicClient

from job_fixtures import FakeClock, make_plan, settings_for, sim_clients, sim_prechecks
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]
HOOK = "/api/v1/alerts/webhook"


class Env:
    def __init__(self, tmp: Path, **over: Any) -> None:
        over.setdefault("api_body_limit_bytes", 4096)
        self.settings = settings_for(tmp, **over)
        self.store = JobStore(self.settings.db, clock=FakeClock()).init()
        self.fab = SimFabric()

        def clients(gen: GeneratedEnv) -> tuple[dict[str, Any], dict[str, Any]]:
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
        self.tokens = {
            r: create_token(self.settings.token_file, f"user-{r.replace('-', '')}", [r])[0]
            for r in ("viewer", "operator", "approver", "executor", "alert-ingest")
        }
        for who in ("alice", "bob"):
            self.tokens[who] = create_token(
                self.settings.token_file, who, ["operator", "approver", "executor"]
            )[0]

    def h(self, who: str | None) -> dict[str, str]:
        return {} if who is None else {"Authorization": f"Bearer {self.tokens.get(who, who)}"}

    def authn_rows(self) -> list[dict[str, Any]]:
        return [e for e in self.store.audit_events(limit=10000) if e["action"] == "api.authn"]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


# ---------------------------------------------------------------- F3 approval policy / identity


def test_cli_identity_is_the_os_user(monkeypatch: pytest.MonkeyPatch) -> None:
    import netops360.cli.change as change_cli

    monkeypatch.setattr(change_cli, "os_user", lambda: "rao")
    monkeypatch.delenv("NETOPS360_ACTOR", raising=False)
    assert change_cli.actor_of(None) == "rao"
    assert change_cli.actor_of("rao") == "rao"
    with pytest.raises(typer.Exit) as e:
        change_cli.actor_of("bob")  # self-asserted identity refused
    assert e.value.exit_code == 2
    monkeypatch.setenv("NETOPS360_ACTOR", "bob")
    with pytest.raises(typer.Exit):
        change_cli.actor_of(None)


def test_cli_approve_ignores_the_callers_profile_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--profile lab on the approving command no longer enables self-approval: only the
    policy the API/worker pinned in the DB counts (unpinned = refused)."""
    import netops360.cli.change as change_cli
    from netops360.cli.app import app

    settings = settings_for(tmp_path, allow_self_approval=True)  # caller's "lab" profile
    store = JobStore(settings.db).init()
    plan = make_plan(creator="ops", created=datetime.now(UTC))
    store.save_plan(plan)
    monkeypatch.setattr(change_cli, "settings_for", lambda profile: settings)
    monkeypatch.setattr(change_cli, "os_user", lambda: "ops")
    args = ["approve", plan.plan_id, "--digest", plan.digest, "--profile", "lab"]
    r = CliRunner().invoke(app, args)
    assert r.exit_code == 4 and "self-approval refused" in r.output, r.output
    store.pin_self_approval_policy(True, "api", "api profile lab")  # server side
    r = CliRunner().invoke(app, args)
    assert r.exit_code == 0 and "SELF-APPROVAL" in r.output, r.output


def test_api_pins_policy_from_server_config_and_approver_from_token(env: Env) -> None:
    assert env.store.self_approval_policy() == {
        "allowed": False,
        "source": "api profile default",
    }
    r = env.client.post("/api/v1/plans", headers=env.h("alice"), json={"targets": ["leaf1"]})
    plan = r.json()["plan"]
    body = {"plan_digest": plan["digest"], "approver": "bob", "allow_self_approval": True}
    r = env.client.post(
        f"/api/v1/plans/{plan['plan_id']}/approve", headers=env.h("alice"), json=body
    )
    assert r.status_code == 422  # neither identity nor policy can come from the body
    r = env.client.post(
        f"/api/v1/plans/{plan['plan_id']}/approve",
        headers=env.h("alice"),
        json={"plan_digest": plan["digest"]},
    )
    assert r.status_code == 409 and "self-approval refused" in r.json()["error"]["message"]
    r = env.client.post(
        f"/api/v1/plans/{plan['plan_id']}/approve",
        headers=env.h("bob"),
        json={"plan_digest": plan["digest"]},
    )
    assert r.status_code == 201 and r.json()["approval"]["approver"] == "bob"


# ---------------------------------------------------------------- F5 pre-auth throttle


def test_unauthenticated_flood_is_throttled_with_bounded_audit(env: Env) -> None:
    before = env.store.audit_events(limit=10000)
    codes = [
        env.client.get("/api/v1/devices", headers=env.h("garbage")).status_code for _ in range(60)
    ]
    assert codes[:20] == [401] * 20  # burst of failures allowed (and counted)
    assert set(codes[20:]) == {429}  # then cheap rejection before any token check
    assert len(env.authn_rows()) == 1  # one audit row per client per window
    assert len(env.store.audit_events(limit=10000)) == len(before) + 1
    m = env.client.get("/metrics").text
    assert 'netops_api_auth_failures_total{outcome="denied"} 20.0' in m
    assert 'netops_api_auth_failures_total{outcome="throttled"} 40.0' in m


def test_auth_guard_window_reports_suppressed_counts() -> None:
    t = [0.0]
    g = AuthFailureGuard(rate=100.0, burst=100, window_s=60, clock=lambda: t[0])
    assert g.failure("10.0.0.9") == 0  # first: write a row
    assert g.failure("10.0.0.9") is None and g.failure("10.0.0.9") is None
    t[0] = 61.0
    assert g.failure("10.0.0.9") == 2  # next row carries the suppressed count
    small = AuthFailureGuard(rate=1.0, burst=1, window_s=60, max_clients=2, clock=lambda: t[0])
    for i in range(10):
        small.failure(f"10.0.1.{i}")
    assert len(small._bucket) <= 2  # bounded state


def test_webhook_bad_tokens_do_not_write_per_request(tmp_path: Path) -> None:
    env = Env(tmp_path, webhook_burst=50)
    body = json.dumps(payload(alert("X", device="leaf1")))
    for _ in range(15):
        assert env.client.post(HOOK, headers=env.h("garbage"), content=body).status_code == 401
    assert len(env.authn_rows()) == 1


# ---------------------------------------------------------------- F6 /ready


def test_ready_details_need_a_valid_token(env: Env) -> None:
    assert env.client.get("/ready").json() == {"ready": True}
    assert env.client.get("/ready", headers=env.h("garbage")).json() == {"ready": True}
    r = env.client.get("/ready", headers=env.h("viewer")).json()
    assert r["checks"]["job_store"] == "ok" and r["checks"]["tokens_configured"] is True


# ---------------------------------------------------------------- F7 redaction / viewers


def test_redaction_bgp_password_tacacs_passkey_snmp_community() -> None:
    assert redact(" neighbor 10.0.0.1 password s3cret") == f" neighbor 10.0.0.1 password {REDACTED}"
    assert "hunter2" not in redact("config tacacs passkey hunter2")
    assert "hunter2" not in redact('{"passkey": "hunter2", "key": "hunter2"}')
    assert "pub1ic" not in redact("/SNMP_COMMUNITY/pub1ic and SNMP_COMMUNITY|pub1ic")
    assert "k3y" not in redact("ip ospf message-digest-key 1 md5 k3y")
    obj = {
        "TACPLUS": {"global": {"passkey": "hunter2", "timeout": "5"}},
        "SNMP_COMMUNITY": {"pub1ic": {"TYPE": "RO"}},
        "patch": [{"op": "add", "path": "/TACPLUS_SERVER/1.1.1.1/passkey", "value": "hunter2"}],
        "delta": ["router bgp 65001", " neighbor 10.0.0.1 password s3cret"],
    }
    text = json.dumps(redact_obj(obj))
    assert "hunter2" not in text and "s3cret" not in text and "pub1ic" not in text
    assert json.loads(text)["TACPLUS"]["global"]["timeout"] == "5"  # not over-redacted


def test_step_details_redacted_at_store_and_hidden_from_viewers(env: Env) -> None:
    plan = make_plan()
    job = env.store.save_plan(plan)
    env.store.add_step(
        job.job_id,
        "frr-apply",
        "applied",
        "leaf1",
        detail={"delta": [" neighbor 10.0.0.1 password s3cret"]},
    )
    raw = sqlite3.connect(env.store.path).execute("SELECT detail_json FROM job_steps").fetchall()
    assert "s3cret" not in json.dumps(raw) and REDACTED in json.dumps(raw)
    viewer = env.client.get(f"/api/v1/jobs/{job.job_id}", headers=env.h("viewer")).json()
    assert viewer["steps"] and all("detail" not in s for s in viewer["steps"])
    op = env.client.get(f"/api/v1/jobs/{job.job_id}", headers=env.h("operator")).json()
    assert op["steps"][0]["detail"]["detail"]["delta"] == [
        f" neighbor 10.0.0.1 password {REDACTED}"
    ]


def test_backup_files_are_redacted_but_memory_copy_is_not(tmp_path: Path) -> None:
    fab = SimFabric()
    dev = fab.devices["leaf1"]
    dev.config_db["TACPLUS"] = {"global": {"passkey": "hunter2"}}
    dev.saved_config_db["TACPLUS"] = {"global": {"passkey": "hunter2"}}
    client = SonicClient(fab.transport(fab.gen, "leaf1"))
    b = take_backup(client, tmp_path / "backups", plan_id="a" * 32, job_id="j", meta={})
    for f in b.path.iterdir():
        assert "hunter2" not in f.read_text(), f.name
        assert f.stat().st_mode & 0o077 == 0
    assert b.config_db["TACPLUS"]["global"]["passkey"] == "hunter2"  # verification copy


def test_evidence_results_and_manifest_are_redacted(tmp_path: Path) -> None:
    rec = EvidenceRecorder(tmp_path, environment="full", operation="t", git=lambda r: {})
    rec.step({"device": "leaf1", "step": "frr", "detail": {"delta": ["password s3cret"]}})
    rec.set("result", {"tacacs": {"passkey": "hunter2"}})
    rec.snapshot("pre", "leaf1", "x.json", {"passkey": "hunter2"})
    path = rec.finalize("passed")
    for f in path.rglob("*"):
        if f.is_file():
            assert "s3cret" not in f.read_text() and "hunter2" not in f.read_text(), f
    assert verify_bundle(path) == []


# ---------------------------------------------------------------- F8 evidence


def test_verify_refuses_symlinks_and_rehashed_bundles(tmp_path: Path) -> None:
    rec = EvidenceRecorder(tmp_path / "ev", environment="full", operation="t", git=lambda r: {})
    rec.result("x", True)
    path = rec.finalize("passed")
    recorded = manifest_digest(path)
    assert verify_bundle(path, recorded) == []
    outside = tmp_path / "secret.txt"
    outside.write_text("not evidence")
    (path / "snapshots").mkdir(exist_ok=True)
    (path / "snapshots" / "link").symlink_to(outside)
    assert any("symlink" in p for p in verify_bundle(path))
    (path / "snapshots" / "link").unlink()
    link = tmp_path / "bundle-link"
    link.symlink_to(path)
    assert any("symlink" in p for p in verify_bundle(link))
    # an attacker edits a file and re-hashes the manifest: self-consistent, but the DB
    # record no longer matches
    m = json.loads((path / "manifest.json").read_text())
    (path / "results.json").write_text('{"steps": [], "checks": []}')
    import hashlib

    for e in m["files"]:
        if e["path"] == "results.json":
            e["sha256"] = hashlib.sha256((path / "results.json").read_bytes()).hexdigest()
    (path / "manifest.json").write_text(json.dumps(m))
    assert verify_bundle(path) == []  # self-consistent
    assert any("does not match the job record" in p for p in verify_bundle(path, recorded))


# ---------------------------------------------------------------- F9 body limit race


def test_body_limit_is_per_request_under_concurrency() -> None:
    seen: list[int] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        seen.append(len(body))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    mw = BodyLimitMiddleware(app, limit=4096, overrides={HOOK: 65536})

    def chunks(n: int, size: int) -> Any:
        msgs = [
            {"type": "http.request", "body": b"x" * size, "more_body": i < n - 1} for i in range(n)
        ]

        async def receive() -> Any:
            await asyncio.sleep(0)  # yield: let the other request run in between
            return msgs.pop(0)

        return receive

    statuses: list[int] = []

    async def send(msg: Any) -> None:
        if msg["type"] == "http.response.start":
            statuses.append(msg["status"])

    async def main() -> None:
        hook = {"type": "http", "path": HOOK, "headers": []}
        other = {"type": "http", "path": "/api/v1/plans", "headers": []}
        await asyncio.gather(mw(hook, chunks(4, 2048), send), mw(other, chunks(1, 100), send))

    asyncio.run(main())
    assert sorted(statuses) == [200, 200] and sorted(seen) == [100, 8192]
    assert not hasattr(mw, "limit")


# ---------------------------------------------------------------- F10 webhook


def test_webhook_deep_nesting_is_422_and_raw_body_is_capped(tmp_path: Path) -> None:
    env = Env(tmp_path, webhook_raw_body_store_bytes=1024, webhook_burst=50)
    deep = "[" * 100000 + "]" * 100000
    r = env.client.post(HOOK, headers=env.h("alert-ingest"), content=deep)
    assert r.status_code in (413, 422)  # never a 500
    nested = "[" * 5000 + "]" * 5000
    r = env.client.post(HOOK, headers=env.h("alert-ingest"), content=nested)
    assert r.status_code == 422
    big = payload(*[alert(f"A{i}", device="leaf1", pad="x" * 300) for i in range(10)])
    r = env.client.post(HOOK, headers=env.h("alert-ingest"), content=json.dumps(big))
    assert r.status_code == 200, r.text
    stored = (
        sqlite3.connect(env.store.path)
        .execute("SELECT body_json FROM webhook_deliveries")
        .fetchone()[0]
    )
    assert len(stored) < 1200 and "truncated" in stored


# ---------------------------------------------------------------- F11 idempotency


def test_idempotency_keys_are_scoped_and_compared(env: Env) -> None:
    key = {"Idempotency-Key": "same-key-123"}
    a = env.client.post(
        "/api/v1/plans", headers=env.h("alice") | key, json={"targets": ["leaf1"]}
    ).json()
    again = env.client.post(
        "/api/v1/plans", headers=env.h("alice") | key, json={"targets": ["leaf1"]}
    ).json()
    assert again["plan"]["plan_id"] == a["plan"]["plan_id"]  # true retry
    b = env.client.post(
        "/api/v1/plans", headers=env.h("bob") | key, json={"targets": ["leaf1"]}
    ).json()
    assert b["plan"]["plan_id"] != a["plan"]["plan_id"]  # never another caller's plan
    r = env.client.post("/api/v1/plans", headers=env.h("alice") | key, json={"targets": ["leaf2"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "replay_rejected"


def test_store_rejects_reused_keys_for_different_requests(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "db", clock=FakeClock()).init()
    store.save_plan(make_plan(plan_id="a" * 32, targets=["leaf1"]), request_key="k1")
    with pytest.raises(ReplayError):
        store.save_plan(make_plan(plan_id="b" * 32, targets=["leaf2"]), request_key="k1")
    store.create_validation_run("full", "full", "alice", "v1")
    with pytest.raises(ReplayError):
        store.create_validation_run("change", "full", "alice", "v1")
    with pytest.raises(ReplayError):
        store.create_validation_run("full", "full", "bob", "v1")


# ---------------------------------------------------------------- F12 tokens


def test_token_hygiene(tmp_path: Path) -> None:
    tf = tmp_path / "s" / "tokens.json"
    for reserved in ("system", "netops-worker", "anonymous", "system-auto-remediation"):
        with pytest.raises(TokenFileError, match="reserved"):
            create_token(tf, reserved, ["viewer"])
    with pytest.raises(TokenFileError, match="exclusive"):
        create_token(tf, "am", ["alert-ingest", "operator"])
    tok, _ = create_token(tf, "alice", ["viewer"], expires_days=1)
    v = TokenVerifier(tf)
    assert v.verify(tok) is not None
    later = TokenVerifier(tf, now=lambda: datetime.now(UTC) + timedelta(days=2))
    assert later.verify(tok) is None  # expired
    # a legacy entry mixing alert-ingest with other roles is reduced to alert-ingest
    entries = load_tokens(tf)
    tok2, e2 = create_token(tf, "legacy", ["viewer"])
    entries = load_tokens(tf)
    for e in entries:
        if e["id"] == e2["id"]:
            e["roles"] = ["alert-ingest", "admin"]
    tf.write_text(json.dumps(entries))
    p = TokenVerifier(tf).verify(tok2)
    assert p is not None and p.roles == frozenset({"alert-ingest"})
    tf.chmod(0o640)
    with pytest.raises(TokenFileError, match="group/world"):
        TokenVerifier(tf).verify(tok2)


# ---------------------------------------------------------------- F13 fencing


def test_ip_commands_are_classified_by_subcommand() -> None:
    reads = (
        ["ip", "-j", "addr"],
        ["ip", "-j", "-s", "link"],
        ["ip", "-4", "route"],
        ["ip", "-j", "route", "get", "10.0.0.1", "from", "10.0.0.2", "iif", "x"],
    )
    writes = (
        ["ip", "link", "set", "eth1", "down"],
        ["ip", "addr", "add", "1.1.1.1/32", "dev", "lo"],
        ["ip", "route", "flush", "all"],
        ["ip", "-n", "ns1", "addr"],
        ["ip", "-batch", "f"],
    )
    assert not any(is_write(a) for a in reads)
    assert all(is_write(a) for a in writes)


def test_write_phase_steps_and_finish_are_lease_guarded(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "db", clock=FakeClock()).init()
    plan = make_plan()
    store.save_plan(plan)
    store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
    job_id = store.request_execute(plan.plan_id, "carol").job_id
    assert store.claim_job("w1", 30)
    store.set_write_phase(job_id, "in-flight", "x", lease_owner="w1")
    for call in (
        lambda: store.set_write_phase(job_id, "verified", "x", lease_owner="w2"),
        lambda: store.add_step(job_id, "s", "ok", lease_owner="w2"),
        lambda: store.finish(job_id, {}, None, lease_owner="w2"),
    ):
        with pytest.raises(LeaseLostError):
            call()
    assert store.get_job(job_id).write_phase == "in-flight"


# ---------------------------------------------------------------- F2 apply-level binding


def test_apply_steps_refuse_a_delta_other_than_the_approved_one() -> None:
    fab = SimFabric()
    c = SonicClient(fab.transport(fab.gen, "leaf1"))
    with pytest.raises(DiffMismatchError, match="FRR delta"):
        apply_frr(c, fab.gen.candidate_frr("leaf1"), "run1", expected_delta=["something else"])
    with pytest.raises(DiffMismatchError, match="CONFIG_DB patch"):
        apply_config_db(
            c,
            fab.gen.candidate_config_db("leaf1"),
            "run1",
            expected_patch=[{"op": "add", "path": "/X", "value": "y"}],
        )
    assert fab.writes("leaf1") == []


# ---------------------------------------------------------------- F16 error detail


def test_device_errors_are_not_echoed_to_clients(env: Env) -> None:
    env.fab.devices["leaf1"].unreachable = True
    r = env.client.get("/api/v1/devices/leaf1/bgp", headers=env.h("viewer"))
    assert r.status_code == 503
    msg = r.json()["error"]["message"]
    assert "TransportError" in msg and "SimTransport" not in msg and "container" not in msg
