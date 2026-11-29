"""``netops scenario ...``: declarative fault scenarios (Slice C). Disabled by default.

Exit codes: 0 passed, 1 expected behaviour not met (restore verified), 2 bad
scenario/parameters, 4 not authorized / lab precondition failed, 5
RECOVERY_REQUIRED (restore could not be verified).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from netops360.cli.lab import (
    EXIT_FAILED,
    EXIT_LAB,
    EvidenceDir,
    GenDir,
    IntentDir,
    _err,
    _load,
    _recorded_run,
    _require_running,
)
from netops360.errors import AuthorizationError, ScenarioError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.lifecycle import Lab, clab_runner
from netops360.scenarios.framework import AUTH_FLAG, authorize
from netops360.scenarios.runner import run_scenario
from netops360.scenarios.spec import ScenarioSpec, check_params, load_specs, parse_params

EXIT_USAGE = 2

scenario_app = typer.Typer(no_args_is_help=True, help="Fault scenarios (disruptive; opt-in).")
ScenariosDir = Annotated[Path, typer.Option("--scenarios-dir")]


def _specs(directory: Path) -> dict[str, ScenarioSpec]:
    try:
        return load_specs(directory)
    except ScenarioError as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_USAGE) from None


@scenario_app.command("list")
def scenario_list(scenarios_dir: ScenariosDir = Path("scenarios")) -> None:
    """List scenario definitions (reads YAML only; touches nothing)."""
    for s in _specs(scenarios_dir).values():
        params = " ".join(f"{k}=<{p.role or 'value'}>" for k, p in s.params.items())
        typer.echo(f"{s.name:<18} envs={','.join(s.environments):<8} params: {params or '-'}")
        typer.echo(f"  {s.description}")
        typer.echo(f"  blast radius: {', '.join(s.blast_radius.devices)}")


@scenario_app.command("run")
def scenario_run(  # noqa: PLR0917 (typer options)
    name: Annotated[str, typer.Argument(help="Scenario name (see 'netops scenario list').")],
    env: Annotated[str, typer.Option("--env")] = "full",
    param: Annotated[list[str] | None, typer.Option("--param", help="name=value")] = None,
    authorized: Annotated[
        bool, typer.Option(AUTH_FLAG, help="Explicitly authorize this disruptive run.")
    ] = False,
    scenarios_dir: ScenariosDir = Path("scenarios"),
    intent_dir: IntentDir = Path("intent"),
    generated_dir: GenDir = Path("artifacts/generated"),
    evidence_dir: EvidenceDir = Path("artifacts/evidence"),
) -> None:
    """Run one fault scenario (restore always runs; evidence bundle always written)."""
    try:
        how = authorize(authorized)
    except AuthorizationError as exc:
        _err(f"REFUSED: {exc}")
        raise typer.Exit(EXIT_LAB) from None
    specs = _specs(scenarios_dir)
    if name not in specs:
        _err(f"unknown scenario {name!r} (known: {', '.join(sorted(specs)) or 'none'})")
        raise typer.Exit(EXIT_USAGE)
    spec = specs[name]
    if env not in spec.environments:
        _err(f"scenario {name} supports environments {spec.environments}, not {env!r}")
        raise typer.Exit(EXIT_USAGE)
    gen = _load(intent_dir, generated_dir, env)
    try:
        params = parse_params(param or [])
        check_params(spec, params, {n: d.role.value for n, d in gen.devices.items()})
    except ScenarioError as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    _require_running(Lab(Path.cwd(), env, clab_runner), gen)
    typer.echo(f"scenario {name} {params} authorized by {how}")
    typer.echo(f"blast radius: {spec.blast_radius_for(params)}")

    def body(rec: EvidenceRecorder) -> bool:
        outcome = run_scenario(spec, params, gen, rec, how, echo=typer.echo)
        typer.echo(f"scenario {name}: {outcome.status}")
        return outcome.passed

    _recorded_run(gen, evidence_dir, f"scenario-{name}", body)


__all__ = ["EXIT_FAILED", "scenario_app"]
