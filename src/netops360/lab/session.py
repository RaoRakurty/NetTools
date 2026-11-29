"""Build recorded clients for every node of a running environment."""

from __future__ import annotations

from pathlib import Path

from netops360.domain.derive import DeviceModel
from netops360.errors import TransportError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.generated import GeneratedEnv
from netops360.lab.host_client import HostClient
from netops360.sonic.client import SonicClient
from netops360.transports.base import RecordingTransport, Transport
from netops360.transports.docker_exec import DockerExecTransport
from netops360.transports.sonic_vm import SonicVmTransport
from netops360.transports.ssh import (
    DEFAULT_IDENTITY,
    DEFAULT_KNOWN_HOSTS,
    SshOptions,
    SSHTransport,
)

# Containerlab's default login on sonic-vm (vrnetlab); key-only after `netops ssh bootstrap`.
SONIC_VM_SSH_USER = "admin"
SONIC_VM_IDENTITY = DEFAULT_IDENTITY
SONIC_VM_KNOWN_HOSTS = DEFAULT_KNOWN_HOSTS

STANDARD_LIMITATIONS = (
    "virtual switch: no ASIC hashing claims",
    "virtual switch: no line-rate, QoS/PFC/ECN, optics or platform telemetry claims",
    "SONiC show commands unusable on this image (no sudo); structured sources used instead",
    "docker restart of a sonic-vs node kills it (supervisord not restarted, links lost); "
    "recovery = `netops lab redeploy-node` (single-node recreate + bootstrap + validate)",
    "gNMI/telemetry service absent on docker-sonic-vs",
)
SONIC_VM_LIMITATIONS = (
    "sonic-vm (vrnetlab QEMU, same SONiC build): reached over key-only SSH with "
    "sonic-vm command variants (sudo config, per-container supervisorctl, bgp-container vtysh)",
    "sonic-vm: bgpcfgd is stopped at runtime (single BGP writer); it restarts with the bgp "
    "container, which the services check and drift detection report until bootstrap re-runs",
)


def evidence_platform(gen: GeneratedEnv) -> str:
    """Evidence platform tag: the switch platform kinds of the environment, joined by '+'."""
    kinds = sorted({d.platform_kind for d in gen.switches()})
    return "+".join(kinds) if kinds else "sonic-vs"


def switch_transport(
    env: str,
    dev: DeviceModel,
    *,
    identity: Path | None = None,
    known_hosts: Path | None = None,
) -> Transport:
    """The transport for one switch, selected by its effective platform kind.

    sonic-vs: ``docker exec`` into the Containerlab container (ADR-0009).
    sonic-vm: key-only SSH to the node's mgmt IP (``docker exec`` would reach the
    vrnetlab launcher, not SONiC), wrapped in the sonic-vm command variants.
    Anything else fails closed.
    """
    if dev.platform_kind == "sonic-vs":
        return DockerExecTransport(env, dev.name)
    if dev.platform_kind == "sonic-vm":
        identity = identity or SONIC_VM_IDENTITY
        known_hosts = known_hosts or SONIC_VM_KNOWN_HOSTS
        if not identity.exists():
            raise TransportError(
                f"{dev.name} is sonic-vm: missing SSH key {identity}; run "
                f"'netops ssh bootstrap --env {env} --device {dev.name}' first"
            )
        ssh = SSHTransport(
            dev.name,
            str(dev.mgmt_ipv4),
            SONIC_VM_SSH_USER,
            identity_file=identity,
            options=SshOptions(known_hosts=known_hosts),
            platform="sonic-vm",
        )
        return SonicVmTransport(ssh)
    raise TransportError(f"{dev.name}: no transport for platform kind {dev.platform_kind!r}")


def host_transport(env: str, dev: DeviceModel) -> Transport:
    return DockerExecTransport(env, dev.name, platform="linux")


def _wrap(t: Transport, recorder: EvidenceRecorder | None) -> Transport:
    return RecordingTransport(t, recorder.record_command) if recorder is not None else t


def make_clients(
    gen: GeneratedEnv, recorder: EvidenceRecorder | None
) -> tuple[dict[str, SonicClient], dict[str, HostClient]]:
    switches = {
        d.name: SonicClient(_wrap(switch_transport(gen.env, d), recorder)) for d in gen.switches()
    }
    hosts = {d.name: HostClient(_wrap(host_transport(gen.env, d), recorder)) for d in gen.hosts()}
    return switches, hosts


def new_recorder(gen: GeneratedEnv, evidence_root: object, operation: str) -> EvidenceRecorder:
    rec = EvidenceRecorder(
        Path(str(evidence_root)),
        environment=gen.env,
        operation=operation,
        platform=evidence_platform(gen),
    )
    rec.set("intent_sha256", gen.intent_sha256)
    rec.set("generated_manifest_sha256", gen.manifest_sha256)
    rec.set("targets", sorted(gen.devices))
    for text in STANDARD_LIMITATIONS:
        rec.limitation(text)
    if any(d.platform_kind == "sonic-vm" for d in gen.switches()):
        for text in SONIC_VM_LIMITATIONS:
            rec.limitation(text)
    return rec
