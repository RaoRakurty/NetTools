"""Resolve a gNMI target (address, port, TLS files, SSH transport) from intent.

A device is a gNMI target only if ``telemetry.yml gnmi.targets[<env>]`` lists
it, which the validator allows only for gNMI-capable effective platforms
(sonic-vm). Anything else fails closed. ``address`` overrides exist only for
exploratory probes of nodes that are not in intent (e.g. the standalone
``netops360-probe-gnmi`` lab); results are then tagged as such.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from netops360.domain.derive import build_environment
from netops360.errors import NetOps360Error
from netops360.inventory.loader import load_and_validate
from netops360.lab.pki import DEFAULT_PKI_DIR, LabPki
from netops360.telemetry.gnmi import GnmiEndpoint, TlsFiles
from netops360.transports.ssh import (
    DEFAULT_IDENTITY,
    DEFAULT_KNOWN_HOSTS,
    SshOptions,
    SSHTransport,
)

DEFAULT_CLIENT_CN = "netops360-collector"
DEFAULT_PORT = 8080


class GnmiTargetError(NetOps360Error):
    """The requested device is not a valid gNMI target (fail closed)."""


@dataclass(frozen=True)
class ResolvedTarget:
    device: str
    environment: str
    host: str
    port: int
    client_cn: str
    from_intent: bool
    platform: str

    def endpoint(self, pki_dir: Path = DEFAULT_PKI_DIR, *, plaintext: bool = False) -> GnmiEndpoint:
        if plaintext:
            return GnmiEndpoint(self.host, self.port, None)
        pki = LabPki(pki_dir)
        client = pki.client(self.client_cn)
        for p in (pki.ca_cert, client.cert, client.key):
            if not p.exists():
                raise GnmiTargetError(
                    f"missing TLS file {p}; run 'netops pki init' and "
                    f"'netops pki client --cn {self.client_cn}'"
                )
        return GnmiEndpoint(self.host, self.port, TlsFiles(pki.ca_cert, client.cert, client.key))

    def ssh(
        self,
        user: str = "admin",
        identity: Path = DEFAULT_IDENTITY,
        known_hosts: Path = DEFAULT_KNOWN_HOSTS,
    ) -> SSHTransport:
        if not identity.exists():
            raise GnmiTargetError(f"missing SSH key {identity}; run 'netops ssh bootstrap' first")
        return SSHTransport(
            self.device,
            self.host,
            user,
            identity_file=identity,
            options=SshOptions(known_hosts=known_hosts),
            platform=self.platform,
        )


def resolve(
    intent_dir: Path,
    env: str,
    device: str,
    *,
    address: str | None = None,
    port: int | None = None,
    client_cn: str | None = None,
) -> ResolvedTarget:
    if address is not None:
        return ResolvedTarget(
            device,
            env,
            address,
            port or DEFAULT_PORT,
            client_cn or DEFAULT_CLIENT_CN,
            from_intent=False,
            platform="sonic-vm",
        )
    bundle = load_and_validate(intent_dir, [env])
    gnmi = bundle.telemetry.gnmi
    if gnmi is None or device not in gnmi.targets.get(env, []):
        raise GnmiTargetError(
            f"{device} is not a gNMI target of environment {env} (telemetry.yml gnmi.targets)"
        )
    model = build_environment(bundle, env)
    dev = model.devices[device]
    return ResolvedTarget(
        device,
        env,
        str(dev.mgmt_ipv4),
        port or gnmi.port,
        client_cn or gnmi.client_cert_cn,
        from_intent=True,
        platform=dev.platform_kind,
    )
