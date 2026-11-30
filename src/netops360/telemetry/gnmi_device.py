"""Device-side gNMI service discovery and lab TLS setup on ``sonic-vm`` (over SSH).

Observed on sonic-vm 202511 build 1290417 (artifacts/evidence/probe-gnmi-2026-11-29/):

* ``FEATURE|gnmi`` state=enabled, delayed=True; container ``gnmi`` runs with host
  networking; ``/etc/sonic`` is bind-mounted read-only at the same path.
* With no ``GNMI|*`` keys, ``gnmi-native.sh`` starts ``telemetry --noTLS --port
  8080 --allow_no_client_auth``, listening on ``*:8080`` (plaintext, no auth).
* ``sonic-gnmi.yang``: ``GNMI|certs`` ca_crt/server_crt must end in ``.cer`` and
  server_key in ``.key``; ``GNMI|gnmi`` client_auth (bool), port, log_level,
  user_auth (password|jwt|cert|none); ``GNMI_CLIENT_CERT|<cn>`` role (leaf-list).
* ``gnmi.service`` has StartLimitBurst=3 per 1200 s, so restarts are rate
  limited: :func:`restart_gnmi_service` resets the counter first.

Reads use the given transport; writes (cert files, GCU patch, restarts, port
admin state) are separate functions so callers gate them explicitly.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from netops360.errors import CommandError
from netops360.transports.base import CommandResult, Transport
from netops360.transports.ssh import sudo

REMOTE_CERT_DIR = "/etc/sonic/gnmi"
REMOTE_CA = f"{REMOTE_CERT_DIR}/ca.cer"
REMOTE_CERT = f"{REMOTE_CERT_DIR}/server.cer"
REMOTE_KEY = f"{REMOTE_CERT_DIR}/server.key"
_PORT_RE = re.compile(r"^Ethernet(0|[1-9][0-9]*)$")


def _db_hgetall(transport: Transport, key: str) -> dict[str, str]:
    res = transport.run(["sonic-db-cli", "CONFIG_DB", "hgetall", key]).check()
    text = res.stdout.strip()
    if not text or text == "{}":
        return {}
    # sonic-db-cli prints a Python dict repr with plain string keys/values.
    try:
        parsed = json.loads(text.replace("'", '"'))
    except json.JSONDecodeError as exc:
        raise CommandError(f"unparsable sonic-db-cli output for {key}") from exc
    return {str(k): str(v) for k, v in parsed.items()}


def parse_telemetry_args(ps_output: str) -> dict[str, Any] | None:
    """Parse the ``/usr/sbin/telemetry`` command line into the flags we care about."""
    for line in ps_output.splitlines():
        parts = line.split()
        idx = next((i for i, p in enumerate(parts) if p.endswith("/telemetry")), None)
        if idx is None:
            continue
        args = parts[idx + 1 :]

        def value(flag: str, args: list[str] = args) -> str | None:
            for i, a in enumerate(args):
                if a in (flag, f"-{flag.lstrip('-')}") and i + 1 < len(args):
                    return args[i + 1]
                if a.startswith(f"{flag}="):
                    return a.split("=", 1)[1]
            return None

        port = value("--port")
        return {
            "tls": "--noTLS" not in args and "--insecure" not in args,
            "no_tls_flag": "--noTLS" in args,
            "port": int(port) if port and port.isdigit() else None,
            "allow_no_client_auth": "--allow_no_client_auth" in args,
            "client_auth": value("--client_auth"),
            "server_crt": value("--server_crt"),
            "ca_crt": value("--ca_crt"),
            "config_table_name": value("--config_table_name"),
            "argv": list(args),  # file paths and flags only; nothing secret
        }
    return None


def parse_listeners(ss_output: str, port: int) -> list[str]:
    out = []
    for line in ss_output.splitlines():
        cols = line.split()
        if len(cols) >= 4 and cols[0] == "LISTEN" and cols[3].endswith(f":{port}"):
            out.append(cols[3])
    return out


@dataclass(frozen=True)
class GnmiServiceState:
    feature: dict[str, str]
    gnmi_table: dict[str, str]
    certs_table: dict[str, str]
    container_running: bool
    process: dict[str, Any] | None
    listeners: list[str]

    def to_json(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "GNMI|gnmi": self.gnmi_table,
            "GNMI|certs": self.certs_table,
            "container_running": self.container_running,
            "process": self.process,
            "listeners": self.listeners,
        }


def discover_service(transport: Transport, port_hint: int = 8080) -> GnmiServiceState:
    """Read-only: FEATURE/GNMI tables, container state, server flags, listeners."""
    feature = _db_hgetall(transport, "FEATURE|gnmi")
    gnmi_table = _db_hgetall(transport, "GNMI|gnmi")
    certs = _db_hgetall(transport, "GNMI|certs")
    ps = transport.run(sudo(["docker", "ps", "--format", "{{.Names}}"]))
    running = ps.ok and "gnmi" in ps.stdout.split()
    proc = None
    if running:
        args = transport.run(sudo(["docker", "exec", "gnmi", "ps", "-eo", "args", "--no-headers"]))
        proc = parse_telemetry_args(args.stdout) if args.ok else None
    port = (proc or {}).get("port") or int(gnmi_table.get("port", port_hint) or port_hint)
    ss = transport.run(sudo(["ss", "-ltn"]))
    listeners = parse_listeners(ss.stdout, port) if ss.ok else []
    return GnmiServiceState(feature, gnmi_table, certs, running, proc, listeners)


# --------------------------------------------------------------------------- writes (gated)


def _write_root_file(transport: Transport, path: str, content: str, mode: str) -> None:
    """Write ``content`` (via stdin, never argv) to a root-owned file on the node."""
    transport.run(sudo(["dd", f"of={path}", "status=none"]), stdin=content).check()
    transport.run(sudo(["chmod", mode, path])).check()


def tls_patch(port: int, client_cn: str, role: str = "gnmi_readonly") -> list[dict[str, Any]]:
    """RFC 6902 patch (CONFIGDB format) enabling mutual TLS with cert user auth."""
    return [
        {
            "op": "add",
            "path": "/GNMI",
            "value": {
                "certs": {"ca_crt": REMOTE_CA, "server_crt": REMOTE_CERT, "server_key": REMOTE_KEY},
                "gnmi": {
                    "client_auth": "true",
                    "log_level": "2",
                    "port": str(port),
                    "user_auth": "cert",
                },
            },
        },
        {"op": "add", "path": "/GNMI_CLIENT_CERT", "value": {client_cn: {"role": [role]}}},
    ]


def install_tls(
    transport: Transport,
    *,
    ca_pem: str,
    cert_pem: str,
    key_pem: str,
    port: int,
    client_cn: str,
) -> dict[str, Any]:
    """Install server cert/key + CA and apply the GNMI tables with GCU (dry run first).

    The key travels over SSH stdin into a 0700 root directory and is chmod 600; the GCU
    patch is staged there too (random name, 0600) and removed after the apply.
    Returns a summary (no key material). Does not restart gNMI.
    """
    transport.run(sudo(["install", "-d", "-m", "0700", REMOTE_CERT_DIR])).check()
    _write_root_file(transport, REMOTE_KEY, key_pem, "0600")
    _write_root_file(transport, REMOTE_CERT, cert_pem, "0644")
    _write_root_file(transport, REMOTE_CA, ca_pem, "0644")
    # F14: the patch is staged in the root-owned 0700 cert directory under an
    # unpredictable name, mode 0600, so no other local user can read or swap it
    # between the dry run and the apply; it is removed afterwards.
    patch_path = f"{REMOTE_CERT_DIR}/tls-patch-{secrets.token_hex(8)}.json"
    _write_root_file(
        transport,
        patch_path,
        json.dumps(tls_patch(port, client_cn), indent=2, sort_keys=True),
        "0600",
    )
    try:
        dry = transport.run(sudo(["config", "apply-patch", "--dry-run", patch_path]), timeout=180)
        if not dry.ok:
            raise CommandError(f"GCU dry run rejected the gNMI TLS patch: {_tail(dry)}")
        applied = transport.run(sudo(["config", "apply-patch", patch_path]), timeout=180).check()
    finally:
        transport.run(sudo(["rm", "-f", patch_path]))
    return {
        "cert_dir": REMOTE_CERT_DIR,
        "files": [REMOTE_CA, REMOTE_CERT, REMOTE_KEY],
        "patch": tls_patch(port, client_cn),
        "gcu_dry_run": _tail(dry),
        "gcu_apply": _tail(applied),
    }


def save_config(transport: Transport) -> CommandResult:
    """Persist CONFIG_DB (``config save -y``) so mutual TLS survives a reload/reboot.

    Without it /etc/sonic/config_db.json keeps no GNMI tables and the next config
    load brings back the plaintext, unauthenticated default listener.
    """
    return transport.run(sudo(["config", "save", "-y"]), timeout=180).check()


def restart_gnmi_service(transport: Transport) -> CommandResult:
    """``systemctl restart gnmi`` after resetting the start-rate counter (burst 3/1200 s)."""
    transport.run(sudo(["systemctl", "reset-failed", "gnmi"]))
    return transport.run(sudo(["systemctl", "restart", "gnmi"]), timeout=180).check()


def wait_for_server(
    transport: Transport,
    port: int,
    *,
    timeout_s: float = 180.0,
    poll_s: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> GnmiServiceState:
    """Poll (read-only) until the telemetry process runs and listens on ``port``."""
    deadline = clock() + timeout_s
    while True:
        state = discover_service(transport, port)
        if state.process is not None and state.listeners:
            return state
        if clock() >= deadline:
            return state
        sleep(poll_s)


class TlsRecorder(Protocol):
    """The part of :class:`~netops360.evidence.bundle.EvidenceRecorder` used here."""

    def snapshot(self, phase: str, device: str, name: str, content: Any) -> None:
        """Store one evidence snapshot."""

    def result(self, name: str, passed: bool, device: str = "", **detail: Any) -> bool:
        """Record one check result and return ``passed``."""


def enable_mutual_tls(
    transport: Transport,
    rec: TlsRecorder,
    device: str,
    *,
    ca_pem: str,
    cert_pem: str,
    key_pem: str,
    port: int,
    client_cn: str,
    phase_prefix: str = "",
    wait_timeout_s: float = 180.0,
) -> bool:
    """The whole lab TLS setup (``netops telemetry gnmi-tls``): discover, install the
    certs + GNMI tables, restart gNMI, wait, verify TLS with mandatory client auth,
    and persist (``config save -y``) only a verified config.

    Snapshots go to ``<phase_prefix>pre|apply|post``. Returns whether TLS with client
    auth is verified (and persisted). Device errors (NetOps360Error) propagate; the
    caller records them. Writes are never retried here.
    """
    before = discover_service(transport, port)
    rec.snapshot(f"{phase_prefix}pre", device, "gnmi-service.json", before.to_json())
    summary = install_tls(
        transport, ca_pem=ca_pem, cert_pem=cert_pem, key_pem=key_pem, port=port,
        client_cn=client_cn,
    )  # fmt: skip
    rec.snapshot(f"{phase_prefix}apply", device, "summary.json", summary)
    restart_gnmi_service(transport)
    after = wait_for_server(transport, port, timeout_s=wait_timeout_s)
    rec.snapshot(f"{phase_prefix}post", device, "gnmi-service.json", after.to_json())
    proc = after.process or {}
    ok = bool(proc.get("tls")) and not proc.get("allow_no_client_auth")
    rec.result(
        "gnmi-tls-enabled", ok, device, client_auth=proc.get("client_auth"),
        listeners=after.listeners,
    )  # fmt: skip
    if ok:  # persist only a verified TLS config (saved == running afterwards)
        save_config(transport)
        rec.result("gnmi-tls-persisted", True, device, command="config save -y")
    return ok


def restart_gnmi_process(transport: Transport) -> CommandResult:
    """Restart only the server process inside the container (drops live streams)."""
    return transport.run(
        sudo(["docker", "exec", "gnmi", "supervisorctl", "restart", "gnmi-native"]), timeout=120
    ).check()


def set_port_admin(transport: Transport, port: str, up: bool) -> CommandResult:
    if _PORT_RE.fullmatch(port) is None:
        raise ValueError(f"invalid SONiC port {port!r}")
    action = "startup" if up else "shutdown"
    return transport.run(sudo(["config", "interface", action, port]), timeout=60).check()


def _tail(res: CommandResult) -> str:
    lines = [ln for ln in (res.stdout + "\n" + res.stderr).strip().splitlines() if ln.strip()]
    return " | ".join(lines[-3:])
