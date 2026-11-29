"""Per-device read-only collection and the polling loop state.

Every label value the exporter publishes comes from intent (generated
artifacts) or from a fixed list in code, never from free-form device output:

* ``interface``: the device's intent ports (``model/<dev>.json``)
* ``peer``: intended BGP peer IPs (``validation/expectations.json``), plus any
  extra peer FRR reports (bounded by FRR config; labelled
  ``peer_device="unexpected"`` and dropped as soon as it disappears)
* ``service``: :data:`netops360.validation.live.REQUIRED_SERVICES`
* ``protocol``: :data:`netops360.telemetry.reads.ROUTE_PROTOCOLS` + ``other``
* ``stage``/``check``/``scope``: fixed tuples below

Each polling cycle produces a fresh :class:`DeviceSnapshot` per device. The
exporter renders only the latest snapshot, so a series whose source vanished
disappears at the next scrape, and a device that failed collection exposes
only ``netops_device_up 0`` plus its self-metrics (never stale values).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from netops360.lab.generated import GeneratedEnv
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.telemetry.reads import (
    DeadlineTransport,
    IfCounters,
    PrefetchedTransport,
    SelectedRoute,
    prefetch_reads,
    read_link_stats,
    read_port_status,
    read_route_table,
    route_counts,
)
from netops360.transports.base import Transport
from netops360.validation.live import REQUIRED_SERVICES

# Collection stages, in execution order. "reachability" is the services read:
# if supervisord cannot be queried over docker exec the device is down and the
# remaining stages are skipped.
STAGES = ("reachability", "ports", "counters", "bgp", "routes", "drift")
CHECKS = ("services", "interfaces", "bgp", "routes")
DRIFT_SCOPES = ("config_db", "frr")
UNEXPECTED_PEER = "unexpected"


# --------------------------------------------------------------------------- targets


@dataclass(frozen=True)
class InterfaceTarget:
    port: str
    link_kind: str
    peer_device: str


@dataclass(frozen=True)
class PeerTarget:
    peer_ip: str
    peer_device: str
    peer_asn: int


@dataclass(frozen=True)
class RouteTarget:
    prefix: str
    next_hops: tuple[str, ...]


@dataclass(frozen=True)
class DeviceTarget:
    name: str
    role: str
    interfaces: tuple[InterfaceTarget, ...]
    peers: tuple[PeerTarget, ...]
    routes: tuple[RouteTarget, ...]

    @property
    def ports(self) -> tuple[str, ...]:
        return tuple(i.port for i in self.interfaces)


def targets_from_generated(gen: GeneratedEnv, polling_targets: list[str]) -> list[DeviceTarget]:
    """Switches of the environment that telemetry intent lists, in name order."""
    wanted = set(polling_targets)
    bgp = gen.expectations.get("bgp", {}).get("devices", {})
    routes = gen.expectations.get("routes", {})
    out: list[DeviceTarget] = []
    for dev in gen.switches():
        if dev.name not in wanted:
            continue
        out.append(
            DeviceTarget(
                name=dev.name,
                role=dev.role.value,
                interfaces=tuple(
                    InterfaceTarget(i.port, i.link_kind, i.peer_device) for i in dev.interfaces
                ),
                peers=tuple(
                    PeerTarget(str(p["peer_ip"]), str(p["peer_device"]), int(p["peer_asn"]))
                    for p in bgp.get(dev.name, {}).get("peers", [])
                ),
                routes=tuple(
                    RouteTarget(str(r["prefix"]), tuple(sorted(str(h) for h in r["next_hops"])))
                    for r in routes.get(dev.name, [])
                ),
            )
        )
    return out


# --------------------------------------------------------------------------- snapshot


@dataclass(frozen=True)
class PortStatus:
    admin_up: bool
    oper_up: bool


@dataclass(frozen=True)
class PeerSample:
    peer_ip: str
    peer_device: str
    established: bool


@dataclass(frozen=True)
class DeviceSnapshot:
    """One device's result for one cycle. ``None`` section = not collected."""

    device: str
    up: bool
    duration_s: float
    finished_wall: float
    errors: Mapping[str, str] = field(default_factory=dict)  # stage -> message
    services: Mapping[str, bool] | None = None
    ports: Mapping[str, PortStatus] | None = None
    counters: Mapping[str, IfCounters] | None = None
    peers: tuple[PeerSample, ...] | None = None
    established: int | None = None
    routes: Mapping[str, int] | None = None
    drift: Mapping[str, bool] | None = None
    validation: Mapping[str, bool] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.up and not self.errors


