"""Alert -> failure domain (pure, from intent only).

Correlation key = failure domain:

* ``link:<name>``     -- interface/BGP alerts on either end of one link (e.g. BGP down on
  both ends of spine1-leaf1 + the leaf port down -> one incident for that link)
* ``device:<name>``   -- device-wide alerts (unreachable, service down, drift, validation)
* ``telemetry:<x>``   -- staleness/exporter/collection alerts (the telemetry path itself)
* ``automation``      -- NetOps360's own job alerts

Join rules (applied by the store, in order) when an alert's own key has no open
incident: a device-scoped alert joins the oldest open incident that already involves
its device; a link alert joins an open device-domain incident for either link end.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from netops360.lab.generated import GeneratedEnv

DomainKind = Literal["link", "device", "telemetry", "automation", "unknown"]

TELEMETRY_ALERTS = frozenset(
    {
        "NetOpsTelemetryStale",
        "NetOpsExporterDown",
        "NetOpsCollectionErrors",
        "NetOpsMonitoringTargetDown",
        "NetOpsGnmiCollectorDown",
        "NetOpsGnmiStreamSilent",
    }
)
AUTOMATION_ALERTS = frozenset(
    {
        "NetOpsJobStuck",
        "NetOpsRecoveryRequired",
        "NetOpsWorkerDown",
        "NetOpsJobStoreDown",
        "NetOpsWebhookRejectionsHigh",
    }
)
LINK_ALERTS = frozenset(
    {"NetOpsInterfaceDownUnexpected", "NetOpsInterfaceErrors", "NetOpsBgpNeighborDown"}
)
# Alerts about a whole device; they join an open incident already involving it.
DEVICE_SCOPED = frozenset(
    {
        "NetOpsDeviceUnreachable",
        "NetOpsSonicServiceDown",
        "NetOpsConfigDrift",
        "NetOpsValidationFailure",
        "NetOpsUnexpectedBgpPeer",
    }
)


@dataclass(frozen=True)
class Domain:
    key: str
    kind: DomainKind
    devices: tuple[str, ...]
    link: str | None
    title: str


def _link_by_port(gen: GeneratedEnv, device: str, port: str) -> tuple[str, str] | None:
    dev = gen.devices.get(device)
    if dev is None:
        return None
    for i in dev.interfaces:
        if i.port == port:
            return i.link, i.peer_device
    return None


def _link_by_peer(gen: GeneratedEnv, device: str, peer_device: str) -> str | None:
    dev = gen.devices.get(device)
    if dev is None:
        return None
    for i in dev.interfaces:
        if i.peer_device == peer_device:
            return i.link
    return None


def domain_for(gen: GeneratedEnv, labels: dict[str, str]) -> Domain:
    name = labels.get("alertname", "")
    device = labels.get("device", "")
    if name in TELEMETRY_ALERTS:
        scope = device or {
            "NetOpsExporterDown": "exporter",
            "NetOpsGnmiCollectorDown": "gnmi",
            "NetOpsGnmiStreamSilent": "gnmi",
        }.get(name, "monitoring")
        return Domain(
            f"telemetry:{scope}",
            "telemetry",
            (device,) if device in gen.devices else (),
            None,
            f"telemetry loss ({scope})",
        )
    if name in AUTOMATION_ALERTS:
        return Domain("automation", "automation", (), None, "automation health")
    if name in LINK_ALERTS and device in gen.devices:
        found: tuple[str, str] | None = None
        if labels.get("interface"):
            found = _link_by_port(gen, device, labels["interface"])
        elif labels.get("peer_device"):
            lk = _link_by_peer(gen, device, labels["peer_device"])
            found = (lk, labels["peer_device"]) if lk else None
        if found is not None:
            lk, peer = found
            devs = tuple(sorted({device, peer} & set(gen.devices)))
            return Domain(f"link:{lk}", "link", devs, lk, f"link {lk}")
    if device in gen.devices:
        return Domain(f"device:{device}", "device", (device,), None, f"device {device}")
    return Domain(f"unknown:{name or 'alert'}", "unknown", (), None, f"unmapped alert {name}")
