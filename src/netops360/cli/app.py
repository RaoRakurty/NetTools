"""``netops`` command-line interface.

Exit codes: 0 success, 1 intent violations / failed checks, 2 usage error,
3 generated artifacts differ from disk (``generate --check``), 4 lab
precondition failed (fail closed) or a disruptive run was not authorized,
5 RECOVERY_REQUIRED after a write.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

import typer

from netops360.cli import change as change_mod
from netops360.cli import doctor as doctor_mod
from netops360.cli import gnmi as gnmi_mod
from netops360.cli import incidents as incidents_mod
from netops360.cli.api import api_app
from netops360.cli.lab import evidence_app, lab_app
from netops360.cli.perf import perf_app
from netops360.cli.scenario import scenario_app
from netops360.cli.telemetry import telemetry_app
from netops360.domain.derive import build_environment
from netops360.domain.models import IntentBundle
from netops360.errors import IntentError
from netops360.inventory.loader import intent_digest, load_and_validate, load_intent
from netops360.rendering.generator import diff_against_disk, render_environment, write_environment

EXIT_VIOLATIONS = 1
EXIT_USAGE = 2
EXIT_DRIFT = 3

app = typer.Typer(no_args_is_help=True, add_completion=False, help="NetOps360 lab automation.")
intent_app = typer.Typer(no_args_is_help=True, help="Inspect and validate the intent tree.")
app.add_typer(intent_app, name="intent")
app.add_typer(lab_app, name="lab")
app.add_typer(evidence_app, name="evidence")
app.add_typer(scenario_app, name="scenario")
app.add_typer(telemetry_app, name="telemetry")
gnmi_mod.register(telemetry_app)
app.add_typer(gnmi_mod.pki_app, name="pki")
app.add_typer(gnmi_mod.ssh_app, name="ssh")
app.add_typer(change_mod.change_app, name="plans")
app.add_typer(change_mod.jobs_app, name="jobs")
app.add_typer(change_mod.worker_app, name="worker")
app.add_typer(change_mod.snapshot_app, name="snapshot")
app.add_typer(change_mod.recovery_app, name="recovery")
app.add_typer(change_mod.locks_app, name="locks")
app.add_typer(api_app, name="api")
app.add_typer(perf_app, name="perf")
incidents_mod.register(app)
app.command("plan")(change_mod.plan_cmd)
app.command("diff")(change_mod.diff_cmd)
app.command("approve")(change_mod.approve_cmd)
app.command("execute")(change_mod.execute_cmd)
app.command("validate")(change_mod.validate_cmd)

IntentDir = Annotated[Path, typer.Option("--intent-dir", help="Intent tree root.")]
EnvOpt = Annotated[str, typer.Option("--env", help="Environment name, or 'all'.")]


def _echo_err(message: str) -> None:
    typer.echo(message, err=True)


def _fail_violations(exc: IntentError) -> typer.Exit:
    _echo_err(f"intent validation FAILED: {len(exc.violations)} violation(s)")
    for v in exc.violations:
        _echo_err(f"  {v}")
    return typer.Exit(EXIT_VIOLATIONS)


def _resolve_envs(intent_dir: Path, env: str) -> tuple[IntentBundle, list[str]]:
    """Load (schema only), resolve 'all', then fully validate the chosen envs."""
    try:
        bundle = load_intent(intent_dir)
    except IntentError as exc:
        raise _fail_violations(exc) from None
    if env == "all":
        envs = sorted(bundle.environments)
    elif env in bundle.environments:
        envs = [env]
    else:
        known = ", ".join(sorted(bundle.environments)) or "none"
        _echo_err(f"unknown environment {env!r} (known: {known}, or 'all')")
        raise typer.Exit(EXIT_USAGE)
    try:
        bundle = load_and_validate(intent_dir, envs)
    except IntentError as exc:
        raise _fail_violations(exc) from None
    return bundle, envs


def _table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    cells = [[str(c) for c in row] for row in rows]
    widths = [
        max(len(h), *(len(r[i]) for r in cells)) if cells else len(h) for i, h in enumerate(headers)
    ]
    line = "  ".join(f"{h:<{w}}" for h, w in zip(headers, widths, strict=True))
    sep = "  ".join("-" * w for w in widths)
    body = ["  ".join(f"{c:<{w}}" for c, w in zip(r, widths, strict=True)) for r in cells]
    return "\n".join([line, sep, *body])


@intent_app.command("validate")
def intent_validate(
    env: EnvOpt = "all",
    intent_dir: IntentDir = Path("intent"),
) -> None:
    """Validate the intent tree (global rules plus each selected environment)."""
    bundle, envs = _resolve_envs(intent_dir, env)
    digest = intent_digest(bundle)
    for name in envs:
        typer.echo(f"intent OK: environment {name} (intent-sha256 {digest})")


@intent_app.command("show")
def intent_show(
    env: Annotated[str, typer.Option("--env", help="Environment name.")],
    intent_dir: IntentDir = Path("intent"),
) -> None:
    """Show devices, links and derived BGP sessions for one environment."""
    if env == "all":
        _echo_err("intent show needs a single environment")
        raise typer.Exit(EXIT_USAGE)
    bundle, _ = _resolve_envs(intent_dir, env)
    model = build_environment(bundle, env)
    typer.echo(f"environment {env}  intent-sha256 {intent_digest(bundle)}\n")
    typer.echo(f"Devices ({len(model.devices)})")
    typer.echo(
        _table(
            ["name", "role", "asn", "loopback", "mgmt"],
            [
                [d.name, d.role.value, d.asn or "-", d.loopback or "-", d.mgmt_ipv4]
                for d in model.devices.values()
            ],
        )
    )
    typer.echo(f"\nLinks ({len(model.links)})")
    typer.echo(
        _table(
            ["name", "kind", "a", "z", "prefix"],
            [
                [
                    lk.name,
                    lk.kind,
                    f"{lk.a_device}:{lk.a_port}({lk.a_clab_iface}) {lk.a_ip}",
                    f"{lk.z_device}:{lk.z_port}({lk.z_clab_iface}) {lk.z_ip}",
                    lk.prefix,
                ]
                for lk in model.links
            ],
        )
    )
    sessions = model.sessions()
    typer.echo(f"\nBGP sessions ({len(sessions)} device-side views)")
    typer.echo(
        _table(
            ["device", "local", "peer", "peer_ip", "peer_asn", "import", "export"],
            [
                [
                    s.local_device,
                    f"{s.local_ip} AS{s.local_asn}",
                    s.peer_device,
                    s.peer_ip,
                    s.peer_asn,
                    s.import_policy,
                    s.export_policy,
                ]
                for s in sessions
            ],
        )
    )


@app.command("generate")
def generate(
    env: EnvOpt = "all",
    check: Annotated[bool, typer.Option("--check", help="Fail if disk differs.")] = False,
    intent_dir: IntentDir = Path("intent"),
    output_dir: Annotated[Path, typer.Option("--output-dir")] = Path("artifacts/generated"),
) -> None:
    """Render artifacts/generated/<env>/ from intent (or verify it with --check)."""
    bundle, envs = _resolve_envs(intent_dir, env)
    drift = False
    for name in envs:
        files = render_environment(bundle, name)
        target = output_dir / name
        if check:
            problems = diff_against_disk(files, target)
            if problems:
                drift = True
                _echo_err(f"generated artifacts for {name} are STALE ({target}):")
                for p in problems:
                    _echo_err(f"  {p}")
            else:
                typer.echo(f"up to date: {target} ({len(files)} files)")
        else:
            write_environment(files, target)
            typer.echo(f"generated: {target} ({len(files)} files)")
    if drift:
        _echo_err("run 'make generate' and review the diff")
        raise typer.Exit(EXIT_DRIFT)


@app.command("doctor")
def doctor(
    skip: Annotated[str, typer.Option("--skip", help="Comma-separated checks to skip.")] = "",
) -> None:
    """Read-only host readiness checks (never mutates anything)."""
    names = frozenset(s.strip() for s in skip.split(",") if s.strip())
    typer.echo(doctor_mod.format_table(doctor_mod.run_checks(Path.cwd(), skip=names)))


def main() -> None:
    app()
