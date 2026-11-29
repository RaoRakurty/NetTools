"""Render :class:`ExporterState` as Prometheus metric families.

Metric set = docs/project_spec.md "Telemetry -> Polling exporter". One naming
deviation follows Prometheus conventions: the spec's ``netops_collection_errors``
is a counter and is therefore exposed as ``netops_collection_errors_total``.

Counters (``*_total``) carry the device's own cumulative value. The exporter
never tries to make them monotonic: if a device counter resets (node redeploy,
interface recreated) the exposed value drops and Prometheus ``rate()`` /
``increase()`` treat the drop as a reset. Gauges carry current state.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from netops360.telemetry.collector import CHECKS, ExporterState

MetricType = Literal["gauge", "counter"]


@dataclass(frozen=True)
class MetricSpec:
    name: str  # exposed sample name
    type: MetricType
    labels: tuple[str, ...]
    help: str


SPECS: tuple[MetricSpec, ...] = (
    MetricSpec(
        "netops_device_up",
        "gauge",
        ("device", "role"),
        "1 if the device answered this polling cycle (docker exec + supervisord).",
    ),
    MetricSpec(
        "netops_interface_admin_up",
        "gauge",
        ("device", "interface", "link_kind", "peer_device"),
        "1 if APPL_DB PORT_TABLE admin_status is up (intent ports only; intent wants all up).",
    ),
    MetricSpec(
        "netops_interface_oper_up",
        "gauge",
        ("device", "interface", "link_kind", "peer_device"),
        "1 if APPL_DB PORT_TABLE oper_status is up (intent ports only; intent wants all up).",
    ),
    MetricSpec(
        "netops_interface_rx_bytes_total",
        "counter",
        ("device", "interface"),
        "Received bytes, kernel netdev stats64 of the SONiC port (resets on node redeploy).",
    ),
    MetricSpec(
        "netops_interface_tx_bytes_total",
        "counter",
        ("device", "interface"),
        "Transmitted bytes, kernel netdev stats64 of the SONiC port.",
    ),
    MetricSpec(
        "netops_interface_rx_errors_total",
        "counter",
        ("device", "interface"),
        "Receive errors, kernel netdev stats64 of the SONiC port.",
    ),
    MetricSpec(
        "netops_interface_tx_errors_total",
        "counter",
        ("device", "interface"),
        "Transmit errors, kernel netdev stats64 of the SONiC port.",
    ),
    MetricSpec(
        "netops_bgp_neighbor_up",
        "gauge",
        ("device", "peer", "peer_device"),
        "1 if the BGP session is Established. Intended peers always present; "
        "peer_device=unexpected marks a peer intent does not define.",
    ),
    MetricSpec(
        "netops_bgp_established_neighbors",
        "gauge",
        ("device",),
        "Number of Established IPv4 unicast BGP sessions FRR reports.",
    ),
    MetricSpec(
        "netops_route_count",
        "gauge",
        ("device", "protocol"),
        "Selected FRR IPv4 routes by protocol (show ip route json).",
    ),
    MetricSpec(
        "netops_sonic_service_up",
        "gauge",
        ("device", "service"),
        "1 if the required SONiC program is RUNNING in supervisord.",
    ),
    MetricSpec(
        "netops_validation_success",
        "gauge",
        ("device", "check"),
        "1 if the exporter's continuous read-only check passes "
        "(services, interfaces, bgp, routes vs generated expectations).",
    ),
    MetricSpec(
        "netops_config_drift",
        "gauge",
        ("device", "scope"),
        "1 if running config differs from intent in the managed scope (config_db, frr).",
    ),
    MetricSpec(
        "netops_collection_duration_seconds",
        "gauge",
        ("device",),
        "Wall time of the device's last collection.",
    ),
    MetricSpec(
        "netops_collection_errors_total",
        "counter",
        ("device", "stage"),
        "Collection failures by stage since exporter start (spec name: netops_collection_errors).",
    ),
    MetricSpec(
        "netops_telemetry_last_success_timestamp_seconds",
        "gauge",
        ("device",),
        "Unix time of the device's last complete collection (every stage succeeded).",
    ),
    # self-metrics of the poller (Observe NetOps360 itself)
    MetricSpec(
        "netops_collection_cycle_duration_seconds",
        "gauge",
        (),
        "Wall time of the last full polling cycle.",
    ),
    MetricSpec(
        "netops_collection_cycles_total",
        "counter",
        (),
        "Polling cycles completed since exporter start.",
    ),
    MetricSpec(
        "netops_exporter_targets",
        "gauge",
        (),
        "Number of devices the exporter is configured to poll.",
    ),
)
SPEC_BY_NAME = {s.name: s for s in SPECS}


def _b(v: bool) -> float:
    return 1.0 if v else 0.0


class NetOpsCollector(Collector):
    """Custom collector: every scrape is built from the latest snapshot only."""

    def __init__(self, state: ExporterState) -> None:
        self._state = state

    def collect(self) -> Iterator[Metric]:
        snaps, errors, last_success, cycle_s, cycles = self._state.view()
        fam: dict[str, GaugeMetricFamily | CounterMetricFamily] = {}
        for spec in SPECS:
            if spec.type == "counter":
                fam[spec.name] = CounterMetricFamily(spec.name, spec.help, labels=spec.labels)
            else:
                fam[spec.name] = GaugeMetricFamily(spec.name, spec.help, labels=spec.labels)

        def add(name: str, labels: list[str], value: float) -> None:
            fam[name].add_metric(labels, value)

        for target in self._state.targets:
            dev = target.name
            snap = snaps.get(dev)
            for (d, stage), n in sorted(errors.items()):
                if d == dev:
                    add("netops_collection_errors_total", [dev, stage], float(n))
            if dev in last_success:
                add("netops_telemetry_last_success_timestamp_seconds", [dev], last_success[dev])
            if snap is None:
                continue  # not polled yet: no device_up rather than a guess
            add("netops_device_up", [dev, target.role], _b(snap.up))
            add("netops_collection_duration_seconds", [dev], snap.duration_s)
            if not snap.up:
                continue  # failed device: only device_up=0 + self-metrics
            if snap.services is not None:
                for svc, ok in snap.services.items():
                    add("netops_sonic_service_up", [dev, svc], _b(ok))
            if snap.ports is not None:
                for itf in target.interfaces:
                    st = snap.ports.get(itf.port)
                    if st is None:
                        continue
                    lbl = [dev, itf.port, itf.link_kind, itf.peer_device]
                    add("netops_interface_admin_up", lbl, _b(st.admin_up))
                    add("netops_interface_oper_up", lbl, _b(st.oper_up))
            if snap.counters is not None:
                for port, c in sorted(snap.counters.items()):
                    add("netops_interface_rx_bytes_total", [dev, port], float(c.rx_bytes))
                    add("netops_interface_tx_bytes_total", [dev, port], float(c.tx_bytes))
                    add("netops_interface_rx_errors_total", [dev, port], float(c.rx_errors))
                    add("netops_interface_tx_errors_total", [dev, port], float(c.tx_errors))
            if snap.peers is not None:
                for p in snap.peers:
                    add(
                        "netops_bgp_neighbor_up", [dev, p.peer_ip, p.peer_device], _b(p.established)
                    )
            if snap.established is not None:
                add("netops_bgp_established_neighbors", [dev], float(snap.established))
            if snap.routes is not None:
                for proto, n in snap.routes.items():
                    add("netops_route_count", [dev, proto], float(n))
            if snap.drift is not None:
                for scope, drifted in snap.drift.items():
                    add("netops_config_drift", [dev, scope], _b(drifted))
            for check in CHECKS:
                if check in snap.validation:
                    add("netops_validation_success", [dev, check], _b(snap.validation[check]))

        if cycle_s is not None:
            add("netops_collection_cycle_duration_seconds", [], cycle_s)
        add("netops_collection_cycles_total", [], float(cycles))
        add("netops_exporter_targets", [], float(len(self._state.targets)))
        yield from fam.values()
