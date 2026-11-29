"""Single-node redeploy (``netops lab redeploy-node``): Containerlab argv sequence,
reconcile-plan gate and refusals. Fake runner only; no Docker/Containerlab invoked."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from netops360.cli.app import app
from netops360.errors import LabError, RecoveryRequiredError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.inventory.loader import load_and_validate
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.lifecycle import (
    REDEPLOY_ENV,
    Lab,
    check_single_node_plan,
    redeploy_generations,
)
from netops360.lab.redeploy import RedeployHooks, RedeployUsageError, execute, prepare
from netops360.rendering.generator import render_environment, write_environment

from intent_fixtures import REPO_INTENT

pytestmark = [pytest.mark.unit, pytest.mark.offline]

ALL_NODES = ["host1", "host2", "host3", "leaf1", "leaf2", "leaf3", "spine1", "spine2"]


def plan_json(recreated: list[str], **extra: list[str]) -> str:
    plan: dict[str, Any] = {
        "dry-run": True,
        "deployed-lab": False,
        "added-nodes": [],
        "deleted-nodes": [],
        "recreated-nodes": recreated,
        "started-nodes": [],
        "added-links": [],
        "deleted-endpoints": [],
        "restarted-nodes": [],
        "node-change-reasons": dict.fromkeys(recreated, "config drift: Env"),
    }
    plan.update(extra)
    return json.dumps(plan)


class ScriptedRunner:
    """Answers docker ps / containerlab deploy [--dry-run] like the real tools."""

    def __init__(
        self,
        *,
        running: list[str] | None = None,
        plan: str | None = None,
        apply_rc: int = 0,
        running_after: list[str] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.running = ALL_NODES if running is None else running
        self.plan = plan_json(["leaf3"]) if plan is None else plan
        self.apply_rc = apply_rc
        self.running_after = running_after
        self.applied = False
        self.topology_at_dry_run: str | None = None

    def __call__(self, argv: list[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
        self.calls.append(argv)
        if argv[:2] == ["docker", "ps"]:
            names = self.running_after if (self.applied and self.running_after) else self.running
            rows = [
                {"Names": f"clab-netops360-full-{n}", "State": "running", "Status": "Up"}
                for n in names
            ]
            return 0, "".join(json.dumps(r) + "\n" for r in rows), ""
        if argv[:2] == ["containerlab", "deploy"] and "--dry-run" in argv:
            self.topology_at_dry_run = Path(argv[3]).read_text()
            return 0, self.plan, "INFO Apply plan\n"
        if argv[:2] == ["containerlab", "deploy"]:
            self.applied = True
            return self.apply_rc, "", "" if self.apply_rc == 0 else "boom"
        raise AssertionError(f"unexpected argv {argv}")


@pytest.fixture
def gen(tmp_path: Path) -> GeneratedEnv:
    out = tmp_path / "generated"
    write_environment(render_environment(load_and_validate(REPO_INTENT), "full"), out / "full")
    return load_generated(REPO_INTENT, out, "full")


def deployed_lab(tmp_path: Path, gen: GeneratedEnv, runner: ScriptedRunner) -> Lab:
    lab = Lab(tmp_path / "repo", "full", runner)
    lab.topology.parent.mkdir(parents=True)
    lab.topology.write_bytes(gen.topology_path().read_bytes())  # what 'lab up' leaves
    return lab


class Calls:
    def __init__(self, boot_ok: bool = True, val_ok: bool = True) -> None:
        self.bootstrapped: list[str] = []
        self.validated = 0
        self.boot_ok, self.val_ok = boot_ok, val_ok
        self.host_checked = 0

    def hooks(self, held: dict[str, str] | None = None) -> RedeployHooks:
        def bootstrap(device: str, rec: EvidenceRecorder) -> bool:
            self.bootstrapped.append(device)
            return self.boot_ok

        def validate(rec: EvidenceRecorder) -> bool:
            self.validated += 1
            return self.val_ok

        def host_check() -> None:
            self.host_checked += 1

        clock = iter(float(i * 10) for i in range(100))
        return RedeployHooks(
            bootstrap, validate, lambda: held or {}, host_check, monotonic=lambda: next(clock)
        )


def recorder(tmp_path: Path) -> EvidenceRecorder:
    return EvidenceRecorder(
        tmp_path / "evidence", environment="full", operation="t", git=lambda _: {}
    )


def test_redeploy_argv_sequence_and_single_node_bootstrap(
    tmp_path: Path, gen: GeneratedEnv
) -> None:
    runner = ScriptedRunner()
    lab = deployed_lab(tmp_path, gen, runner)
    generated_bytes = gen.topology_path().read_bytes()
    calls = Calls()
    hooks = calls.hooks()
    prepared = prepare(lab, gen, "leaf3", hooks)
    rec = recorder(tmp_path)
    assert execute(lab, prepared, rec, hooks, authorized_by="flag") is True

    topo = str(lab.topology)
    assert runner.calls == [
        ["docker", "ps", "-a", "--filter", "label=containerlab=netops360-full", "--format",
         "{{json .}}"],
        ["containerlab", "deploy", "-t", topo, "--dry-run", "-f", "json"],
        ["containerlab", "deploy", "-t", topo],
        ["docker", "ps", "-a", "--filter", "label=containerlab=netops360-full", "--format",
         "{{json .}}"],
    ]  # fmt: skip
    assert not any("--node-filter" in c or "destroy" in c for c in runner.calls)
    assert calls.bootstrapped == ["leaf3"] and calls.validated == 1 and calls.host_checked == 1
    # Runtime topology == generated + an env overlay on leaf3 only.
    runtime = yaml.safe_load(lab.topology.read_text())
    generated = yaml.safe_load(gen.topology_path().read_text())
    assert redeploy_generations(runtime) == {"leaf3": prepared.generation}
    del runtime["topology"]["nodes"]["leaf3"]["env"]
    assert runtime == generated
    assert gen.topology_path().read_bytes() == generated_bytes  # generated tree untouched
    names = [r["check"] for r in rec.results]
    assert names == ["clab-reconcile-plan", "node-recreated", "node-bootstrap"]
    assert rec.meta["redeploy_timings"]["total_s"] > 0


def test_previous_generations_are_kept(tmp_path: Path, gen: GeneratedEnv) -> None:
    runner = ScriptedRunner()
    lab = deployed_lab(tmp_path, gen, runner)
    prepare(lab, gen, "leaf3", Calls().hooks())
    runner.plan = plan_json(["leaf1"])
    p2 = prepare(lab, gen, "leaf1", Calls().hooks())
    gens = redeploy_generations(yaml.safe_load(lab.topology.read_text()))
    assert set(gens) == {"leaf1", "leaf3"} and gens["leaf1"] == p2.generation


@pytest.mark.parametrize(
    "plan",
    [
        plan_json(["leaf3", "spine1"]),  # peers would be recreated
        plan_json(["leaf3"], **{"deleted-endpoints": ["spine1:eth3"]}),
        plan_json(["leaf3"], **{"added-links": ["leaf3:eth1"]}),
        plan_json([], **{"added-nodes": ["leaf3"]}),
        plan_json(["leaf3"], **{"some-new-category": ["x"]}),
        "not json",
        json.dumps({"recreated-nodes": ["leaf3"]}),  # not a dry-run answer
    ],
)
def test_unexpected_plan_is_refused_and_topology_restored(
    tmp_path: Path, gen: GeneratedEnv, plan: str
) -> None:
    runner = ScriptedRunner(plan=plan)
    lab = deployed_lab(tmp_path, gen, runner)
    before = lab.topology.read_bytes()
    with pytest.raises(LabError):
        prepare(lab, gen, "leaf3", Calls().hooks())
    assert lab.topology.read_bytes() == before
    assert REDEPLOY_ENV in (runner.topology_at_dry_run or "")
    assert not runner.applied


def test_host_and_unknown_nodes_are_usage_errors(tmp_path: Path, gen: GeneratedEnv) -> None:
    runner = ScriptedRunner()
    lab = deployed_lab(tmp_path, gen, runner)
    with pytest.raises(RedeployUsageError, match="host"):
        prepare(lab, gen, "host3", Calls().hooks())
    with pytest.raises(RedeployUsageError, match="unknown node"):
        prepare(lab, gen, "leaf9", Calls().hooks())
    assert runner.calls == []


def test_other_nodes_down_lock_held_and_busy_host_refused(
    tmp_path: Path, gen: GeneratedEnv
) -> None:
    runner = ScriptedRunner(running=[n for n in ALL_NODES if n != "spine2"])
    lab = deployed_lab(tmp_path, gen, runner)
    with pytest.raises(LabError, match="other nodes not running \\(spine2\\)"):
        prepare(lab, gen, "leaf3", Calls().hooks())

    runner = ScriptedRunner(running=[n for n in ALL_NODES if n != "leaf3"])  # target dead: ok
    lab = deployed_lab(tmp_path / "b", gen, runner)
    with pytest.raises(LabError, match="recovery hold"):
        prepare(lab, gen, "leaf3", Calls().hooks({"leaf3": "recovery hold by job j1"}))

    def busy() -> None:
        raise LabError("host too busy for lab bring-up: load average 9.00 > 3.5")

    hooks = Calls().hooks()
    hooks = RedeployHooks(hooks.bootstrap, hooks.validate, hooks.held_locks, busy)
    with pytest.raises(LabError, match="too busy"):
        prepare(lab, gen, "leaf3", hooks)
    assert not any(c[0] == "containerlab" for c in runner.calls)


def test_reconcile_failure_is_recovery_required(tmp_path: Path, gen: GeneratedEnv) -> None:
    runner = ScriptedRunner(apply_rc=1)
    lab = deployed_lab(tmp_path, gen, runner)
    calls = Calls()
    prepared = prepare(lab, gen, "leaf3", calls.hooks())
    with pytest.raises(RecoveryRequiredError, match="reconcile failed"):
        execute(lab, prepared, recorder(tmp_path), calls.hooks(), authorized_by="flag")
    assert calls.bootstrapped == []

    runner = ScriptedRunner(running_after=["leaf1"])  # leaf3 not running afterwards
    lab = deployed_lab(tmp_path / "b", gen, runner)
    prepared = prepare(lab, gen, "leaf3", calls.hooks())
    with pytest.raises(RecoveryRequiredError, match="not running"):
        execute(lab, prepared, recorder(tmp_path), calls.hooks(), authorized_by="flag")


def test_bootstrap_failure_skips_validation(tmp_path: Path, gen: GeneratedEnv) -> None:
    lab = deployed_lab(tmp_path, gen, ScriptedRunner())
    calls = Calls(boot_ok=False)
    prepared = prepare(lab, gen, "leaf3", calls.hooks())
    assert execute(lab, prepared, recorder(tmp_path), calls.hooks(), authorized_by="x") is False
    assert calls.validated == 0


def test_check_single_node_plan() -> None:
    check_single_node_plan(json.loads(plan_json(["leaf3"])), "leaf3")
    with pytest.raises(LabError, match="exactly"):
        check_single_node_plan(json.loads(plan_json(["leaf1"])), "leaf3")


# ------------------------------------------------------------------ CLI refusals


def _cli(args: list[str], gen: GeneratedEnv) -> Any:
    gen_root = gen.topology_path().parents[2]
    return CliRunner().invoke(
        app,
        ["lab", "redeploy-node", "--env", "full", *args, "--intent-dir", str(REPO_INTENT),
         "--generated-dir", str(gen_root)],
    )  # fmt: skip


def test_cli_refuses_without_authorization(
    gen: GeneratedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NETOPS360_ALLOW_FAULTS", raising=False)
    res = _cli(["--node", "leaf3"], gen)
    assert res.exit_code == 4
    assert "--i-understand-this-is-disruptive" in res.output


def test_cli_usage_errors_for_host_and_unknown_node(
    gen: GeneratedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NETOPS360_ALLOW_FAULTS", "1")
    for node in ("host3", "nosuch"):
        res = _cli(["--node", node], gen)
        assert res.exit_code == 2, res.output


def test_cli_stale_artifacts_fail_closed(
    gen: GeneratedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    topo = gen.topology_path()
    topo.write_text(topo.read_text().replace("192.168.30.10/24", "192.168.30.99/24"))
    res = _cli(["--node", "leaf3", "--i-understand-this-is-disruptive"], gen)
    assert res.exit_code == 4
    assert "STALE" in res.output