class DriftSource(Protocol):
    def candidate_config_db(self, device: str) -> dict[str, Any]: ...
    def candidate_frr(self, device: str) -> str: ...


def compute_drift(client: SonicClient, gen: DriftSource) -> dict[str, bool]:
    """Managed-scope running-vs-intended diff (same logic as validation, read-only)."""
    patch = compute_patch(client.config_db(), gen.candidate_config_db(client.device))
    delta = compute_delta(
        parse_frr_config(client.frr_running_config()),
        parse_frr_config(gen.candidate_frr(client.device)),
    )
    return {"config_db": bool(patch), "frr": bool(delta)}


def _validate_bgp(target: DeviceTarget, observed: Mapping[str, Any]) -> bool:
    want = {p.peer_ip: p for p in target.peers}
    if set(observed) != set(want):
        return False
    return all(
        observed[ip].state == "Established" and observed[ip].remote_as == p.peer_asn
        for ip, p in want.items()
    )


def _validate_routes(target: DeviceTarget, table: Mapping[str, SelectedRoute]) -> bool:
    for r in target.routes:
        got = table.get(r.prefix)
        if got is None or got.protocol != "bgp" or got.next_hops != r.next_hops:
            return False
    return True


def collect_device(
    target: DeviceTarget,
    transport: Transport,
    drift_source: DriftSource | None,
    *,
    timeout_s: float,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
) -> DeviceSnapshot:
    """Collect one device (reads only). Never raises for device-side failures."""
    start = clock()
    reader: Transport = DeadlineTransport(transport, start + timeout_s, clock)
    run_batch = getattr(transport, "run_batch", None)
    if callable(run_batch):
        # sonic-vm over SSH: every read of this cycle in ONE remote exec. If the batch
        # itself fails, the stages below run individually and record their errors.
        try:
            batch = prefetch_reads(
                transport,  # type: ignore[arg-type]
                target.ports,
                drift=drift_source is not None,
                timeout=timeout_s,
            )
            reader = PrefetchedTransport(reader, batch)
        except Exception:  # noqa: S110 (fallback is the per-stage path)
            pass
    client = SonicClient(reader)
    errors: dict[str, str] = {}
    result: dict[str, Any] = {}
    validation: dict[str, bool] = {}

    def stage(name: str, fn: Callable[[], Any]) -> bool:
        try:
            result[name] = fn()
        except Exception as exc:  # a collector must survive any device-side failure
            errors[name] = f"{type(exc).__name__}: {exc}"[:500]
            return False
        return True

    up = stage("reachability", client.services)
    if up:
        svc = result["reachability"]
        services = {s: svc.get(s) == "RUNNING" for s in REQUIRED_SERVICES}
        result["services"] = services
        validation["services"] = all(services.values())

        def ports() -> dict[str, PortStatus]:
            # One redis-cli exec for all ports when the transport takes stdin
            # (docker exec does); per-port HGETALL otherwise. Same values.
            if client.transport.capabilities.stdin:
                status = read_port_status(client.transport, target.ports)
            else:
                status = {p: client.port_oper_status(p) for p in target.ports}
            return {
                p: PortStatus(status[p]["admin_status"] == "up", status[p]["oper_status"] == "up")
                for p in target.ports
            }

        if stage("ports", ports):
            validation["interfaces"] = all(
                s.admin_up and s.oper_up for s in result["ports"].values()
            )
        stage("counters", lambda: read_link_stats(client.transport, target.ports))
        if stage("bgp", client.bgp_summary):
            validation["bgp"] = _validate_bgp(target, result["bgp"])
        if stage("routes", lambda: read_route_table(client.transport)):
            validation["routes"] = _validate_routes(target, result["routes"])
        if drift_source is not None:
            stage("drift", lambda: compute_drift(client, drift_source))

    peers: tuple[PeerSample, ...] | None = None
    established: int | None = None
    if "bgp" in result:
        observed = result["bgp"]
        intended = {p.peer_ip: p.peer_device for p in target.peers}
        samples = [
            PeerSample(ip, dev, ip in observed and observed[ip].state == "Established")
            for ip, dev in intended.items()
        ]
        samples += [
            PeerSample(ip, UNEXPECTED_PEER, p.state == "Established")
            for ip, p in sorted(observed.items())
            if ip not in intended
        ]
        peers = tuple(samples)
        established = sum(1 for p in observed.values() if p.state == "Established")

    return DeviceSnapshot(
        device=target.name,
        up=up,
        duration_s=clock() - start,
        finished_wall=wall(),
        errors=errors,
        services=result.get("services"),
        ports=result.get("ports"),
        counters=result.get("counters"),
        peers=peers,
        established=established,
        routes=route_counts(result["routes"]) if "routes" in result else None,
        drift=result.get("drift"),
        validation=validation if up else {},
    )


