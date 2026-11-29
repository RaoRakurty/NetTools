"""FAKE SYNTHETIC SWITCHES -- FOR PERF/SCALE TESTS ONLY (never used by live code paths).

``LatencyTransport`` answers exactly the read commands the polling exporter issues
(supervisorctl, APPL_DB PORT_TABLE, ``ip -j -s link``, BGP summary, route table)
for one synthetic switch, after an injected per-command delay. It honours the
per-command ``timeout`` the way the real DockerExecTransport does (a subprocess
timeout raises ``TransportError("timed out ...")``), so the collector's per-device
deadline logic is exercised for real. Output shapes follow the captured sonic-vs
outputs used by ``tests/unit/test_telemetry_exporter.py``. Unknown commands raise.

Nothing here measures SONiC, docker exec or ASIC behaviour: the delay is a
parameter. The live, read-only timing against the real lab is separate
(``netops perf run --live``).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Network
from pathlib import Path
from typing import Any

from perf_synthetic import ENV, synthetic_intent

from netops360.domain.derive import build_environment, build_expectations
from netops360.errors import TransportError
from netops360.inventory.loader import parse_intent
from netops360.lab.generated import GeneratedEnv
from netops360.telemetry.collector import DeviceTarget, targets_from_generated
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    TransportCapabilities,
    TransportIdentity,
)
from netops360.validation.live import REQUIRED_SERVICES

SUPERVISOR = (
    "\n".join(f"{s:<32} RUNNING   pid 100, uptime 0:05:00" for s in REQUIRED_SERVICES)
    + "\narp_update                       STOPPED   Not started\n"
)

IN_SYNC_CONFIG: dict[str, Any] = {"INTERFACE": {}, "LOOPBACK_INTERFACE": {}, "PORT": {}}
IN_SYNC_FRR = "router bgp 65001\n"
_TARGETS: dict[int, list[DeviceTarget]] = {}


class InSyncDrift:
    """Drift source whose candidate equals the fakes' running config (no drift)."""

    def candidate_config_db(self, device: str) -> dict[str, Any]:
        return dict(IN_SYNC_CONFIG)

    def candidate_frr(self, device: str) -> str:
        return IN_SYNC_FRR


def synthetic_targets(switches: int) -> list[DeviceTarget]:
    """Exporter targets for the synthetic fabric (derived in memory, cached per size).

    Uses the real derivation (``build_environment`` + ``build_expectations``) and the
    real ``targets_from_generated``; only the on-disk artifact tree is skipped.
    """
    if switches not in _TARGETS:
        bundle = parse_intent(synthetic_intent(switches))
        model = build_environment(bundle, ENV)
        gen = GeneratedEnv(
            env=ENV,
            root=Path("/nonexistent/perf"),
            intent_sha256="",
            manifest_sha256="",
            devices=dict(model.devices),
            expectations=build_expectations(model),
            mgmt_subnet=IPv4Network(bundle.fabric.management.subnet),
        )
        _TARGETS[switches] = targets_from_generated(gen, list(bundle.telemetry.polling.targets))
    return _TARGETS[switches]


@dataclass
class InFlight:
    """Counts concurrent ``run`` calls across all fake devices (thread-safe)."""

    current: int = 0
    peak: int = 0
    calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def enter(self) -> None:
        with self._lock:
            self.current += 1
            self.calls += 1
            self.peak = max(self.peak, self.current)

    def exit(self) -> None:
        with self._lock:
            self.current -= 1


class FakeSwitch:
    """Static, in-sync outputs for one synthetic switch (rendered lazily, cached)."""

    def __init__(self, target: DeviceTarget) -> None:
        self.target = target
        self._out: dict[tuple[str, ...], tuple[int, str]] | None = None

    def outputs(self) -> dict[tuple[str, ...], tuple[int, str]]:
        if self._out is None:
            t = self.target
            out: dict[tuple[str, ...], tuple[int, str]] = {
                ("supervisorctl", "status"): (3, SUPERVISOR)
            }
            port_status = "admin_status\nup\noper_status\nup\nmtu\n9100"
            for p in t.ports:
                out[("redis-cli", "-n", "0", "HGETALL", f"PORT_TABLE:{p}")] = (0, port_status)
            # batched APPL_DB read: one exec, two lines (admin, oper) per port
            out[("redis-cli", "-n", "0")] = (0, "up\nup\n" * len(t.ports))
            links = [
                {
                    "ifname": p,
                    "operstate": "UNKNOWN",
                    "stats64": {
                        "rx": {"bytes": 1000, "packets": 9, "errors": 0},
                        "tx": {"bytes": 2000, "packets": 9, "errors": 0},
                    },
                }
                for p in t.ports
            ]
            out[("ip", "-j", "-s", "link")] = (0, json.dumps(links))
            peers = {
                p.peer_ip: {
                    "remoteAs": p.peer_asn,
                    "localAs": 65000,
                    "state": "Established",
                    "pfxRcd": 5,
                    "pfxSnt": 8,
                }
                for p in t.peers
            }
            out[("vtysh", "-c", "show bgp ipv4 unicast summary json")] = (
                0,
                json.dumps({"as": 65000, "peers": peers}),
            )
            table: dict[str, Any] = {
                "0.0.0.0/0": [{"protocol": "kernel", "selected": True, "nexthops": []}]
            }
            for r in t.routes:
                table[r.prefix] = [
                    {
                        "protocol": "bgp",
                        "selected": True,
                        "nexthops": [{"ip": h, "active": True} for h in r.next_hops],
                    }
                ]
            out[("vtysh", "-c", "show ip route json")] = (0, json.dumps(table))
            # drift stage reads (in sync with InSyncDrift below)
            out[("sonic-cfggen", "-d", "--print-data")] = (0, json.dumps(IN_SYNC_CONFIG))
            out[("vtysh", "-c", "show running-config")] = (0, IN_SYNC_FRR)
            self._out = out
        return self._out


class LatencyTransport:
    """FAKE transport with injected latency (perf tests only)."""

    def __init__(
        self,
        switch: FakeSwitch,
        gauge: InFlight,
        latency_s: float,
        *,
        slow_latency_s: float | None = None,
    ) -> None:
        self._switch = switch
        self._gauge = gauge
        self._latency = latency_s
        # when set: supervisorctl answers at normal speed, every later read is slow
        self._slow = slow_latency_s
        self._identity = TransportIdentity("mock", switch.target.name, f"perf-{switch.target.name}")

    @property
    def identity(self) -> TransportIdentity:
        return self._identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(stdin=True, platform="mock")

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        key = tuple(argv)
        delay = self._latency
        if self._slow is not None and key != ("supervisorctl", "status"):
            delay = self._slow
        self._gauge.enter()
        try:
            if delay > timeout:
                time.sleep(max(0.0, timeout))
                raise TransportError(f"timed out after {timeout:.0f}s: {' '.join(argv)}")
            time.sleep(delay)
            resp = self._switch.outputs().get(key)
            if resp is None:
                raise TransportError(f"LatencyTransport({self._identity.device}): unscripted {key}")
            return CommandResult(key, resp[0], resp[1], "")
        finally:
            self._gauge.exit()


def commands_per_device(target: DeviceTarget) -> int:
    """Read commands one exporter cycle issues for a device (no drift stage).

    Constant: services, batched PORT_TABLE read, ip link, BGP summary, routes.
    """
    return 5
