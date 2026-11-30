"""Offline fixtures for the Slice D job system (unit-test fixtures only)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from netops360.config import Settings
from netops360.deployment.checks import check_bgp_hold
from netops360.deployment.executor import ExecHooks
from netops360.jobs.store import JobStore
from netops360.lab.generated import GeneratedEnv
from netops360.planning.builder import build_plan
from netops360.planning.models import ChangePlan, DeviceDiff, Operation, PrecheckResult, Stage
from netops360.planning.prechecks import PRECHECK_NAMES
from netops360.planning.snapshot import read_state
from netops360.sonic.client import SonicClient
from netops360.validation.live import (
    CheckResult,
    LiveContext,
    bgp_established,
    check_running_vs_intended,
)

from sim_fabric import SimFabric

GIT = {"revision": "0" * 40, "dirty": False}


def fake_git(_repo: Path) -> dict[str, Any]:
    return dict(GIT)


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.t = start or datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
        self.mono = 1000.0

    def now(self) -> datetime:
        return self.t

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)
        self.mono += seconds


def settings_for(tmp: Path, **over: Any) -> Settings:
    data: dict[str, Any] = {
        "repo": tmp,
        "db_path": tmp / "state" / "netops360.db",
        "backups_dir": tmp / "backups",
        "evidence_dir": tmp / "evidence",
        "worker_lease_s": 30,
        "worker_heartbeat_s": 1,
        "lock_ttl_s": 60,
    }
    data.update(over)
    return Settings.model_validate(data)


def make_plan(
    *,
    plan_id: str = "a" * 32,
    creator: str = "alice",
    targets: list[str] | None = None,
    created: datetime | None = None,
    expiry_s: int = 1800,
    ops: bool = True,
    prechecks_pass: bool = True,
) -> ChangePlan:
    """A sealed plan with synthetic content (no network) for store tests."""
    created = created or datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
    targets = targets or ["leaf1"]
    from netops360.clock import iso

    diff = {
        t: DeviceDiff(
            config_db_patch=[], frr_delta=["router bgp 1", " timers bgp 3 9", "exit"] if ops else []
        )
        for t in targets
    }
    operations = (
        [Operation(seq=1, stage="canary", device=targets[0], kind="frr-apply", detail={"lines": 3})]
        if ops
        else []
    )
    from netops360.planning.models import diff_digest, precheck_digest

    pre = [
        PrecheckResult(device=t, check="bgp-established", passed=prechecks_pass) for t in targets
    ]
    return ChangePlan(
        plan_id=plan_id,
        created_at=iso(created),
        creator=creator,
        environment="full",
        git_sha=GIT["revision"],
        git_dirty=False,
        intent_sha256="1" * 64,
        generated_manifest_sha256="2" * 64,
        targets=targets,
        current_state_snapshot_digest="3" * 64,
        device_snapshot_digests=dict.fromkeys(targets, "4" * 64),
        diff=diff,
        diff_digest=diff_digest(diff),
        prechecks=pre,
        precheck_result_digest=precheck_digest(pre),
        risk="medium" if ops else "none",
        blast_radius={"devices": targets},
        approval_requirement="single-approver" if ops else "none",
        expires_at=iso(created + timedelta(seconds=expiry_s)),
        recovery_strategy={"config_db": "gcu"},
        stages=[Stage(name="canary", devices=[targets[0]])] if ops else [],
        operations=operations,
    ).sealed()


# ------------------------------------------------------------------ executor hooks (sim)


def sim_prechecks(
    gen: GeneratedEnv, client: SonicClient, *, frr_text: str, recovery_holds: dict[str, str]
) -> tuple[list[PrecheckResult], dict[str, Any]]:
    res = []
    for name in PRECHECK_NAMES:
        passed = True
        if name == "bgp-established":
            passed = bgp_established(
                client, gen.expectations["bgp"]["devices"][client.device]
            ).passed
        elif name == "not-held-for-recovery":
            passed = client.device not in recovery_holds
        res.append(PrecheckResult(device=client.device, check=name, passed=passed))
    return res, {}


def sim_postcheck(ctx: LiveContext, device: str, *, intended: bool) -> list[CheckResult]:
    c = ctx.switches[device]
    out = [bgp_established(c, ctx.gen.expectations["bgp"]["devices"][device])]
    if intended:
        out += [check_running_vs_intended(c, ctx.gen), check_bgp_hold(ctx, device)]
    return out


def sim_stage_gate(ctx: LiveContext) -> list[CheckResult]:
    return [
        bgp_established(c, ctx.gen.expectations["bgp"]["devices"][n])
        for n, c in sorted(ctx.switches.items())
    ]


def sim_fabric_snapshot(ctx: LiveContext, _url: str | None = None) -> dict[str, Any]:
    sw = {}
    for n, c in sorted(ctx.switches.items()):
        nb = c.bgp_neighbors()
        sw[n] = {
            "bgp": {ip: x.state for ip, x in sorted(nb.items())},
            "bgp_hold_ms": {ip: x.hold_ms for ip, x in sorted(nb.items())},
            "config_digest": read_state(c).digest(ctx.gen),
        }
    return {
        "switches": sw,
        "reachability": {"sim": True},
        "telemetry": {"status": "not-configured"},
    }


def sim_suite(ctx: LiveContext, **_: Any) -> bool:
    return all(r.passed for r in sim_stage_gate(ctx))


SIM_HOOKS = ExecHooks(
    prechecks=sim_prechecks,
    device_postcheck=sim_postcheck,
    stage_gate=sim_stage_gate,
    fabric_snapshot=sim_fabric_snapshot,
    suite=sim_suite,
)


def sim_clients(fabric: SimFabric) -> dict[str, SonicClient]:
    return {n: SonicClient(fabric.transport(fabric.gen, n)) for n in fabric.devices}


def sim_plan(
    fabric: SimFabric,
    store: JobStore,
    targets: list[str] | None = None,
    creator: str = "alice",
    expiry_s: int = 1800,
) -> ChangePlan:
    gen = fabric.gen
    return build_plan(
        gen,
        sim_clients(fabric),
        targets or [d.name for d in gen.switches()],
        creator,
        clock=store.clock,
        expiry_s=expiry_s,
        leaf_batch_size=2,
        recovery_holds=store.recovery_holds(),
        git=fake_git,
        prechecks_fn=sim_prechecks,
    )
