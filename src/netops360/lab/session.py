"""Build recorded clients for every node of a running environment."""

from __future__ import annotations

from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.generated import GeneratedEnv
from netops360.lab.host_client import HostClient
from netops360.sonic.client import SonicClient
from netops360.transports.base import RecordingTransport, Transport
from netops360.transports.docker_exec import DockerExecTransport

STANDARD_LIMITATIONS = (
    "virtual switch: no ASIC hashing claims",
    "virtual switch: no line-rate, QoS/PFC/ECN, optics or platform telemetry claims",
    "SONiC show commands unusable on this image (no sudo); structured sources used instead",
    "docker restart of a sonic-vs node kills it (supervisord not restarted, links lost); "
    "recovery = `netops lab redeploy-node` (single-node recreate + bootstrap + validate)",
    "gNMI/telemetry service absent on docker-sonic-vs",
)


def _wrap(t: Transport, recorder: EvidenceRecorder | None) -> Transport:
    return RecordingTransport(t, recorder.record_command) if recorder is not None else t


def make_clients(
    gen: GeneratedEnv, recorder: EvidenceRecorder | None
) -> tuple[dict[str, SonicClient], dict[str, HostClient]]:
    switches = {
        d.name: SonicClient(_wrap(DockerExecTransport(gen.env, d.name), recorder))
        for d in gen.switches()
    }
    hosts = {
        d.name: HostClient(_wrap(DockerExecTransport(gen.env, d.name, platform="linux"), recorder))
        for d in gen.hosts()
    }
    return switches, hosts


def new_recorder(gen: GeneratedEnv, evidence_root: object, operation: str) -> EvidenceRecorder:
    from pathlib import Path  # noqa: PLC0415

    rec = EvidenceRecorder(Path(str(evidence_root)), environment=gen.env, operation=operation)
    rec.set("intent_sha256", gen.intent_sha256)
    rec.set("generated_manifest_sha256", gen.manifest_sha256)
    rec.set("targets", sorted(gen.devices))
    for text in STANDARD_LIMITATIONS:
        rec.limitation(text)
    return rec
