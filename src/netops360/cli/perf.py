"""``netops perf run``: perf/scale tests + report (docs/performance.md)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from netops360.perf.runner import run_perf, utc_stamp

perf_app = typer.Typer(
    no_args_is_help=True, help="Performance/scale tests (offline + live timing)."
)


def _sizes(value: str) -> list[int]:
    try:
        sizes = sorted({int(x) for x in value.split(",") if x.strip()})
    except ValueError:
        raise typer.BadParameter(
            f"--sizes must be comma-separated integers, got {value!r}"
        ) from None
    if not sizes or any(s < 3 or s > 508 for s in sizes):
        raise typer.BadParameter("each size must be 3..508 switches (synthetic ASN plan)")
    return sizes


@perf_app.command("run")
def perf_run(  # noqa: PLR0917 (typer options)
    sizes: Annotated[str, typer.Option("--sizes", help="Switch counts, comma-separated.")] = (
        "5,50,500"
    ),
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Output dir (default artifacts/evidence/perf/<ts>)."),
    ] = None,
    live: Annotated[
        bool, typer.Option("--live/--no-live", help="Also time the real exporter (read-only).")
    ] = False,
    live_env: Annotated[str, typer.Option("--live-env")] = "full",
    live_runs: Annotated[int, typer.Option("--live-runs", min=1, max=20)] = 5,
    keyword: Annotated[str | None, typer.Option("-k", help="pytest -k filter.")] = None,
    skip_tests: Annotated[
        bool, typer.Option("--skip-tests", help="Only host facts (+ --live timing).")
    ] = False,
) -> None:
    """Run tests/perf (simulated devices) and write results.json + results.md."""
    chosen = _sizes(sizes)
    target = out or Path("artifacts/evidence/perf") / utc_stamp()
    typer.echo(f"perf run -> {target} (sizes {chosen}, live={live})")
    res = run_perf(
        Path.cwd(),
        target,
        chosen,
        live=live,
        live_env=live_env,
        live_runs=live_runs,
        keyword=keyword,
        skip_tests=skip_tests,
    )
    t = res["tests"]
    typer.echo(f"pytest exit {t['exit_code']}: {t['summary']} ({t['wall_s']} s)")
    for line in t.get("failures", []):
        typer.echo(f"  {line}", err=True)
    if res.get("live"):
        typer.echo(f"live cycle s: {res['live']['cycle_s']}")
    typer.echo(f"report: {target / 'results.md'}")
    if t["exit_code"] != 0:
        raise typer.Exit(1)
