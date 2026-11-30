"""``netops lab ...`` and ``netops evidence ...`` commands (Slice B)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from netops360.domain.models import Role
from netops360.errors import (
    AuthorizationError,
    NetOps360Error,
    RecoveryRequiredError,
    ScenarioError,
)
from netops360.evidence.bundle import EvidenceRecorder, verify_bundle
from netops360.lab.bootstrap import run_bootstrap
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.lifecycle import Lab, check_host_resources, clab_runner, read_host_resources
from netops360.lab.redeploy import SONIC_VM, RedeployHooks, RedeployUsageError, execute, prepare
from netops360.lab.redeploy_vm import DEFAULT_SSH_WAIT_S, gnmi_target, sonic_vm_hooks
from netops360.lab.session import make_clients, new_recorder
from netops360.scenarios.framework import authorize
from netops360.scenarios.runner import run_scenario
from netops360.scenarios.spec import load_spec
from netops360.validation.live import ASIC_LIMITATION, LiveContext, bgp_established, check_services
from netops360.validation.suite import run_validation

EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_LAB = 4
EXIT_RECOVERY = 5

lab_app = typer.Typer(no_args_is_help=True, help="Containerlab lifecycle, bootstrap, validation.")
evidence_app = typer.Typer(no_args_is_help=True, help="Evidence bundles.")

EnvOpt = Annotated[str, typer.Option("--env", help="Environment name.")]
IntentDir = Annotated[Path, typer.Option("--intent-dir")]
GenDir = Annotated[Path, typer.Option("--generated-dir")]
EvidenceDir = Annotated[Path, typer.Option("--evidence-dir")]


def _err(msg: str) -> None:
    typer.echo(msg, err=True)


def _load(intent_dir: Path, generated_dir: Path, env: str) -> GeneratedEnv:
    try:
        return load_generated(intent_dir, generated_dir, env)
    except NetOps360Error as exc:
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None


def _require_running(lab: Lab, gen: GeneratedEnv) -> None:
    _, missing = lab.running_devices(sorted(gen.devices))
    if missing:
        _err(f"lab {lab.name} is not running (missing: {', '.join(missing)}); run 'netops lab up'")
        raise typer.Exit(EXIT_LAB)


def _recorded_run(
    gen: GeneratedEnv,
    evidence_dir: Path,
    operation: str,
    body: Callable[[EvidenceRecorder], bool],
) -> None:
    rec = new_recorder(gen, evidence_dir, operation)
    status, code = "failed", EXIT_FAILED
    try:
        ok = body(rec)
        status, code = ("passed", 0) if ok else ("failed", EXIT_FAILED)
    except RecoveryRequiredError as exc:
        rec.result("recovery-required", False, error=str(exc))
        status, code = "recovery-required", EXIT_RECOVERY
        _err(f"RECOVERY_REQUIRED: {exc}")
    except NetOps360Error as exc:
        rec.result("error", False, error=f"{type(exc).__name__}: {exc}")
        _err(f"FAILED: {type(exc).__name__}: {exc}")
    finally:
        path = rec.finalize(status)
        typer.echo(f"evidence bundle: {path} (status {status})")
    if code:
        raise typer.Exit(code)


@lab_app.command("up")
def lab_up(
    env: EnvOpt = "minimal",
    intent_dir: IntentDir = Path("intent"),
    generated_dir: GenDir = Path("artifacts/generated"),
) -> None:
    """Deploy the generated topology (fails closed if stale or the host is busy)."""
    gen = _load(intent_dir, generated_dir, env)
    lab = Lab(Path.cwd(), env, clab_runner)
    try:
        running, missing = lab.running_devices(sorted(gen.devices))
        if not missing:
            typer.echo(f"lab {lab.name} already running ({len(running)} nodes); not redeploying")
            return
        if running:
            raise NetOps360Error(
                f"lab {lab.name} partially running ({running}); run 'netops lab down' first"
            )
        res = read_host_resources()
        check_host_resources(res)
        typer.echo(f"host ok: load1={res.load1:.2f} MemAvailable={res.mem_available_gib:.1f} GiB")
        lab.deploy(gen)
    except NetOps360Error as exc:
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    typer.echo(f"deployed {lab.name} from {lab.topology}")
    for row in lab.status():
        typer.echo(f"  {row['name']:<32} {row['state']:<8} {row['status']}")


@lab_app.command("status")
def lab_status(env: EnvOpt = "minimal") -> None:
    """Show the lab's containers (exit 1 unless all are running)."""
    lab = Lab(Path.cwd(), env, clab_runner)
    try:
        rows = lab.status()
    except NetOps360Error as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_LAB) from None
    if not rows:
        typer.echo(f"lab {lab.name}: not deployed")
        raise typer.Exit(EXIT_FAILED)
    for row in rows:
        typer.echo(f"{row['name']:<32} {row['state']:<8} {row['status']:<24} {row['image']}")
    if any(r["state"] != "running" for r in rows):
        raise typer.Exit(EXIT_FAILED)


