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
from netops360.errors import CommandError, LabError, RecoveryRequiredError, TransportError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.inventory.loader import load_and_validate
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.lifecycle import (
    REDEPLOY_ENV,
    Lab,
    check_single_node_plan,
    redeploy_generations,
)
from netops360.lab.redeploy import RedeployHooks, RedeployUsageError, VmHooks, execute, prepare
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
        env: str = "full",
    ) -> None:
        self.calls: list[list[str]] = []
        self.running = ALL_NODES if running is None else running
        self.plan = plan_json(["leaf3"]) if plan is None else plan
        self.apply_rc = apply_rc
        self.running_after = running_after
        self.env = env
        self.applied = False
        self.topology_at_dry_run: str | None = None

    def __call__(self, argv: list[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
        self.calls.append(argv)
        if argv[:2] == ["docker", "ps"]:
            names = self.running_after if (self.applied and self.running_after) else self.running
            rows = [
                {"Names": f"clab-netops360-{self.env}-{n}", "State": "running", "Status": "Up"}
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
    lab = Lab(tmp_path / "repo", gen.env, runner)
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


# ------------------------------------------------------------------ sonic-vm phases


@pytest.fixture
def gen_vm(tmp_path: Path) -> GeneratedEnv:
    """full-gnmi: leaf3 is sonic-vm, every other switch sonic-vs."""
    out = tmp_path / "generated-vm"
    env = "full-gnmi"
    write_environment(render_environment(load_and_validate(REPO_INTENT), env), out / env)
    return load_generated(REPO_INTENT, out, env)


class VmCalls:
    """Unit-test fixture: ordered log of every hook call, with scripted outcomes."""

    def __init__(
        self,
        *,
        boot_ok: bool = True,
        val_ok: bool = True,
        removed: bool = True,
        rekey: bool | Exception = True,
        tls: bool | Exception | None = True,
        forget_error: Exception | None = None,
        precheck_error: Exception | None = None,
    ) -> None:
        self.events: list[str] = []
        self.boot_ok, self.val_ok, self.removed = boot_ok, val_ok, removed
        self.rekey, self.tls = rekey, tls
        self.forget_error, self.precheck_error = forget_error, precheck_error

    def vm_hooks(self) -> VmHooks:
        def precheck(node: str) -> None:
            self.events.append(f"precheck:{node}")
            if self.precheck_error is not None:
                raise self.precheck_error

        def forget(node: str, rec: EvidenceRecorder) -> bool:
            self.events.append(f"forget:{node}")
            if self.forget_error is not None:
                raise self.forget_error
            return self.removed

        def rekey(node: str, rec: EvidenceRecorder) -> bool:
            self.events.append(f"rekey:{node}")
            if isinstance(self.rekey, Exception):
                raise self.rekey
            return self.rekey

        def tls(node: str, rec: EvidenceRecorder) -> bool:
            self.events.append(f"tls:{node}")
            if isinstance(self.tls, Exception):
                raise self.tls
            return bool(self.tls)

        return VmHooks(precheck, forget, rekey, None if self.tls is None else tls)

    def hooks(self, *, with_vm: bool = True) -> RedeployHooks:
        def bootstrap(device: str, rec: EvidenceRecorder) -> bool:
            self.events.append(f"bootstrap:{device}")
            return self.boot_ok

        def validate(rec: EvidenceRecorder) -> bool:
            self.events.append("validate")
            return self.val_ok

        clock = iter(float(i * 10) for i in range(100))
        return RedeployHooks(
            bootstrap,
            validate,
            dict,
            lambda: None,
            monotonic=lambda: next(clock),
            vm=self.vm_hooks() if with_vm else None,
        )


def _vm_run(
    tmp_path: Path, gen_vm: GeneratedEnv, calls: VmCalls
) -> tuple[ScriptedRunner, EvidenceRecorder, bool]:
    runner = ScriptedRunner(env="full-gnmi")
    lab = deployed_lab(tmp_path, gen_vm, runner)
    hooks = calls.hooks()
    prepared = prepare(lab, gen_vm, "leaf3", hooks)
    assert prepared.platform == "sonic-vm"
    rec = recorder(tmp_path)
    ok = execute(lab, prepared, rec, hooks, authorized_by="flag", echo=lambda _: None)
    return runner, rec, ok


def _checks(rec: EvidenceRecorder) -> list[tuple[str, bool]]:
    return [(r["check"], r["passed"]) for r in rec.results]


def test_vs_target_never_calls_vm_hooks(tmp_path: Path, gen: GeneratedEnv) -> None:
    lab = deployed_lab(tmp_path, gen, ScriptedRunner())
    calls = VmCalls()
    hooks = calls.hooks()  # VM hooks configured, but leaf3 is sonic-vs in env full
    prepared = prepare(lab, gen, "leaf3", hooks)
    assert prepared.platform == "sonic-vs"
    rec = recorder(tmp_path)
    assert execute(lab, prepared, rec, hooks, authorized_by="flag") is True
    assert calls.events == ["bootstrap:leaf3", "validate"]
    assert [r["check"] for r in rec.results] == [
        "clab-reconcile-plan", "node-recreated", "node-bootstrap",
    ]  # fmt: skip
    assert set(rec.meta["redeploy_timings"]) == {
        "recreate_s", "recreate_plus_bootstrap_s", "total_s",
    }  # fmt: skip


def test_vm_path_order_results_and_timings(tmp_path: Path, gen_vm: GeneratedEnv) -> None:
    calls = VmCalls()
    runner, rec, ok = _vm_run(tmp_path, gen_vm, calls)
    assert ok is True
    assert calls.events == [
        "precheck:leaf3", "forget:leaf3", "rekey:leaf3", "bootstrap:leaf3", "tls:leaf3",
        "validate",
    ]  # fmt: skip
    assert runner.calls[1][:2] == ["containerlab", "deploy"]  # precheck before the preview
    assert _checks(rec) == [
        ("clab-reconcile-plan", True), ("node-recreated", True), ("vm-host-key-forget", True),
        ("vm-ssh-rekey", True), ("node-bootstrap", True), ("vm-gnmi-tls", True),
    ]  # fmt: skip
    by_name = {r["check"]: r["detail"] for r in rec.results}
    assert by_name["vm-host-key-forget"] == {"removed": True}
    # fake clock: +10 s per monotonic() call
    assert by_name["vm-ssh-rekey"]["seconds"] == 10.0
    assert by_name["vm-ssh-rekey"]["seconds_since_recreate_start"] == 30.0
    assert by_name["vm-gnmi-tls"]["seconds"] == 10.0
    assert rec.meta["redeploy_timings"] == {
        "recreate_s": 10.0, "ssh_rekey_s": 10.0, "recreate_plus_bootstrap_s": 40.0,
        "gnmi_tls_s": 10.0, "total_s": 70.0,
    }  # fmt: skip
    assert rec.meta["redeploy_node"]["platform"] == "sonic-vm"


def test_vm_target_without_vm_hooks_is_refused_before_mutation(
    tmp_path: Path, gen_vm: GeneratedEnv
) -> None:
    runner = ScriptedRunner(env="full-gnmi")
    lab = deployed_lab(tmp_path, gen_vm, runner)
    with pytest.raises(LabError, match="sonic-vm phases"):
        prepare(lab, gen_vm, "leaf3", VmCalls().hooks(with_vm=False))
    assert runner.calls == []
    # execute() refuses too, before the reconcile, when handed hooks without them
    prepared = prepare(lab, gen_vm, "leaf3", VmCalls().hooks())
    no_vm = VmCalls().hooks(with_vm=False)
    with pytest.raises(LabError, match="sonic-vm phases"):
        execute(lab, prepared, recorder(tmp_path), no_vm, authorized_by="flag")
    assert not runner.applied


def test_vm_precheck_failure_is_refused_before_mutation(
    tmp_path: Path, gen_vm: GeneratedEnv
) -> None:
    runner = ScriptedRunner(env="full-gnmi")
    lab = deployed_lab(tmp_path, gen_vm, runner)
    calls = VmCalls(precheck_error=LabError("no lab CA"))
    with pytest.raises(LabError, match="no lab CA"):
        prepare(lab, gen_vm, "leaf3", calls.hooks())
    assert not any(c[0] == "containerlab" for c in runner.calls)


def test_vs_nodes_of_a_vm_env_take_the_vs_path(tmp_path: Path, gen_vm: GeneratedEnv) -> None:
    runner = ScriptedRunner(env="full-gnmi", plan=plan_json(["leaf1"]))
    lab = deployed_lab(tmp_path, gen_vm, runner)
    calls = VmCalls()
    hooks = calls.hooks()
    prepared = prepare(lab, gen_vm, "leaf1", hooks)
    assert execute(lab, prepared, recorder(tmp_path), hooks, authorized_by="x") is True
    assert calls.events == ["bootstrap:leaf1", "validate"]


@pytest.mark.parametrize(
    "rekey", [False, TransportError("ssh to admin@172.30.100.23 failed: Connection refused")]
)
def test_vm_rekey_failure_is_recovery_required(
    tmp_path: Path, gen_vm: GeneratedEnv, rekey: bool | Exception
) -> None:
    calls = VmCalls(rekey=rekey)
    with pytest.raises(RecoveryRequiredError, match="not manageable over SSH"):
        _vm_run(tmp_path, gen_vm, calls)
    assert calls.events == ["precheck:leaf3", "forget:leaf3", "rekey:leaf3"]  # no bootstrap


def test_vm_forget_error_is_recovery_required(tmp_path: Path, gen_vm: GeneratedEnv) -> None:
    calls = VmCalls(forget_error=OSError("ssh-keygen: not found"))
    with pytest.raises(RecoveryRequiredError, match="host key could not be dropped"):
        _vm_run(tmp_path, gen_vm, calls)
    assert calls.events == ["precheck:leaf3", "forget:leaf3"]


def test_vm_no_pinned_key_is_fine(tmp_path: Path, gen_vm: GeneratedEnv) -> None:
    _, rec, ok = _vm_run(tmp_path, gen_vm, VmCalls(removed=False))
    assert ok is True
    assert rec.results[2]["detail"] == {"removed": False}


def test_vm_bootstrap_failure_skips_tls_and_validation(
    tmp_path: Path, gen_vm: GeneratedEnv
) -> None:
    calls = VmCalls(boot_ok=False)
    _, rec, ok = _vm_run(tmp_path, gen_vm, calls)
    assert ok is False
    assert calls.events[-1] == "bootstrap:leaf3"
    assert _checks(rec)[-1] == ("node-bootstrap", False)


@pytest.mark.parametrize("tls", [False, CommandError("GCU dry run rejected the gNMI TLS patch")])
def test_vm_tls_failure_fails_and_skips_validation(
    tmp_path: Path, gen_vm: GeneratedEnv, tls: bool | Exception
) -> None:
    calls = VmCalls(tls=tls)
    _, rec, ok = _vm_run(tmp_path, gen_vm, calls)
    assert ok is False
    assert calls.events[-2:] == ["bootstrap:leaf3", "tls:leaf3"]  # no validation
    assert _checks(rec)[-1] == ("vm-gnmi-tls", False)
    if isinstance(tls, Exception):
        assert "GCU dry run rejected" in rec.results[-1]["detail"]["error"]
    assert "gnmi_tls_s" in rec.meta["redeploy_timings"]


def test_vm_not_a_gnmi_target_skips_tls(tmp_path: Path, gen_vm: GeneratedEnv) -> None:
    calls = VmCalls(tls=None)
    _, rec, ok = _vm_run(tmp_path, gen_vm, calls)
    assert ok is True
    assert "tls:leaf3" not in calls.events and calls.events[-1] == "validate"
    assert rec.results[-1]["detail"]["skipped"].startswith("not a gNMI target")


def test_vm_validation_failure_is_reported(tmp_path: Path, gen_vm: GeneratedEnv) -> None:
    calls = VmCalls(val_ok=False)
    _, rec, ok = _vm_run(tmp_path, gen_vm, calls)
    assert ok is False and calls.events[-1] == "validate"
    assert rec.meta["redeploy_timings"]["total_s"] > 0
