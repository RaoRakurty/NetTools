"""Slice F CLI: ``netops telemetry capabilities|probe|gnmi-tls``, ``netops pki``, ``netops ssh``."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from netops360.config import load_settings
from netops360.errors import NetOps360Error, TransportError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.pki import DEFAULT_PKI_DIR, LabPki
from netops360.telemetry.gnmi import DEFAULT_GNMIC, VERIFIED, GnmiClient
from netops360.telemetry.gnmi_device import (
    discover_service,
    install_tls,
    restart_gnmi_service,
    save_config,
    wait_for_server,
)
from netops360.telemetry.gnmi_probe import GATE, ProbeConfig, run_probe
from netops360.telemetry.gnmi_target import GnmiTargetError, ResolvedTarget, resolve
from netops360.transports.base import CommandResult, RecordingTransport, TransportIdentity
from netops360.transports.ssh import (
    DEFAULT_CREDENTIALS,
    DEFAULT_IDENTITY,
    DEFAULT_KNOWN_HOSTS,
    FileCredentialProvider,
    SshOptions,
    SSHTransport,
    bootstrap_authorized_key,
    ensure_keypair,
    forget_host_key,
    validate_host,
    write_askpass_wrapper,
)

EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_PRECONDITION = 4

pki_app = typer.Typer(no_args_is_help=True, help="Lab-only PKI for gNMI TLS (secrets/pki/).")
ssh_app = typer.Typer(no_args_is_help=True, help="SSH access to sonic-vm nodes.")

EnvOpt = Annotated[str, typer.Option("--env", help="Environment name (or a probe label).")]
DeviceOpt = Annotated[str, typer.Option("--device", help="Device name.")]
AddressOpt = Annotated[
    str | None,
    typer.Option("--address", help="Exploratory override: node IPv4 not taken from intent."),
]
PortOpt = Annotated[int | None, typer.Option("--port", help="gNMI port (default intent/8080).")]
IntentDir = Annotated[Path, typer.Option("--intent-dir")]
PkiDir = Annotated[Path, typer.Option("--pki-dir")]
GnmicOpt = Annotated[str, typer.Option("--gnmic", help="gnmic binary.")]


def _err(msg: str) -> None:
    typer.echo(msg, err=True)


def _resolve(
    intent_dir: Path, env: str, device: str, address: str | None, port: int | None
) -> ResolvedTarget:
    try:
        return resolve(intent_dir, env, device, address=address, port=port)
    except ValueError as exc:
        _err(f"usage: {exc}")
        raise typer.Exit(EXIT_USAGE) from None
    except NetOps360Error as exc:
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_PRECONDITION) from None


def _record_gnmic_calls(rec: EvidenceRecorder, client: GnmiClient, device: str) -> None:
    ident = TransportIdentity("gnmic", device, client.endpoint.address)
    for call in client.calls:
        rec.record_command(
            ident,
            CommandResult(tuple(call["argv"]), call["rc"], "", call["stderr"], call["duration_s"]),
        )


# --------------------------------------------------------------------------- telemetry


def capabilities_cmd(  # noqa: PLR0917 (typer options)
    device: DeviceOpt,
    env: EnvOpt = "full-gnmi",
    address: AddressOpt = None,
    port: PortOpt = None,
    plaintext: Annotated[
        bool, typer.Option("--plaintext", help="Security check only: try without TLS.")
    ] = False,
    intent_dir: IntentDir = Path("intent"),
    pki_dir: PkiDir = DEFAULT_PKI_DIR,
    gnmic: GnmicOpt = DEFAULT_GNMIC,
) -> None:
    """gNMI Capabilities (version, models, encodings) over mutual TLS, as JSON."""
    target = _resolve(intent_dir, env, device, address, port)
    try:
        client = GnmiClient(target.endpoint(pki_dir, plaintext=plaintext), gnmic=gnmic)
        caps = client.capabilities()
    except NetOps360Error as exc:
        _err(f"FAIL: {exc}")
        raise typer.Exit(EXIT_FAILED) from None
    typer.echo(json.dumps(caps.to_json(), indent=2, sort_keys=True))


def probe_cmd(  # noqa: PLR0917 (typer options)
    device: DeviceOpt,
    env: EnvOpt = "full-gnmi",
    address: AddressOpt = None,
    port: PortOpt = None,
    port_name: Annotated[str, typer.Option("--port-name", help="SONiC port to watch.")] = (
        "Ethernet0"
    ),
    sample_interval: Annotated[int, typer.Option("--sample-interval", min=1)] = 2,
    allow_disruptive: Annotated[
        bool,
        typer.Option(
            "--allow-disruptive",
            help="Flap --port-name (shutdown/startup) and restart the gNMI server process.",
        ),
    ] = False,
    ssh_user: Annotated[str, typer.Option("--ssh-user")] = "admin",
    identity: Annotated[Path, typer.Option("--identity")] = DEFAULT_IDENTITY,
    intent_dir: IntentDir = Path("intent"),
    pki_dir: PkiDir = DEFAULT_PKI_DIR,
    gnmic: GnmicOpt = DEFAULT_GNMIC,
) -> None:
    """Run the Slice F gate and write an evidence bundle (sonic-vm platform tag)."""
    target = _resolve(intent_dir, env, device, address, port)
    settings = load_settings()
    try:
        endpoint = target.endpoint(pki_dir)
        transport = target.ssh(ssh_user, identity)
    except NetOps360Error as exc:
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_PRECONDITION) from None
    rec = EvidenceRecorder(
        settings.evidence,
        environment=env,
        operation="gnmi-probe",
        platform=target.platform,
        repo=settings.repo,
    )
    rec.set("targets", [device])
    if not target.from_intent:
        rec.limitation(f"exploratory target {target.host} (not from intent)")
    client = GnmiClient(endpoint, gnmic=gnmic)
    plain = GnmiClient(target.endpoint(plaintext=True), gnmic=gnmic)
    status: dict[str, str] = {}
    try:
        status = run_probe(
            ProbeConfig(
                device=device,
                endpoint=endpoint,
                port_name=port_name,
                sample_interval_s=sample_interval,
                allow_disruptive=allow_disruptive,
            ),
            rec,
            client,
            transport=RecordingTransport(transport, rec.record_command),
            plaintext_client=plain,
        )
    except NetOps360Error as exc:
        rec.result("probe-error", False, device, error=str(exc))
        _err(f"FAIL: {exc}")
    finally:
        _record_gnmic_calls(rec, plain, device)
        _record_gnmic_calls(rec, client, device)
        passed = bool(status) and all(status.get(k) == VERIFIED for k in GATE)
        bundle = rec.finalize("passed" if passed else "failed")
    for k in GATE:
        typer.echo(f"{status.get(k, 'NOT_RUN'):<9} {k}")
    typer.echo(f"evidence bundle: {bundle}")
    if not passed:
        raise typer.Exit(EXIT_FAILED)


def gnmi_tls_cmd(  # noqa: PLR0917 (typer options)
    device: DeviceOpt,
    env: EnvOpt = "full-gnmi",
    address: AddressOpt = None,
    port: PortOpt = None,
    confirm: Annotated[
        bool,
        typer.Option(
            "--i-understand-this-writes",
            help="Required: installs certs, patches CONFIG_DB GNMI tables, restarts gNMI.",
        ),
    ] = False,
    ssh_user: Annotated[str, typer.Option("--ssh-user")] = "admin",
    identity: Annotated[Path, typer.Option("--identity")] = DEFAULT_IDENTITY,
    intent_dir: IntentDir = Path("intent"),
    pki_dir: PkiDir = DEFAULT_PKI_DIR,
) -> None:
    """Lab bootstrap: enable mutual-TLS gNMI with cert user auth on a sonic-vm node."""
    if not confirm:
        _err("refusing to write without --i-understand-this-writes")
        raise typer.Exit(EXIT_PRECONDITION)
    target = _resolve(intent_dir, env, device, address, port)
    pki = LabPki(pki_dir)
    server = pki.server(device)
    try:
        transport = target.ssh(ssh_user, identity)
        for p in (pki.ca_cert, server.cert, server.key):
            if not p.exists():
                raise GnmiTargetError(
                    f"missing {p}; run 'netops pki server --name {device} --ip {target.host}'"
                )
    except NetOps360Error as exc:
        _err(f"FAIL CLOSED: {exc}")
        raise typer.Exit(EXIT_PRECONDITION) from None
    settings = load_settings()
    rec = EvidenceRecorder(
        settings.evidence,
        environment=env,
        operation="gnmi-tls-setup",
        platform=target.platform,
        repo=settings.repo,
    )
    rec.set("targets", [device])
    recorded = RecordingTransport(transport, rec.record_command)
    ok = False
    try:
        before = discover_service(recorded, target.port)
        rec.snapshot("pre", device, "gnmi-service.json", before.to_json())
        summary = install_tls(
            recorded,
            ca_pem=pki.ca_cert.read_text(),
            cert_pem=server.cert.read_text(),
            key_pem=server.key.read_text(),
            port=target.port,
            client_cn=target.client_cn,
        )
        rec.snapshot("apply", device, "summary.json", summary)
        restart_gnmi_service(recorded)
        after = wait_for_server(recorded, target.port)
        rec.snapshot("post", device, "gnmi-service.json", after.to_json())
        proc = after.process or {}
        ok = bool(proc.get("tls")) and not proc.get("allow_no_client_auth")
        rec.result(
            "gnmi-tls-enabled",
            ok,
            device,
            client_auth=proc.get("client_auth"),
            listeners=after.listeners,
        )
        if ok:  # persist only a verified TLS config (saved == running afterwards)
            save_config(recorded)
            rec.result("gnmi-tls-persisted", True, device, command="config save -y")
    except NetOps360Error as exc:
        rec.result("gnmi-tls-error", False, device, error=str(exc))
        _err(f"FAIL: {exc}")
    finally:
        bundle = rec.finalize("passed" if ok else "failed")
    typer.echo(f"{'OK' if ok else 'FAIL'}: gNMI TLS on {device}; evidence bundle: {bundle}")
    if not ok:
        raise typer.Exit(EXIT_FAILED)


# --------------------------------------------------------------------------- pki


@pki_app.command("init")
def pki_init(
    rotate_ca: Annotated[bool, typer.Option("--rotate-ca")] = False,
    pki_dir: PkiDir = DEFAULT_PKI_DIR,
) -> None:
    """Create the lab CA (keys never printed)."""
    pki = LabPki(pki_dir)
    created = pki.init_ca(rotate=rotate_ca)
    info = pki.info(pki.ca_cert)
    typer.echo(f"{'created' if created else 'exists'}: {pki.ca_cert} ({info.subject}, "
               f"notAfter {info.not_after}, sha256 {info.fingerprint_sha256})")  # fmt: skip


@pki_app.command("server")
def pki_server(
    name: Annotated[str, typer.Option("--name", help="Node name (CN and DNS SAN).")],
    ip: Annotated[list[str], typer.Option("--ip", help="IP SAN (repeatable).")],
    dns: Annotated[list[str] | None, typer.Option("--dns", help="Extra DNS SAN.")] = None,
    force: Annotated[bool, typer.Option("--force", help="Re-issue (rotation).")] = False,
    pki_dir: PkiDir = DEFAULT_PKI_DIR,
) -> None:
    """Issue a gNMI server certificate signed by the lab CA."""
    pki = LabPki(pki_dir)
    try:
        paths = pki.issue_server(name, ip, dns or [], force=force)
    except (ValueError, NetOps360Error) as exc:
        _err(f"FAIL: {exc}")
        raise typer.Exit(EXIT_FAILED) from None
    info = pki.info(paths.cert)
    typer.echo(f"{paths.cert}: {info.subject}; SAN {info.san}; notAfter {info.not_after}")


@pki_app.command("client")
def pki_client(
    cn: Annotated[str, typer.Option("--cn")] = "netops360-collector",
    force: Annotated[bool, typer.Option("--force", help="Re-issue (rotation).")] = False,
    pki_dir: PkiDir = DEFAULT_PKI_DIR,
) -> None:
    """Issue a gNMI client certificate (CN registered in GNMI_CLIENT_CERT)."""
    pki = LabPki(pki_dir)
    try:
        paths = pki.issue_client(cn, force=force)
    except (ValueError, NetOps360Error) as exc:
        _err(f"FAIL: {exc}")
        raise typer.Exit(EXIT_FAILED) from None
    info = pki.info(paths.cert)
    typer.echo(f"{paths.cert}: {info.subject}; notAfter {info.not_after}")


@pki_app.command("status")
def pki_status(pki_dir: PkiDir = DEFAULT_PKI_DIR) -> None:
    """List certificates (subject, SAN, expiry, verification) -- never keys."""
    pki = LabPki(pki_dir)
    certs = pki.inventory()
    if not certs:
        typer.echo(f"no certificates under {pki_dir}")
        return
    for cert in certs:
        info = pki.info(cert)
        verified = "verified" if pki.verify(cert) else "NOT VERIFIED"
        san = f" SAN[{info.san}]" if info.san else ""
        typer.echo(f"{cert}: {info.subject}{san} notAfter {info.not_after} ({verified})")


# --------------------------------------------------------------------------- ssh


def _node_address(intent_dir: Path, env: str | None, device: str, address: str | None) -> str:
    """--address, else the mgmt IPv4 of a sonic-vm switch of --env from intent."""
    if address is not None:
        return validate_host(address)
    if env is None:
        raise ValueError("give --address or --env")
    from netops360.domain.derive import build_environment  # noqa: PLC0415
    from netops360.inventory.loader import load_and_validate  # noqa: PLC0415

    model = build_environment(load_and_validate(intent_dir, [env]), env)
    dev = model.devices.get(device)
    if dev is None or dev.platform_kind != "sonic-vm":
        raise ValueError(f"{device} is not a sonic-vm switch of environment {env}")
    return str(dev.mgmt_ipv4)


SshAddressOpt = Annotated[
    str | None, typer.Option("--address", help="Node mgmt IPv4 (default: from --env intent).")
]
SshEnvOpt = Annotated[
    str | None, typer.Option("--env", help="Environment whose intent gives the address.")
]


_CONNECT_ERRORS = ("Connection refused", "timed out", "Connection reset", "No route to host",
                   "Connection closed", "kex_exchange_identification")  # fmt: skip


def _retry_connect(fn: Callable[[], object], wait_s: int, poll_s: float = 5.0) -> None:
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fn()
            return
        except TransportError as exc:
            if time.monotonic() >= deadline or not any(e in str(exc) for e in _CONNECT_ERRORS):
                raise
        time.sleep(poll_s)


@ssh_app.command("bootstrap")
def ssh_bootstrap(  # noqa: PLR0917 (typer options)
    device: DeviceOpt,
    address: SshAddressOpt = None,
    env: SshEnvOpt = None,
    credentials: Annotated[Path, typer.Option("--credentials")] = DEFAULT_CREDENTIALS,
    identity: Annotated[Path, typer.Option("--identity")] = DEFAULT_IDENTITY,
    known_hosts: Annotated[Path, typer.Option("--known-hosts")] = DEFAULT_KNOWN_HOSTS,
    intent_dir: IntentDir = Path("intent"),
    wait_s: Annotated[
        int, typer.Option("--wait-s", min=0, help="Wait for a booting node's sshd.")
    ] = 0,
) -> None:
    """Install the project SSH key on a node once, using the 0600 credentials file.

    The password is read by the SSH_ASKPASS helper; it never appears on a
    command line, in the environment, or in output. ``--wait-s`` retries only
    connection-level failures (refused/timeout/reset), never authentication.
    """
    try:
        host = _node_address(intent_dir, env, device, address)
        creds = FileCredentialProvider(credentials)
        user = creds.username
        key = ensure_keypair(identity)
        known_hosts.parent.mkdir(parents=True, exist_ok=True)
        known_hosts.parent.chmod(0o700)
        askpass = write_askpass_wrapper(Path("tmp/ssh"))
        pw_transport = SSHTransport(
            device,
            host,
            user,
            identity_file=None,
            password_credentials=creds,
            askpass_program=askpass.resolve(),
            options=SshOptions(known_hosts=known_hosts),
        )
        _retry_connect(
            lambda: bootstrap_authorized_key(pw_transport, key.with_suffix(".pub").read_text()),
            wait_s,
        )
        key_transport = SSHTransport(
            device, host, user, identity_file=key, options=SshOptions(known_hosts=known_hosts)
        )
        res = key_transport.run(["sudo", "-n", "true"])
    except (ValueError, NetOps360Error) as exc:
        _err(f"FAIL: {exc}")
        raise typer.Exit(EXIT_FAILED) from None
    typer.echo(
        f"OK: key auth to {user}@{host} works; passwordless sudo: {'yes' if res.ok else 'no'}"
    )


@ssh_app.command("forget")
def ssh_forget(
    address: SshAddressOpt = None,
    env: SshEnvOpt = None,
    device: Annotated[str | None, typer.Option("--device")] = None,
    known_hosts: Annotated[Path, typer.Option("--known-hosts")] = DEFAULT_KNOWN_HOSTS,
    intent_dir: IntentDir = Path("intent"),
) -> None:
    """Drop a node's pinned host key after a deliberate redeploy."""
    try:
        address = _node_address(intent_dir, env, device or "", address)
    except (ValueError, NetOps360Error) as exc:
        _err(f"usage: {exc}")
        raise typer.Exit(EXIT_USAGE) from None
    removed = forget_host_key(address, known_hosts)
    typer.echo(f"{'removed' if removed else 'no entry for'} {address} in {known_hosts}")


def register(telemetry_app: typer.Typer) -> None:
    telemetry_app.command("capabilities")(capabilities_cmd)
    telemetry_app.command("probe")(probe_cmd)
    telemetry_app.command("gnmi-tls")(gnmi_tls_cmd)


__all__ = ["pki_app", "register", "ssh_app"]
