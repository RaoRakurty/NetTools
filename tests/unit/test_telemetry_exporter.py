"""Polling exporter: metric contract, counters, vanished series, failures, cardinality.

Device outputs are scripted with MockTransport (offline-only fixture). The
JSON/text shapes below are trimmed copies of outputs captured live from the
full lab (docker-sonic-vs 202511 build 1290417) on 2026-11-29.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
from prometheus_client.parser import text_string_to_metric_families

from netops360.errors import CommandError, TransportError
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.telemetry.collector import (
    DeviceTarget,
    ExporterState,
    InterfaceTarget,
    Poller,
    collect_device,
    targets_from_generated,
)
from netops360.telemetry.exporter import Exporter, ExporterConfig, build_exporter, parse_listen
from netops360.telemetry.logs import JsonFormatter, log
from netops360.telemetry.metrics import SPEC_BY_NAME, SPECS
from netops360.telemetry.reads import (
    DeadlineTransport,
    parse_ip_link_stats,
    parse_port_status_pipeline,
    parse_route_table,
    port_status_script,
    route_counts,
)
from netops360.telemetry.status import check_exporter, check_prometheus
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    TransportCapabilities,
    TransportIdentity,
)
from netops360.transports.mock import MockTransport
from netops360.validation.live import REQUIRED_SERVICES

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.unit, pytest.mark.offline]

GEN: GeneratedEnv = load_generated(
    REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", "full"
)
TARGETS = targets_from_generated(GEN, ["spine1", "spine2", "leaf1", "leaf2", "leaf3"])
BY_NAME = {t.name: t for t in TARGETS}

# Spec metric set (docs/project_spec.md "Polling exporter"); the counter
# netops_collection_errors is exposed with the conventional _total suffix.
SPEC_METRICS = {
    "netops_device_up": "gauge",
    "netops_interface_admin_up": "gauge",
    "netops_interface_oper_up": "gauge",
    "netops_interface_rx_bytes_total": "counter",
    "netops_interface_tx_bytes_total": "counter",
    "netops_interface_rx_errors_total": "counter",
    "netops_interface_tx_errors_total": "counter",
    "netops_bgp_neighbor_up": "gauge",
    "netops_bgp_established_neighbors": "gauge",
    "netops_route_count": "gauge",
    "netops_sonic_service_up": "gauge",
    "netops_validation_success": "gauge",
    "netops_config_drift": "gauge",
    "netops_collection_duration_seconds": "gauge",
    "netops_collection_errors_total": "counter",
    "netops_telemetry_last_success_timestamp_seconds": "gauge",
}
# Series budget for the full environment (5 switches, 15 intent ports,
# 12 BGP views). Observed live: 265 netops_* series + 6 process series.
SERIES_BUDGET_FULL = 350


# --------------------------------------------------------------------------- fakes


SUPERVISOR = (
    "\n".join(f"{s:<32} RUNNING   pid 100, uptime 0:05:00" for s in REQUIRED_SERVICES)
    + "\narp_update                       STOPPED   Not started\n"
)


@dataclass
class FakeDevice:
    """Scripted, mutable state of one switch."""

    target: DeviceTarget
    peer_state: dict[str, str] = field(default_factory=dict)
    extra_peers: dict[str, str] = field(default_factory=dict)
    oper: dict[str, str] = field(default_factory=dict)
    rx: dict[str, int] = field(default_factory=dict)
    missing_links: set[str] = field(default_factory=set)
    route_hops: dict[str, list[str]] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)  # argv[0] values that fail

    def transport(self) -> MockTransport:
        t = self.target
        m = MockTransport(t.name)
        m.add(["supervisorctl", "status"], (3, SUPERVISOR))
        for p in t.ports:
            fields = ["admin_status", "up", "oper_status", self.oper.get(p, "up"), "mtu", "9100"]
            m.add(["redis-cli", "-n", "0", "HGETALL", f"PORT_TABLE:{p}"], (0, "\n".join(fields)))
        # batched read (one exec, HMGET per port on stdin; output shape observed live)
        m.add(
            ["redis-cli", "-n", "0"],
            (0, "".join(f"up\n{self.oper.get(p, 'up')}\n" for p in t.ports)),
        )
        links = [
            {
                "ifname": p,
                "operstate": "UNKNOWN",
                "stats64": {
                    "rx": {"bytes": self.rx.get(p, 1000), "packets": 9, "errors": 0},
                    "tx": {"bytes": 2000, "packets": 9, "errors": 1},
                },
            }
            for p in t.ports
            if p not in self.missing_links
        ]
        links.append({"ifname": "eth0", "stats64": {"rx": {"bytes": 1, "errors": 0}, "tx": {}}})
        m.add(["ip", "-j", "-s", "link"], (0, json.dumps(links)))
        peers = {
            p.peer_ip: {
                "remoteAs": p.peer_asn,
                "localAs": 65000,
                "state": self.peer_state.get(p.peer_ip, "Established"),
                "pfxRcd": 5,
                "pfxSnt": 8,
                "desc": f"{p.peer_device}:EthernetX",
            }
            for p in t.peers
        }
        for ip, st in self.extra_peers.items():
            peers[ip] = {"remoteAs": 64999, "state": st}
        m.add(
            ["vtysh", "-c", "show bgp ipv4 unicast summary json"],
            (0, json.dumps({"as": 65000, "peers": peers})),
        )
        table: dict[str, Any] = {
            "0.0.0.0/0": [{"protocol": "kernel", "selected": True, "nexthops": []}],
            "10.0.0.0/31": [
                {"protocol": "connected", "selected": True, "nexthops": [{"active": True}]}
            ],
        }
        for r in t.routes:
            hops = self.route_hops.get(r.prefix, list(r.next_hops))
            table[r.prefix] = [
                {
                    "protocol": "bgp",
                    "selected": True,
                    "nexthops": [{"ip": h, "active": True} for h in hops],
                }
            ]
        m.add(["vtysh", "-c", "show ip route json"], (0, json.dumps(table)))
        m.add(["sonic-cfggen", "-d", "--print-data"], (0, json.dumps(IN_SYNC_CONFIG)))
        m.add(["vtysh", "-c", "show running-config"], (0, IN_SYNC_FRR))
        if self.fail:
            return FailingTransport(m, self.fail)  # type: ignore[return-value]
        return m


IN_SYNC_CONFIG: dict[str, Any] = {"INTERFACE": {}, "LOOPBACK_INTERFACE": {}, "PORT": {}}
IN_SYNC_FRR = "router bgp 65001\n"


class InSyncGen:
    """Drift source whose candidate equals the scripted running config."""

    def candidate_config_db(self, device: str) -> dict[str, Any]:
        return dict(IN_SYNC_CONFIG)

    def candidate_frr(self, device: str) -> str:
        return IN_SYNC_FRR


class FailingTransport:
    """Wraps a MockTransport; commands whose argv[0] is in ``fail`` raise."""

    def __init__(self, inner: MockTransport, fail: set[str]) -> None:
        self._inner = inner
        self._fail = fail

    @property
    def identity(self) -> TransportIdentity:
        return self._inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._inner.capabilities

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        if "*" in self._fail or argv[0] in self._fail:
            raise TransportError(f"docker exec failed: {argv[0]}")
        return self._inner.run(argv, stdin=stdin, timeout=timeout)


class FakeClock:
    def __init__(self) -> None:
        self.mono = 100.0
        self.wall = 1_800_000_000.0

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.wall


def make_exporter(
    devices: dict[str, FakeDevice], clock: FakeClock | None = None, drift: bool = False
) -> Exporter:
    c = clock or FakeClock()
    cfg = ExporterConfig(
        env="full",
        intent_dir=REPO_ROOT / "intent",
        generated_dir=REPO_ROOT / "artifacts" / "generated",
        interval_s=15,
        listen_host="127.0.0.1",
        listen_port=9180,
    )
    exp = build_exporter(cfg, transport_factory=lambda t: devices[t.name].transport())
    # deterministic clocks; drift reads only when asked for
    exp.poller = Poller(
        exp.state,
        lambda t: devices[t.name].transport(),
        InSyncGen() if drift else None,
        concurrency=2,
        clock=c.monotonic,
        wall=c.time,
    )
    return exp


def fleet() -> dict[str, FakeDevice]:
    return {t.name: FakeDevice(t) for t in TARGETS}


Samples = dict[tuple[str, tuple[tuple[str, str], ...]], float]


def scrape(exp: Exporter) -> tuple[Samples, dict[str, str]]:
    samples: Samples = {}
    types: dict[str, str] = {}
    for fam in text_string_to_metric_families(exp.metrics_text()):
        for s in fam.samples:
            if s.name.startswith("netops_exporter_process"):
                continue
            types[s.name] = fam.type
            samples[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return samples, types


def series(samples: Samples, name: str, **labels: str) -> dict[tuple[tuple[str, str], ...], float]:
    return {
        lbl: v
        for (n, lbl), v in samples.items()
        if n == name and all((k, val) in lbl for k, val in labels.items())
    }


# --------------------------------------------------------------------------- contract


def test_metric_names_types_and_labels_match_spec() -> None:
    exp = make_exporter(fleet(), drift=True)
    exp.poller.cycle()
    samples, types = scrape(exp)
    for name, typ in SPEC_METRICS.items():
        assert name in SPEC_BY_NAME, name
        assert SPEC_BY_NAME[name].type == typ, name
        assert name in types, f"{name} not exposed"
        assert types[name] == typ, (name, types[name])
    for (name, lbl), _ in samples.items():
        spec = SPEC_BY_NAME[name]
        assert tuple(sorted(k for k, _ in lbl)) == tuple(sorted(spec.labels)), name
    assert all(s.name.startswith("netops_") for s in SPECS)


def test_full_env_values() -> None:
    exp = make_exporter(fleet())
    exp.poller.cycle()
    samples, _ = scrape(exp)
    up = series(samples, "netops_device_up")
    assert len(up) == 5 and set(up.values()) == {1.0}
    bgp = series(samples, "netops_bgp_neighbor_up")
    assert len(bgp) == 12 and set(bgp.values()) == {1.0}
    assert len(series(samples, "netops_interface_oper_up")) == 15
    assert len(series(samples, "netops_sonic_service_up")) == 5 * len(REQUIRED_SERVICES)
    assert set(series(samples, "netops_validation_success").values()) == {1.0}
    assert series(samples, "netops_bgp_established_neighbors", device="spine1") == {
        (("device", "spine1"),): 3.0
    }
    assert series(samples, "netops_route_count", device="leaf1", protocol="bgp")
    assert len(series(samples, "netops_telemetry_last_success_timestamp_seconds")) == 5
    # eth0 (mgmt) is not an intent port: never exported
    assert not series(samples, "netops_interface_rx_bytes_total", interface="eth0")


def test_cardinality_budget_full_env() -> None:
    devs = fleet()
    devs["leaf1"].extra_peers = {"10.9.9.9": "Active"}  # worst case incl. an unexpected peer
    exp = make_exporter(devs, drift=True)
    exp.poller.cycle()
    samples, _ = scrape(exp)
    assert len(samples) <= SERIES_BUDGET_FULL, len(samples)
    # label values only come from intent / fixed tuples
    ifaces = {dict(lbl)["interface"] for lbl in series(samples, "netops_interface_oper_up")}
    assert ifaces == {p for t in TARGETS for p in t.ports}


# --------------------------------------------------------------------------- counters


def test_counter_reset_is_exposed_not_masked() -> None:
    """A device counter that drops (node redeploy) is exposed as-is; rate() handles it."""
    devs = fleet()
    devs["leaf1"].rx = {"Ethernet0": 10_000}
    exp = make_exporter(devs)
    exp.poller.cycle()
    s1, types = scrape(exp)
    devs["leaf1"].rx = {"Ethernet0": 42}  # reset
    exp.poller.cycle()
    s2, _ = scrape(exp)
    key = ("netops_interface_rx_bytes_total", (("device", "leaf1"), ("interface", "Ethernet0")))
    assert types["netops_interface_rx_bytes_total"] == "counter"
    assert s1[key] == 10_000
    assert s2[key] == 42  # no clamping, no negative delta, no synthetic offset


# --------------------------------------------------------------------------- vanished series


def test_vanished_peer_and_interface_series_disappear() -> None:
    devs = fleet()
    devs["leaf2"].extra_peers = {"10.9.9.9": "Established"}
    exp = make_exporter(devs)
    exp.poller.cycle()
    s1, _ = scrape(exp)
    assert series(s1, "netops_bgp_neighbor_up", device="leaf2", peer="10.9.9.9") == {
        (("device", "leaf2"), ("peer", "10.9.9.9"), ("peer_device", "unexpected")): 1.0
    }
    assert series(s1, "netops_interface_rx_bytes_total", device="leaf2", interface="Ethernet8")

    devs["leaf2"].extra_peers = {}
    devs["leaf2"].missing_links = {"Ethernet8"}
    exp.poller.cycle()
    s2, _ = scrape(exp)
    assert not series(s2, "netops_bgp_neighbor_up", peer="10.9.9.9")
    assert not series(s2, "netops_interface_rx_bytes_total", device="leaf2", interface="Ethernet8")
    # intended peers stay present
    assert len(series(s2, "netops_bgp_neighbor_up", device="leaf2")) == 2


def test_intended_peer_missing_from_frr_reports_zero() -> None:
    devs = fleet()
    devs["spine1"].peer_state = {"10.0.0.1": "Active"}
    exp = make_exporter(devs)
    exp.poller.cycle()
    s, _ = scrape(exp)
    assert series(s, "netops_bgp_neighbor_up", device="spine1", peer="10.0.0.1") == {
        (("device", "spine1"), ("peer", "10.0.0.1"), ("peer_device", "leaf1")): 0.0
    }
    assert series(s, "netops_validation_success", device="spine1", check="bgp") == {
        (("check", "bgp"), ("device", "spine1")): 0.0
    }
    assert series(s, "netops_bgp_established_neighbors", device="spine1") == {
        (("device", "spine1"),): 2.0
    }


# --------------------------------------------------------------------------- failures


def test_failed_device_exposes_only_up_zero_and_self_metrics() -> None:
    clock = FakeClock()
    devs = fleet()
    exp = make_exporter(devs, clock)
    exp.poller.cycle()
    first_success = exp.state.last_success["leaf3"]

    devs["leaf3"].fail = {"*"}
    clock.wall += 15
    exp.poller.cycle()
    s, _ = scrape(exp)
    leaf3 = {n for (n, lbl) in s if ("device", "leaf3") in lbl}
    assert leaf3 == {
        "netops_device_up",
        "netops_collection_duration_seconds",
        "netops_collection_errors_total",
        "netops_telemetry_last_success_timestamp_seconds",
    }
    assert s[("netops_device_up", (("device", "leaf3"), ("role", "leaf")))] == 0.0
    assert (
        s[("netops_collection_errors_total", (("device", "leaf3"), ("stage", "reachability")))]
        == 1.0
    )
    # freshness timestamp is NOT advanced by a failed poll
    assert (
        s[("netops_telemetry_last_success_timestamp_seconds", (("device", "leaf3"),))]
        == first_success
    )
    # other devices unaffected
    assert s[("netops_device_up", (("device", "leaf1"), ("role", "leaf")))] == 1.0


def test_partial_failure_drops_only_that_section() -> None:
    devs = fleet()
    exp = make_exporter(devs)
    devs["spine2"].fail = {"vtysh"}
    exp.poller.cycle()
    s, _ = scrape(exp)
    assert s[("netops_device_up", (("device", "spine2"), ("role", "spine")))] == 1.0
    assert not series(s, "netops_bgp_neighbor_up", device="spine2")
    assert not series(s, "netops_route_count", device="spine2")
    assert series(s, "netops_interface_oper_up", device="spine2")
    assert s[("netops_collection_errors_total", (("device", "spine2"), ("stage", "bgp")))] == 1.0
    assert "spine2" not in exp.state.last_success  # incomplete poll is not "fresh"


def test_per_device_timeout_bounds_collection() -> None:
    clock = FakeClock()

    class SlowTransport(FailingTransport):
        def run(
            self,
            argv: Sequence[str],
            *,
            stdin: str | None = None,
            timeout: float = DEFAULT_TIMEOUT_S,
        ) -> CommandResult:
            assert timeout <= 10.0  # clamped to the device budget
            clock.mono += 4.0
            return super().run(argv, stdin=stdin, timeout=timeout)

    dev = FakeDevice(BY_NAME["leaf1"])
    snap = collect_device(
        dev.target,
        SlowTransport(dev.transport(), set()),
        None,
        timeout_s=10.0,
        clock=clock.monotonic,
        wall=clock.time,
    )
    assert snap.up  # supervisorctl answered within budget
    assert any("deadline exceeded" in m for m in snap.errors.values())
    assert not snap.complete


def test_poller_marks_timeout_stage() -> None:
    clock = FakeClock()
    devs = fleet()
    state = ExporterState(tuple(TARGETS))

    def factory(t: DeviceTarget) -> DeadlineTransport:
        # a transport whose deadline already passed
        return DeadlineTransport(devs[t.name].transport(), clock.mono - 1, clock.monotonic)

    Poller(state, factory, None, clock=clock.monotonic, wall=clock.time).cycle()
    assert state.errors_total[("leaf1", "timeout")] == 1
    assert state.errors_total[("leaf1", "reachability")] == 1


def test_route_validation_detects_lost_ecmp_path() -> None:
    devs = fleet()
    leaf1 = devs["leaf1"]
    ecmp = next(r for r in leaf1.target.routes if len(r.next_hops) == 2)
    leaf1.route_hops = {ecmp.prefix: [ecmp.next_hops[0]]}
    exp = make_exporter(devs)
    exp.poller.cycle()
    s, _ = scrape(exp)
    assert s[("netops_validation_success", (("check", "routes"), ("device", "leaf1")))] == 0.0
    assert s[("netops_validation_success", (("check", "routes"), ("device", "leaf2")))] == 1.0


def test_interface_down_is_reported_and_fails_validation() -> None:
    devs = fleet()
    devs["leaf1"].oper = {"Ethernet0": "down"}
    exp = make_exporter(devs)
    exp.poller.cycle()
    s, _ = scrape(exp)
    key = (
        "netops_interface_oper_up",
        (
            ("device", "leaf1"),
            ("interface", "Ethernet0"),
            ("link_kind", "fabric"),
            ("peer_device", "spine1"),
        ),
    )
    assert s[key] == 0.0
    assert s[("netops_validation_success", (("check", "interfaces"), ("device", "leaf1")))] == 0.0


def test_drift_reported_per_scope() -> None:
    class Gen:
        def candidate_config_db(self, device: str) -> dict[str, Any]:
            return {"INTERFACE": {"Ethernet0": {}}, "LOOPBACK_INTERFACE": {}, "PORT": {}}

        def candidate_frr(self, device: str) -> str:
            return "router bgp 65001\n"

    dev = FakeDevice(BY_NAME["leaf1"])
    m = dev.transport()
    running = {"INTERFACE": {}, "LOOPBACK_INTERFACE": {}, "PORT": {}}
    m.add(["sonic-cfggen", "-d", "--print-data"], (0, json.dumps(running)))
    m.add(["vtysh", "-c", "show running-config"], (0, "router bgp 65001\n"))
    snap = collect_device(dev.target, m, Gen(), timeout_s=10)
    assert snap.drift == {"config_db": True, "frr": False}


# --------------------------------------------------------------------------- parsers


def test_parse_ip_link_stats_real_shape() -> None:
    text = json.dumps(
        [
            {
                "ifindex": 3,
                "ifname": "Ethernet0",
                "operstate": "UNKNOWN",
                "stats64": {
                    "rx": {"bytes": 3299, "packets": 40, "errors": 0, "dropped": 4},
                    "tx": {"bytes": 3514, "packets": 44, "errors": 0, "dropped": 0},
                },
            },
            {"ifname": "eth1", "stats64": {"rx": {"bytes": 1, "errors": 0}, "tx": {}}},
        ]
    )
    got = parse_ip_link_stats(text, {"Ethernet0", "Ethernet4"})
    assert set(got) == {"Ethernet0"}
    assert got["Ethernet0"].rx_bytes == 3299 and got["Ethernet0"].tx_bytes == 3514


def test_parse_route_table_and_counts() -> None:
    text = json.dumps(
        {
            "192.168.20.0/24": [
                {
                    "prefix": "192.168.20.0/24",
                    "protocol": "bgp",
                    "selected": True,
                    "nexthops": [
                        {"ip": "10.0.0.6", "interfaceName": "Ethernet4", "active": True},
                        {"ip": "10.0.0.0", "interfaceName": "Ethernet0", "active": True},
                    ],
                }
            ],
            "10.0.0.0/31": [{"protocol": "connected", "selected": True, "nexthops": []}],
            "10.9.0.0/24": [{"protocol": "isis", "selected": True}],
            "10.8.0.0/24": [{"protocol": "bgp", "selected": False}],
        }
    )
    table = parse_route_table(text)
    assert table["192.168.20.0/24"].next_hops == ("10.0.0.0", "10.0.0.6")
    assert "10.8.0.0/24" not in table
    counts = route_counts(table)
    assert counts["bgp"] == 1 and counts["connected"] == 1 and counts["other"] == 1


# --------------------------------------------------------------------------- binding, logs, status


@pytest.mark.parametrize("ok", ["127.0.0.1:9180", "172.31.250.1:9180"])
def test_parse_listen_accepts_loopback_and_project_pool(ok: str) -> None:
    host, port = parse_listen(ok)
    assert port == 9180 and host == ok.split(":", maxsplit=1)[0]


@pytest.mark.parametrize("bad", ["0.0.0.0:9180", "192.168.2.238:9180", "[::]:9180", "9180", "x:1"])
def test_parse_listen_refuses_wildcard_and_lan(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_listen(bad)


def test_json_log_lines() -> None:
    buf = io.StringIO()
    logger = logging.getLogger("netops360.telemetry.test")
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    log(logger, logging.WARNING, "device collection incomplete", device="leaf1", errors={"bgp": 1})
    doc = json.loads(buf.getvalue())
    assert doc["event"] == "device collection incomplete"
    assert doc["device"] == "leaf1" and doc["level"] == "warning" and doc["ts"].endswith("+00:00")


def test_status_checks_with_fake_http() -> None:
    exp = make_exporter(fleet())
    exp.poller.cycle()
    body = exp.metrics_text()
    targets = {
        "data": {
            "activeTargets": [
                {"labels": {"job": "netops-exporter"}, "health": "up"},
                {"labels": {"job": "prometheus"}, "health": "up"},
            ]
        }
    }
    alerts = {"data": {"alerts": [{"labels": {"alertname": "X"}, "state": "pending"}]}}

    def fetch(url: str, timeout: float) -> tuple[int, str]:
        if url.endswith("/metrics"):
            return 200, body
        if "targets" in url:
            return 200, json.dumps(targets)
        if url.endswith("/api/v1/alerts"):
            return 200, json.dumps(alerts)
        return 200, "ok"

    c = check_exporter("http://127.0.0.1:9180/metrics", fetch)
    assert c.ok and c.detail == "5/5 devices up"
    p = check_prometheus("http://127.0.0.1:9090", fetch)
    assert p.ok and p.data["firing"] == []

    def down(url: str, timeout: float) -> tuple[int, str]:
        raise OSError("connection refused")

    assert not check_exporter("http://127.0.0.1:9180/metrics", down).ok


# --------------------------------------------------------------------------- batching


class NoStdinTransport:
    """Wraps a fake transport but reports stdin=False: forces the per-port reads."""

    def __init__(self, inner: MockTransport | FailingTransport) -> None:
        self._inner = inner

    @property
    def identity(self) -> TransportIdentity:
        return self._inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(stdin=False, platform="mock")

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        return self._inner.run(argv, stdin=stdin, timeout=timeout)


def _wide_target(n_ports: int) -> DeviceTarget:
    base = BY_NAME["leaf1"]
    ifaces = tuple(InterfaceTarget(f"Ethernet{4 * i}", "fabric", "spine1") for i in range(n_ports))
    return replace(base, interfaces=ifaces)


def test_device_poll_exec_count_is_constant_in_port_count() -> None:
    """One redis-cli exec for all PORT_TABLE reads: 7 execs per device incl. drift."""
    counts, legacy = [], []
    for n in (1, 3, 48):
        target = _wide_target(n)
        m = FakeDevice(target).transport()
        assert isinstance(m, MockTransport)
        snap = collect_device(target, m, InSyncGen(), timeout_s=10)
        assert snap.complete, snap.errors
        counts.append(len(m.calls))
        redis = [c for c in m.calls if c[0][0] == "redis-cli"]
        assert redis == [(("redis-cli", "-n", "0"), port_status_script(target.ports))]
        m2 = FakeDevice(target).transport()
        assert isinstance(m2, MockTransport)
        collect_device(target, NoStdinTransport(m2), InSyncGen(), timeout_s=10)  # type: ignore[arg-type]
        legacy.append(len(m2.calls))
    assert counts == [7, 7, 7]
    assert legacy == [7, 9, 54]  # the old per-port path: 6 + ports


def test_batched_and_per_port_reads_render_identical_metrics() -> None:
    """Old (per-port HGETALL) vs new (one HMGET pipeline) on the same device data."""

    def build(batched: bool) -> str:
        devs = fleet()
        devs["leaf1"].oper = {"Ethernet0": "down"}
        devs["leaf2"].extra_peers = {"10.9.9.9": "Active"}
        devs["spine1"].missing_links = {BY_NAME["spine1"].ports[0]}
        devs["leaf3"].fail = {"vtysh"}
        exp = make_exporter(devs, drift=True)

        def factory(t: DeviceTarget) -> Any:
            tr = devs[t.name].transport()
            return tr if batched else NoStdinTransport(tr)

        exp.poller._factory = factory
        exp.poller.cycle()
        return "\n".join(
            line
            for line in exp.metrics_text().splitlines()
            if "netops_exporter_process" not in line
        )

    new, old = build(True), build(False)
    assert new == old
    assert (
        'netops_interface_oper_up{device="leaf1",interface="Ethernet0",'
        'link_kind="fabric",peer_device="spine1"} 0.0'
    ) in new


def test_port_status_pipeline_parses_observed_shape() -> None:
    ports = ["Ethernet0", "Ethernet4", "EthernetNOPE"]
    assert port_status_script(ports) == (
        "HMGET PORT_TABLE:Ethernet0 admin_status oper_status\n"
        "HMGET PORT_TABLE:Ethernet4 admin_status oper_status\n"
        "HMGET PORT_TABLE:EthernetNOPE admin_status oper_status\n"
    )
    # live redis-cli 7.0.15 output: missing key -> two empty lines
    got = parse_port_status_pipeline("up\nup\nup\ndown\n\n\n", ports)
    assert got == {
        "Ethernet0": {"admin_status": "up", "oper_status": "up"},
        "Ethernet4": {"admin_status": "up", "oper_status": "down"},
        "EthernetNOPE": {"admin_status": "", "oper_status": ""},
    }


@pytest.mark.parametrize(
    "text",
    [
        "up\nup\n",  # too few lines
        "up\nup\nup\nup\nup\n",  # too many
        # observed error shape: "ERR ..." + empty line keeps the count right
        "ERR wrong number of arguments for 'hmget' command\n\nup\nup\n",
        "WRONGTYPE Operation against a key holding the wrong kind of value\n\nup\nup\n",
    ],
)
def test_port_status_pipeline_fails_closed(text: str) -> None:
    with pytest.raises(CommandError):
        parse_port_status_pipeline(text, ["Ethernet0", "Ethernet4"])


@pytest.mark.parametrize("bad", ["Ethernet0 x", "Ethernet0\nFLUSHALL", 'Eth"0', ""])
def test_port_status_script_refuses_unsafe_names(bad: str) -> None:
    with pytest.raises(CommandError):
        port_status_script(["Ethernet4", bad])