@lab_app.command("health")
def lab_health(
    env: EnvOpt = "minimal",
    intent_dir: IntentDir = Path("intent"),
    generated_dir: GenDir = Path("artifacts/generated"),
) -> None:
    """Quick read-only health: services and BGP sessions on every switch."""
    gen = _load(intent_dir, generated_dir, env)
    lab = Lab(Path.cwd(), env, clab_runner)
    _require_running(lab, gen)
    switches, _ = make_clients(gen, None)
    ok = True
    for name, c in sorted(switches.items()):
        for r in (check_services(c), bgp_established(c, gen.expectations["bgp"]["devices"][name])):
            ok &= r.passed
            typer.echo(f"[{'PASS' if r.passed else 'FAIL'}] {r.name:<20} {name} {r.detail}")
    if not ok:
        raise typer.Exit(EXIT_FAILED)


@lab_app.command("down")
def lab_down(env: EnvOpt = "minimal") -> None:
    """Destroy this project's lab only (containerlab destroy --cleanup)."""
    lab = Lab(Path.cwd(), env, clab_runner)
    try:
        lab.destroy()
    except NetOps360Error as exc:
        _err(f"FAILED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    typer.echo(f"destroyed {lab.name}")


@lab_app.command("bootstrap")
def lab_bootstrap(
    env: EnvOpt = "minimal",
    intent_dir: IntentDir = Path("intent"),
    generated_dir: GenDir = Path("artifacts/generated"),
    evidence_dir: EvidenceDir = Path("artifacts/evidence"),
) -> None:
    """Apply intent to a deployed lab (GCU + FRR), persist, verify; writes evidence."""
    gen = _load(intent_dir, generated_dir, env)
    _require_running(Lab(Path.cwd(), env, clab_runner), gen)

    def body(rec: EvidenceRecorder) -> bool:
        switches, hosts = make_clients(gen, rec)
        return run_bootstrap(gen, switches, hosts, rec, echo=typer.echo)

    _recorded_run(gen, evidence_dir, "lab-bootstrap", body)


def _held_locks(profile: str | None) -> Mapping[str, str]:
    """Unexpired device locks and recovery holds from the job store (read-only)."""
    from netops360.clock import parse_iso  # noqa: PLC0415
    from netops360.config import load_settings  # noqa: PLC0415
    from netops360.jobs.store import JobStore  # noqa: PLC0415

    db = load_settings(profile=profile).db
    if not db.is_file():
        return {}
    now = datetime.now(UTC)
    held: dict[str, str] = {}
    for row in JobStore(db).locks():
        if row.get("recovery_hold"):
            held[row["device"]] = f"recovery hold by job {row['holder_job_id']}"
        elif parse_iso(str(row["expires_at"])) > now:
            held[row["device"]] = f"locked by job {row['holder_job_id']} until {row['expires_at']}"
    return held


@lab_app.command("redeploy-node")
def lab_redeploy_node(  # noqa: PLR0917 (typer options)
    env: Annotated[str, typer.Option("--env", help="Environment name (required).")],
    node: Annotated[str, typer.Option("--node", help="SONiC switch to recreate (required).")],
    disruptive: Annotated[
        bool,
        typer.Option(
            "--i-understand-this-is-disruptive",
            help="Authorize recreating the node's container (also NETOPS360_ALLOW_FAULTS=1).",
        ),
    ] = False,
    profile: Annotated[
        str | None, typer.Option("--profile", help="Profile (job store for the lock check).")
    ] = None,
    vm_ssh_wait_s: Annotated[
        int,
        typer.Option(
            "--vm-ssh-wait-s", min=0, help="sonic-vm only: wait this long for the VM's sshd."
        ),
    ] = DEFAULT_SSH_WAIT_S,
    intent_dir: IntentDir = Path("intent"),
    generated_dir: GenDir = Path("artifacts/generated"),
    evidence_dir: EvidenceDir = Path("artifacts/evidence"),
) -> None:
    """DISRUPTIVE: recreate ONE SONiC switch container, bootstrap it, validate the lab.

    Uses a Containerlab single-node reconcile (links to running peers are kept),
    previewed with --dry-run and refused unless it recreates exactly NODE. Hosts are
    refused. A sonic-vm node is also re-keyed (forget its old host key, wait for SSH,
    install the project key) before the bootstrap and gets gNMI mutual TLS re-installed
    after it. Exit 2 unknown/host node, 4 unauthorized or precondition failed,
    1 bootstrap/gNMI TLS/validation failed, 5 RECOVERY_REQUIRED (incl. a recreated
    sonic-vm that is unreachable over SSH).
    """
    try:
        how = authorize(disruptive)
    except AuthorizationError as exc:
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    gen = _load(intent_dir, generated_dir, env)
    lab = Lab(Path.cwd(), env, clab_runner)

    def bootstrap(device: str, rec: EvidenceRecorder) -> bool:
        switches, _ = make_clients(gen, rec)
        return run_bootstrap(gen, {device: switches[device]}, {}, rec, echo=typer.echo)

    def validate(rec: EvidenceRecorder) -> bool:
        switches, hosts = make_clients(gen, rec)
        rec.limitation(ASIC_LIMITATION)
        return run_validation(LiveContext(gen, switches, hosts, rec), echo=typer.echo, bypass=False)

    hooks = RedeployHooks(bootstrap, validate, lambda: _held_locks(profile))
    try:  # refuse before anything changes (the reconcile preview is a --dry-run)
        dev = gen.devices.get(node)
        if dev is not None and dev.platform_kind == SONIC_VM:  # new host key, plaintext gNMI
            vm = sonic_vm_hooks(
                gen, node, gnmi_target(intent_dir, env, node), ssh_wait_s=vm_ssh_wait_s,
                echo=typer.echo,
            )  # fmt: skip
            hooks = replace(hooks, vm=vm)
        prepared = prepare(lab, gen, node, hooks)
    except RedeployUsageError as exc:
        _err(f"usage: {exc}")
        raise typer.Exit(EXIT_USAGE) from None
    except NetOps360Error as exc:
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    typer.echo(f"authorized by {how}; redeploying {node} in {lab.name}")

    def body(rec: EvidenceRecorder) -> bool:
        rec.set("targets", [node])
        return execute(lab, prepared, rec, hooks, authorized_by=how, echo=typer.echo)

    _recorded_run(gen, evidence_dir, f"lab-redeploy-node-{node}", body)


@lab_app.command("validate")
def lab_validate(  # noqa: PLR0917 (typer options)
    env: EnvOpt = "minimal",
    bypass: Annotated[bool, typer.Option("--bypass/--no-bypass")] = True,
    with_faults: Annotated[
        bool,
        typer.Option(
            "--with-faults",
            help="Authorize disruptive-but-restoring checks (full env: fabric-isolation "
            "bypass test). Also enabled by NETOPS360_ALLOW_FAULTS=1.",
        ),
    ] = False,
    scenarios_dir: Annotated[Path, typer.Option("--scenarios-dir")] = Path("scenarios"),
    intent_dir: IntentDir = Path("intent"),
    generated_dir: GenDir = Path("artifacts/generated"),
    evidence_dir: EvidenceDir = Path("artifacts/evidence"),
) -> None:
    """Run the live validation suite (incl. management-bypass negative test)."""
    gen = _load(intent_dir, generated_dir, env)
    _require_running(Lab(Path.cwd(), env, clab_runner), gen)
    how: str | None
    try:
        how = authorize(with_faults)
    except AuthorizationError:
        how = None

    def body(rec: EvidenceRecorder) -> bool:
        switches, hosts = make_clients(gen, rec)
        rec.limitation(ASIC_LIMITATION)
        if sum(1 for d in gen.switches() if d.role is Role.SPINE) < 2:
            rec.limitation("minimal env has one spine: ECMP is not exercised (Slice C)")
        isolation = None
        if how is not None:
            try:
                spec = load_spec(scenarios_dir / "fabric-isolation.yml")
            except ScenarioError as exc:
                raise NetOps360Error(str(exc)) from None

            def isolation(leaf: str) -> bool:
                return run_scenario(spec, {"leaf": leaf}, gen, rec, how, echo=typer.echo).passed

        return run_validation(
            LiveContext(gen, switches, hosts, rec),
            echo=typer.echo,
            bypass=bypass,
            isolation=isolation,
        )

    _recorded_run(gen, evidence_dir, "lab-validate", body)


def _recorded_manifest_sha(bundle: Path, profile: str | None) -> str | None:
    """The manifest SHA-256 the job DB recorded for this bundle (F8), if any job did."""
    from netops360.config import load_settings  # noqa: PLC0415
    from netops360.jobs.store import JobStore  # noqa: PLC0415

    try:
        settings = load_settings(Path.cwd(), profile)
    except NetOps360Error:
        return None
    if not settings.db.is_file() or bundle.is_symlink():
        return None
    job = JobStore(settings.db).job_for_evidence(str(bundle.resolve()))
    return job.evidence_manifest_sha256 if job is not None else None


@evidence_app.command("verify")
def evidence_verify(
    bundle: Annotated[Path, typer.Argument(help="Bundle directory.")],
    profile: Annotated[str | None, typer.Option("--profile", help="Job DB to cross-check")] = None,
) -> None:
    """Recompute every file hash in an evidence bundle (exit 1 on any mismatch).

    Symlinks are refused. When a job in the DB recorded this bundle, its manifest
    SHA-256 must match too (a bundle edited and re-hashed afterwards fails)."""
    expected = _recorded_manifest_sha(bundle, profile)
    problems = verify_bundle(bundle, expected)
    if expected is not None and not problems:
        typer.echo(f"manifest sha256 matches the job record ({expected[:16]}...)")
    if problems:
        _err(f"evidence bundle {bundle} FAILED verification:")
        for p in problems:
            _err(f"  {p}")
        raise typer.Exit(EXIT_FAILED)
    typer.echo(f"evidence bundle {bundle} verified OK")
