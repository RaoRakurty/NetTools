"""``netops telemetry ...``: polling exporter, stack status, local env, dashboards (Slice E)."""

from __future__ import annotations

import json
import os
import secrets
import signal
import sys
import threading
from pathlib import Path
from types import FrameType
from typing import Annotated

import typer

from netops360.errors import NetOps360Error
from netops360.telemetry.dashboards import render_dashboards
from netops360.telemetry.exporter import (
    ExporterConfig,
    build_exporter,
    default_listen,
    parse_listen,
    run_cycle,
    serve,
)
from netops360.telemetry.logs import setup_logging
from netops360.telemetry.status import stack_status

EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_PRECONDITION = 4

telemetry_app = typer.Typer(no_args_is_help=True, help="Polling exporter and monitoring stack.")

EnvOpt = Annotated[str, typer.Option("--env", help="Environment name.")]
IntentDir = Annotated[Path, typer.Option("--intent-dir")]
GenDir = Annotated[Path, typer.Option("--generated-dir")]

ENV_FILE_KEYS = ("GRAFANA_ADMIN_PASSWORD", "NETOPS_UID", "NETOPS_GID")
WEBHOOK_TOKEN_FILE = Path("telemetry/secrets/alertmanager_webhook_token")


def _err(msg: str) -> None:
    typer.echo(msg, err=True)


@telemetry_app.command("exporter")
def exporter_cmd(  # noqa: PLR0917 (Typer options)
    env: EnvOpt = "full",
    listen: Annotated[
        str, typer.Option("--listen", help="HOST:PORT (default from intent/telemetry.yml).")
    ] = "",
    interval: Annotated[float, typer.Option("--interval", help="Seconds (default intent).")] = 0,
    concurrency: Annotated[int, typer.Option("--concurrency", min=1, max=16)] = 4,
    device_timeout: Annotated[float, typer.Option("--device-timeout", min=1)] = 10.0,
    once: Annotated[
        bool, typer.Option("--once", help="Poll once, print the exposition, exit (no server).")
    ] = False,
    intent_dir: IntentDir = Path("intent"),
    generated_dir: GenDir = Path("artifacts/generated"),
) -> None:
    """Poll every switch read-only and serve Prometheus metrics until SIGTERM/SIGINT."""
    logger = setup_logging()
    try:
        host, port, intent_interval = default_listen(intent_dir, env)
        if listen:
            host, port = parse_listen(listen)
        else:
            parse_listen(f"{host}:{port}")
        cfg = ExporterConfig(
            env=env,
            intent_dir=intent_dir,
            generated_dir=generated_dir,
            interval_s=interval or float(intent_interval),
            listen_host=host,
            listen_port=port,
            concurrency=concurrency,
            device_timeout_s=device_timeout,
        )
        exporter = build_exporter(cfg)
    except ValueError as exc:
        _err(f"usage: {exc}")
        raise typer.Exit(EXIT_USAGE) from None
    except NetOps360Error as exc:
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_PRECONDITION) from None
    if once:
        run_cycle(exporter, logger)
        sys.stdout.write(exporter.metrics_text())
        return
    stop = threading.Event()

    def _stop(signum: int, _frame: FrameType | None) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    serve(exporter, logger, stop)


@telemetry_app.command("status")
def status_cmd(
    exporter_url: Annotated[
        str, typer.Option("--exporter-url", help="Exporter metrics URL.")
    ] = "http://172.31.250.1:9180/metrics",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Exporter + Prometheus/Alertmanager/Grafana health (read-only HTTP GETs)."""
    checks = stack_status(exporter_url)
    if as_json:
        typer.echo(
            json.dumps(
                [{"name": c.name, "ok": c.ok, "detail": c.detail, **c.data} for c in checks],
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for c in checks:
            typer.echo(f"{'OK  ' if c.ok else 'FAIL'}  {c.name:<13} {c.detail}")
            firing = c.data.get("firing")
            if firing:
                typer.echo(f"      firing alerts: {', '.join(firing)}")
    if not all(c.ok for c in checks):
        raise typer.Exit(EXIT_FAILED)


def _read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                out[key.strip()] = value.strip()
    return out


@telemetry_app.command("init-env")
def init_env_cmd(
    env_file: Annotated[Path, typer.Option("--env-file")] = Path(".env"),
) -> None:
    """Create git-ignored local secrets for the compose stack if absent (never prints them).

    * ``.env``: GRAFANA_ADMIN_PASSWORD (random), NETOPS_UID/NETOPS_GID (this user)
    * ``telemetry/secrets/alertmanager_webhook_token``: random placeholder bearer
      token until the Slice G API exists
    * ``tmp/telemetry/alertmanager``: Alertmanager data dir owned by this user
    """
    current = _read_env(env_file)
    additions: list[str] = []
    if not current.get("GRAFANA_ADMIN_PASSWORD"):
        additions.append(f"GRAFANA_ADMIN_PASSWORD={secrets.token_urlsafe(24)}")
    if not current.get("NETOPS_UID"):
        additions.append(f"NETOPS_UID={os.getuid()}")
    if not current.get("NETOPS_GID"):
        additions.append(f"NETOPS_GID={os.getgid()}")
    if additions:
        fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write("".join(f"{line}\n" for line in additions))
        env_file.chmod(0o600)
    names = [a.split("=", 1)[0] for a in additions]
    typer.echo(f"{env_file}: {'added ' + ', '.join(names) if names else 'already complete'}")
    WEBHOOK_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not WEBHOOK_TOKEN_FILE.exists():
        fd = os.open(WEBHOOK_TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_urlsafe(32))
        typer.echo(f"{WEBHOOK_TOKEN_FILE}: created (placeholder until Slice G)")
    am_data = Path("tmp/telemetry/alertmanager")
    am_data.mkdir(parents=True, exist_ok=True)
    am_data.chmod(0o700)


@telemetry_app.command("dashboards")
def dashboards_cmd(
    out_dir: Annotated[Path, typer.Option("--out-dir")] = Path("grafana/dashboards"),
    check: Annotated[bool, typer.Option("--check", help="Fail if files differ.")] = False,
) -> None:
    """Render the provisioned Grafana dashboards (stable UIDs) from code."""
    stale = []
    for name, content in render_dashboards().items():
        path = out_dir / name
        if check:
            if not path.exists() or path.read_text() != content:
                stale.append(str(path))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            typer.echo(f"wrote {path}")
    if stale:
        _err("dashboards differ from generator: " + ", ".join(stale))
        raise typer.Exit(3)
    if check:
        typer.echo("dashboards up to date")
