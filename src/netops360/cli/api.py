"""``netops api serve`` and ``netops api token create|list|revoke`` (ADR-0013)."""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Annotated

import typer

from netops360.api.auth import ROLES, TokenFileError, create_token, list_tokens, revoke_token
from netops360.cli.change import ActorOpt, ProfileOpt, actor_of, settings_for, store_for
from netops360.cli.lab import _err
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.host_client import HostClient
from netops360.lab.session import host_transport, switch_transport
from netops360.sonic.client import SonicClient

EXIT_USAGE = 2
# Loopback, or the telemetry bridge gateway so Prometheus/Alertmanager containers
# can reach the API (compose network netops360-telemetry, 172.31.250.0/24).
ALLOWED_BIND = ("127.0.0.1", "::1", "172.31.250.1")

api_app = typer.Typer(no_args_is_help=True, help="HTTP API (FastAPI).")
token_app = typer.Typer(no_args_is_help=True, help="API bearer tokens (hash-only storage).")
api_app.add_typer(token_app, name="token")


def parse_listen(listen: str) -> tuple[str, int]:
    host, _, port = listen.rpartition(":")
    host = host.strip("[]")
    try:
        ipaddress.ip_address(host)
        p = int(port)
    except ValueError:
        raise typer.BadParameter(f"--listen must be HOST:PORT, got {listen!r}") from None
    if host not in ALLOWED_BIND:
        raise typer.BadParameter(f"refusing to bind {host}: allowed {', '.join(ALLOWED_BIND)}")
    if not 1024 <= p <= 65535:
        raise typer.BadParameter("port must be 1024-65535")
    return host, p


def docker_clients(gen: GeneratedEnv) -> tuple[dict[str, SonicClient], dict[str, HostClient]]:
    switches = {d.name: SonicClient(switch_transport(gen.env, d)) for d in gen.switches()}
    hosts = {d.name: HostClient(host_transport(gen.env, d)) for d in gen.hosts()}
    return switches, hosts


@api_app.command("serve")
def api_serve(
    listen: Annotated[str, typer.Option("--listen")] = "127.0.0.1:8000",
    env: Annotated[str, typer.Option("--env")] = "full",
    profile: ProfileOpt = None,
) -> None:
    """Serve the API with uvicorn (default 127.0.0.1:8000)."""
    import uvicorn  # noqa: PLC0415

    from netops360.api.app import ApiContext, create_app  # noqa: PLC0415

    host, port = parse_listen(listen)
    settings = settings_for(profile)
    store = store_for(settings)
    repo = settings.repo

    def gen_loader(name: str) -> GeneratedEnv:
        return load_generated(repo / "intent", repo / "artifacts" / "generated", name)

    app = create_app(ApiContext(settings, store, env, gen_loader, docker_clients))
    typer.echo(f"NetOps360 API on http://{host}:{port} (profile {settings.profile}, env {env})")
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=True)


@token_app.command("create")
def token_create(  # noqa: PLR0917 (typer options)
    identity: Annotated[str, typer.Option("--identity")],
    roles: Annotated[str, typer.Option("--roles", help=f"comma-separated: {', '.join(ROLES)}")],
    token_file: Annotated[Path | None, typer.Option("--token-file")] = None,
    out_file: Annotated[
        Path | None,
        typer.Option(
            "--out-file",
            help="Write the token to this existing/new 0600 file IN PLACE (keeps the inode, "
            "e.g. Alertmanager's bind-mounted credentials_file) instead of printing it",
        ),
    ] = None,
    expires_days: Annotated[
        int | None, typer.Option("--expires-days", help="Token lifetime in days (default: none)")
    ] = None,
    profile: ProfileOpt = None,
) -> None:
    """Create a token; prints it ONCE (only its SHA-256 is stored)."""
    settings = settings_for(profile)
    path = token_file or settings.token_file
    try:
        token, entry = create_token(
            path,
            identity,
            [r.strip() for r in roles.split(",") if r],
            expires_days=expires_days,
        )
    except TokenFileError as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    typer.echo(f"token id {entry['id']} identity {entry['identity']} roles {entry['roles']}")
    if out_file is not None:
        import os  # noqa: PLC0415

        fd = os.open(out_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(token)
        out_file.chmod(0o600)
        typer.echo(f"stored hash only in {path}; token written to {out_file} (not printed)")
        return
    typer.echo(f"stored hash only in {path}; the token is shown once:")
    typer.echo(token)


@token_app.command("list")
def token_list(
    token_file: Annotated[Path | None, typer.Option("--token-file")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    profile: ProfileOpt = None,
) -> None:
    """List tokens: id, identity, roles, created. Never prints hashes or tokens."""
    import json  # noqa: PLC0415

    settings = settings_for(profile)
    path = token_file or settings.token_file
    try:
        rows = list_tokens(path)
    except TokenFileError as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    if as_json:
        typer.echo(json.dumps(rows, indent=1, sort_keys=True))
        return
    typer.echo(f"{'ID':<14} {'IDENTITY':<24} {'CREATED':<28} ROLES")
    for r in rows:
        typer.echo(
            f"{r['id']!s:<14} {r['identity']!s:<24} {r['created_at'] or '-'!s:<28} "
            f"{','.join(r['roles'] or [])}"
        )
    typer.echo(f"{len(rows)} token(s) in {path}")


@token_app.command("revoke")
def token_revoke(
    token_id: Annotated[str, typer.Argument(help="Token id from 'netops api token list'")],
    token_file: Annotated[Path | None, typer.Option("--token-file")] = None,
    actor: ActorOpt = None,
    profile: ProfileOpt = None,
) -> None:
    """Revoke (delete) a token by id. The running API stops accepting it at the next
    request (it reloads the token file on change). Audited."""
    settings = settings_for(profile)
    path = token_file or settings.token_file
    who = actor_of(actor)
    try:
        entry = revoke_token(path, token_id)
    except TokenFileError as exc:
        _err(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    store_for(settings).audit(who, "api.token.revoke", token_id, "ok", entry)
    typer.echo(f"revoked token {entry['id']} identity {entry['identity']} roles {entry['roles']}")