# --------------------------------------------------------------------------- state


@dataclass
class ExporterState:
    """Latest snapshots plus cumulative self-metrics. Thread-safe."""

    targets: tuple[DeviceTarget, ...]
    snapshots: dict[str, DeviceSnapshot] = field(default_factory=dict)
    errors_total: dict[tuple[str, str], int] = field(default_factory=dict)
    last_success: dict[str, float] = field(default_factory=dict)
    cycle_duration_s: float | None = None
    cycles_total: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        # Pre-create every (device, stage) error series at 0 so rate()/increase()
        # see the first error (bounded: devices x STAGES).
        for t in self.targets:
            for s in (*STAGES, "timeout"):
                self.errors_total.setdefault((t.name, s), 0)

    def update(self, snapshots: list[DeviceSnapshot], cycle_duration_s: float) -> None:
        with self._lock:
            for snap in snapshots:
                self.snapshots[snap.device] = snap
                for stage in snap.errors:
                    key = (snap.device, stage)
                    self.errors_total[key] = self.errors_total.get(key, 0) + 1
                if snap.complete:
                    self.last_success[snap.device] = snap.finished_wall
            self.cycle_duration_s = cycle_duration_s
            self.cycles_total += 1

    def view(
        self,
    ) -> tuple[
        dict[str, DeviceSnapshot], dict[tuple[str, str], int], dict[str, float], float | None, int
    ]:
        with self._lock:
            return (
                dict(self.snapshots),
                dict(self.errors_total),
                dict(self.last_success),
                self.cycle_duration_s,
                self.cycles_total,
            )


TransportFactory = Callable[[DeviceTarget], Transport]


class Poller:
    """Polls every target once per cycle with bounded concurrency."""

    def __init__(
        self,
        state: ExporterState,
        transport_factory: TransportFactory,
        drift_source: DriftSource | None,
        *,
        concurrency: int = 4,
        device_timeout_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        self.state = state
        self._factory = transport_factory
        self._drift = drift_source
        self._concurrency = concurrency
        self._timeout = device_timeout_s
        self._clock = clock
        self._wall = wall

    def _one(self, target: DeviceTarget) -> DeviceSnapshot:
        try:
            transport = self._factory(target)
            return collect_device(
                target,
                transport,
                self._drift,
                timeout_s=self._timeout,
                clock=self._clock,
                wall=self._wall,
            )
        except Exception as exc:  # factory failure: device counts as down
            return DeviceSnapshot(
                target.name, False, 0.0, self._wall(), {"reachability": str(exc)[:500]}
            )

    def cycle(self) -> list[DeviceSnapshot]:
        start = self._clock()
        with ThreadPoolExecutor(
            max_workers=self._concurrency, thread_name_prefix="netops-poll"
        ) as pool:
            snaps = list(pool.map(self._one, self.state.targets))
        # A stage that failed because the deadline passed is also a timeout.
        final = []
        for snap in snaps:
            if any("deadline exceeded" in m or "timed out" in m for m in snap.errors.values()):
                final.append(replace(snap, errors={**snap.errors, "timeout": "per-device timeout"}))
            else:
                final.append(snap)
        self.state.update(final, self._clock() - start)
        return final
